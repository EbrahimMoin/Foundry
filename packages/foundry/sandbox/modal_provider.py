"""ModalSandboxProvider: zero-Docker cloud microVM sandbox backend over Modal SDK."""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import os
import re
import shlex
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from foundry.config.schemas import RuntimeConfig
from foundry.sandbox.protocol import ExecPriority, ExecResult, Sandbox, SandboxError
from foundry.sandbox.remote_sync import (
    DEFAULT_MAX_ARCHIVE_BYTES,
    diff_workspace_manifests,
    pack_workspace_tar,
    snapshot_workspace_manifest,
    unpack_workspace_tar,
)
from foundry.sandbox.semaphore import HeavyExecSemaphore
from foundry.security.scanner import SecretLeakError, SecretScanner
from foundry.security.workspace_guard import validate_workspace_tree

_MEM_LIMIT_RE = re.compile(r"^\s*(\d+)\s*([kmgKMG]?)[bB]?\s*$")
_DEFAULT_REMOTE_WORKDIR = "/workspace"

_REMOTE_APPLY_SCRIPT = (
    "import base64, io, json, pathlib, sys, tarfile\n"
    "root = pathlib.Path('.').resolve()\n"
    "payload = json.loads(sys.stdin.read())\n"
    "b64 = payload.get('tar_b64', '')\n"
    "deletes = payload.get('deletes', [])\n"
    "if b64:\n"
    "    raw = base64.b64decode(b64.encode('ascii'))\n"
    "    with tarfile.open(fileobj=io.BytesIO(raw), mode='r:gz') as tf:\n"
    "        for m in tf.getmembers():\n"
    "            if m.issym() or m.islnk() or m.isfifo() or m.isdev():\n"
    "                raise RuntimeError(f'unsafe tar entry: {m.name}')\n"
    "            parts = [p for p in m.name.replace('\\\\', '/').split('/') if p and p != '.']\n"
    "            if not parts or '..' in parts or parts[0] == '.git':\n"
    "                raise RuntimeError(f'unsafe path: {m.name}')\n"
    "            dest = root.joinpath(*parts)\n"
    "            if m.isdir():\n"
    "                dest.mkdir(parents=True, exist_ok=True)\n"
    "            elif m.isreg():\n"
    "                dest.parent.mkdir(parents=True, exist_ok=True)\n"
    "                fh = tf.extractfile(m)\n"
    "                if fh is not None:\n"
    "                    dest.write_bytes(fh.read())\n"
    "for rel in deletes:\n"
    "    parts = [p for p in str(rel).replace('\\\\', '/').split('/') if p and p != '.']\n"
    "    if parts and '..' not in parts and parts[0] != '.git':\n"
    "        p = root.joinpath(*parts)\n"
    "        if p.is_file():\n"
    "            p.unlink()\n"
)

_REMOTE_PULL_SCRIPT = (
    "import base64, hashlib, io, json, os, pathlib, sys, tarfile\n"
    "root = pathlib.Path('.').resolve()\n"
    "ignored = {'__pycache__', '.pytest_cache', '.mypy_cache', '.ruff_cache', "
    "'.hypothesis', 'node_modules', '.venv', '.git'}\n"
    "prev = json.loads(sys.stdin.read() or '{}')\n"
    "curr = {}\n"
    "changed = []\n"
    "for dp, dns, fns in os.walk(root, topdown=True, followlinks=False):\n"
    "    cur = pathlib.Path(dp)\n"
    "    dns[:] = sorted(d for d in dns if d not in ignored)\n"
    "    for fn in sorted(fns):\n"
    "        fp = cur / fn\n"
    "        rel = fp.relative_to(root).as_posix()\n"
    "        if os.path.islink(fp):\n"
    "            raise RuntimeError(f'symlink forbidden: {rel}')\n"
    "        st = os.lstat(fp)\n"
    "        meta = [int(st.st_mtime_ns), int(st.st_size)]\n"
    "        curr[rel] = meta\n"
    "        if prev.get(rel) != meta:\n"
    "            changed.append(rel)\n"
    "deletes = sorted(k for k in prev if k not in curr)\n"
    "buf = io.BytesIO()\n"
    "with tarfile.open(fileobj=buf, mode='w:gz') as tf:\n"
    "    for rel in changed:\n"
    "        fp = root / rel\n"
    "        data = fp.read_bytes()\n"
    "        ti = tarfile.TarInfo(name=rel)\n"
    "        ti.size = len(data)\n"
    "        ti.mode = 0o644\n"
    "        tf.addfile(ti, io.BytesIO(data))\n"
    "out = {\n"
    "    'tar_b64': base64.b64encode(buf.getvalue()).decode('ascii'),\n"
    "    'deletes': deletes,\n"
    "    'manifest': curr,\n"
    "}\n"
    "sys.stdout.write(json.dumps(out))\n"
)


class ModalSandboxConfig(BaseModel):
    """Configuration for Modal Cloud Sandboxes (zero local Docker)."""

    app_name: str = "foundry-sandboxes"
    token_id: str | None = None
    token_secret: str | None = None
    image_ref: str | None = None
    timeout_s: int = Field(default=1800, ge=60, le=86400)
    idle_timeout_s: int = Field(default=300, ge=30, le=3600)
    allow_package_egress: bool = False
    workspace_mount_path: str = _DEFAULT_REMOTE_WORKDIR
    default_preview_ports: list[int] = Field(default_factory=lambda: [5173, 8000])

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ModalSandboxConfig:
        source = os.environ if env is None else env
        raw_timeout = source.get("FOUNDRY_MODAL_TIMEOUT_S", "").strip()
        raw_idle = source.get("FOUNDRY_MODAL_IDLE_TIMEOUT_S", "").strip()
        raw_egress = source.get("FOUNDRY_MODAL_ALLOW_PACKAGE_EGRESS", "").strip().lower()
        return cls(
            app_name=(source.get("FOUNDRY_MODAL_APP_NAME", "").strip() or "foundry-sandboxes"),
            token_id=(source.get("MODAL_TOKEN_ID", "").strip() or None),
            token_secret=(source.get("MODAL_TOKEN_SECRET", "").strip() or None),
            image_ref=(source.get("FOUNDRY_MODAL_IMAGE", "").strip() or None),
            timeout_s=int(raw_timeout) if raw_timeout.isdigit() else 1800,
            idle_timeout_s=int(raw_idle) if raw_idle.isdigit() else 300,
            allow_package_egress=raw_egress in {"1", "true", "yes"},
        )


@dataclass
class _ModalSandboxState:
    remote_sb: Any
    workspace_dir: Path
    block_network: bool
    preview_ports: list[int] = field(default_factory=list)
    local_manifest: dict[str, tuple[int, int]] = field(default_factory=dict)
    remote_manifest: dict[str, list[int]] = field(default_factory=dict)


def _parse_memory_mb(mem_limit: str) -> int:
    match = _MEM_LIMIT_RE.match(mem_limit)
    if not match:
        return 1536
    qty = int(match.group(1))
    unit = match.group(2).lower()
    if unit == "g":
        mb = qty * 1024
    elif unit == "k":
        mb = max(128, qty // 1024)
    else:
        mb = qty
    return max(128, mb)


async def _call_modal(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Invoke a Modal synchronicity method (.aio preferred) or plain sync/async mock cleanly."""
    aio_fn = getattr(fn, "aio", None)
    target = aio_fn if callable(aio_fn) else fn
    result = target(*args, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


async def _read_stream(stream: Any) -> str:
    if stream is None:
        return ""
    raw = await _call_modal(stream.read)
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw) if raw is not None else ""


async def _write_stdin_eof(proc: Any, payload: str) -> None:
    stdin = getattr(proc, "stdin", None)
    if stdin is None:
        return
    stdin.write(payload.encode("utf-8"))
    if hasattr(stdin, "write_eof"):
        stdin.write_eof()
    if hasattr(stdin, "drain"):
        await _call_modal(stdin.drain)


def _load_modal_sdk() -> Any:
    import modal

    return modal


class ModalSandboxProvider:
    """Implements SandboxProvider and PreviewCapableSandboxProvider over Modal microVMs."""

    def __init__(
        self,
        runtime_cfg: RuntimeConfig,
        semaphore: HeavyExecSemaphore,
        modal_cfg: ModalSandboxConfig | None = None,
        *,
        sdk_loader: Callable[[], Any] | None = None,
        scanner: SecretScanner | None = None,
    ) -> None:
        self._runtime_cfg = runtime_cfg
        self._semaphore = semaphore
        self._modal_cfg = modal_cfg or ModalSandboxConfig.from_env()
        self._sdk_loader = sdk_loader or _load_modal_sdk
        self._scanner = scanner or SecretScanner()
        self._sdk: Any | None = None
        self._client: Any | None = None
        self._app: Any | None = None
        self._handles: dict[str, _ModalSandboxState] = {}

    def _get_sdk(self) -> Any:
        if self._sdk is None:
            self._sdk = self._sdk_loader()
        return self._sdk

    def _resolve_credentials(self) -> tuple[str, str]:
        token_id = (self._modal_cfg.token_id or os.environ.get("MODAL_TOKEN_ID", "")).strip()
        token_secret = (
            self._modal_cfg.token_secret or os.environ.get("MODAL_TOKEN_SECRET", "")
        ).strip()
        if not token_id or not token_secret:
            raise SandboxError(
                "Modal credentials missing: configure MODAL_TOKEN_ID and MODAL_TOKEN_SECRET."
            )
        return token_id, token_secret

    async def _ensure_app(self) -> tuple[Any, Any, Any]:
        sdk = self._get_sdk()
        if self._client is None:
            token_id, token_secret = self._resolve_credentials()
            self._client = await _call_modal(
                sdk.Client.from_credentials,
                token_id,
                token_secret,
            )
        if self._app is None:
            self._app = await _call_modal(
                sdk.App.lookup,
                self._modal_cfg.app_name,
                create_if_missing=True,
                client=self._client,
            )
        return sdk, self._client, self._app

    def _build_image(self, sdk: Any, image_hint: str) -> Any:
        ref = self._modal_cfg.image_ref
        if (
            not ref
            and image_hint
            and ("/" in image_hint or not image_hint.endswith(":local"))
            and image_hint != "foundry-sandbox-fastapi-react:local"
        ):
            ref = image_hint
        if ref:
            return sdk.Image.from_registry(ref)

        base = sdk.Image.debian_slim(python_version="3.12")
        # Install Node 22 + pnpm without installing git anywhere inside the sandbox (A7-4 / A8-2)
        base = base.apt_install("curl", "ca-certificates", "gnupg")
        base = base.run_commands(
            "mkdir -p /etc/apt/keyrings "
            "&& curl -fsSL https://deb.nodesource.com/setup_22.x | bash - "
            "&& apt-get install -y --no-install-recommends nodejs "
            "&& corepack enable && corepack prepare pnpm@9.15.4 --activate "
            "&& rm -rf /var/lib/apt/lists/* "
            "&& mkdir -p /workspace/frontend/node_modules /tmp"
        )
        return base.pip_install(
            "uv",
            "ruff",
            "mypy",
            "pytest",
            "pytest-asyncio",
            "httpx",
            "fastapi",
            "sqlalchemy",
            "alembic",
            "pydantic",
            "pydantic-settings",
            "pyjwt",
            "asyncpg",
            "aiosqlite",
            "pyyaml",
            "uvicorn",
            "email-validator",
            "schemathesis",
        )

    @staticmethod
    def _validate_workspace_and_env(
        workspace: Path,
        env: dict[str, str],
        scanner: SecretScanner,
    ) -> Path:
        git_marker = workspace / ".git"
        if git_marker.exists() or git_marker.is_symlink():
            raise SandboxError(
                f"Container workspace must be .git-free (found {git_marker}); "
                "use sync_worktree_to_workspace first"
            )
        validate_workspace_tree(workspace, ignore_git_dir=False)
        for key, value in env.items():
            matches = scanner.scan_text(value)
            if matches:
                raise SecretLeakError(matches)
            upper_k = key.upper()
            if "API_KEY" in upper_k or "TOKEN" in upper_k:
                raise SandboxError(f"Secrets cannot enter sandbox environment: {key}")
        return workspace.resolve()

    async def _run_raw_exec(
        self,
        remote_sb: Any,
        cmd: list[str],
        *,
        workdir: str | None = None,
        timeout_s: int = 120,
        stdin_text: str | None = None,
        env: dict[str, str] | None = None,
    ) -> tuple[int, str, str]:
        kwargs: dict[str, Any] = {
            "workdir": workdir or self._modal_cfg.workspace_mount_path,
            "timeout": timeout_s,
        }
        if env is not None:
            kwargs["env"] = env
        proc = await _call_modal(remote_sb.exec, *cmd, **kwargs)
        if stdin_text is not None:
            await _write_stdin_eof(proc, stdin_text)
        stdout, stderr, returncode = await asyncio.gather(
            _read_stream(getattr(proc, "stdout", None)),
            _read_stream(getattr(proc, "stderr", None)),
            _call_modal(proc.wait),
        )
        code = int(returncode) if returncode is not None else int(getattr(proc, "returncode", 0))
        return code, stdout, stderr

    async def _push_workspace(
        self,
        state: _ModalSandboxState,
        *,
        full: bool = False,
    ) -> None:
        curr = await asyncio.to_thread(snapshot_workspace_manifest, state.workspace_dir)
        if full:
            changed = sorted(curr)
            deleted: list[str] = []
        else:
            changed, deleted = diff_workspace_manifests(state.local_manifest, curr)

        if not changed and not deleted:
            return

        tar_b64 = ""
        if changed:
            raw_tar = await asyncio.to_thread(
                pack_workspace_tar,
                state.workspace_dir,
                paths=changed,
                max_bytes=DEFAULT_MAX_ARCHIVE_BYTES,
            )
            tar_b64 = base64.b64encode(raw_tar).decode("ascii")

        payload = json.dumps({"tar_b64": tar_b64, "deletes": deleted})
        code, stdout, stderr = await self._run_raw_exec(
            state.remote_sb,
            ["python3", "-c", _REMOTE_APPLY_SCRIPT],
            stdin_text=payload,
            timeout_s=120,
        )
        if code != 0:
            raise SandboxError(
                f"Failed to push workspace files to Modal sandbox: {stderr or stdout}"
            )
        state.local_manifest = curr
        for rel in changed:
            meta = curr.get(rel)
            if meta is not None:
                state.remote_manifest[rel] = [meta[0], meta[1]]
        for rel in deleted:
            state.remote_manifest.pop(rel, None)

    async def _pull_workspace(self, state: _ModalSandboxState) -> None:
        code, stdout, stderr = await self._run_raw_exec(
            state.remote_sb,
            ["python3", "-c", _REMOTE_PULL_SCRIPT],
            stdin_text=json.dumps(state.remote_manifest),
            timeout_s=120,
        )
        if code != 0:
            raise SandboxError(
                f"Failed to pull workspace edits from Modal sandbox: {stderr or stdout}"
            )
        if not stdout.strip():
            return
        try:
            data = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise SandboxError(f"Malformed workspace pull metadata from Modal: {exc}") from exc

        tar_b64 = str(data.get("tar_b64") or "")
        deletes = [str(p) for p in (data.get("deletes") or ())]
        if tar_b64 or deletes:
            raw_tar = base64.b64decode(tar_b64.encode("ascii")) if tar_b64 else b""
            if raw_tar:
                await asyncio.to_thread(
                    unpack_workspace_tar,
                    raw_tar,
                    state.workspace_dir,
                    deleted_paths=deletes,
                    max_total_bytes=DEFAULT_MAX_ARCHIVE_BYTES,
                )
            elif deletes:
                # Apply safe file deletions through validated empty-tar unpack path
                empty_tar = await asyncio.to_thread(
                    pack_workspace_tar,
                    state.workspace_dir,
                    paths=[],
                )
                await asyncio.to_thread(
                    unpack_workspace_tar,
                    empty_tar,
                    state.workspace_dir,
                    deleted_paths=deletes,
                    max_total_bytes=DEFAULT_MAX_ARCHIVE_BYTES,
                )

        remote_manifest = data.get("manifest")
        if isinstance(remote_manifest, dict):
            state.remote_manifest = {
                str(k): [int(v[0]), int(v[1])]
                for k, v in remote_manifest.items()
                if isinstance(v, (list, tuple)) and len(v) == 2
            }
        state.local_manifest = await asyncio.to_thread(
            snapshot_workspace_manifest,
            state.workspace_dir,
        )

    async def _resolve_state(self, sandbox: Sandbox) -> _ModalSandboxState:
        state = self._handles.get(sandbox.container_id)
        if state is not None:
            return state
        sdk, client, _ = await self._ensure_app()
        remote_sb = await _call_modal(sdk.Sandbox.from_id, sandbox.container_id, client=client)
        state = _ModalSandboxState(
            remote_sb=remote_sb,
            workspace_dir=sandbox.workspace_dir.resolve(),
            block_network=not bool(sandbox.preview_urls)
            and not self._modal_cfg.allow_package_egress,
            preview_ports=sorted(sandbox.preview_urls.keys()),
        )
        self._handles[sandbox.container_id] = state
        return state

    async def create(
        self,
        task_id: str,
        image: str,
        workspace: Path,
        env: dict[str, str],
        *,
        preview_ports: Sequence[int] | None = None,
        allow_network: bool = False,
    ) -> Sandbox:
        resolved_ws = await asyncio.to_thread(
            self._validate_workspace_and_env,
            workspace,
            env,
            self._scanner,
        )
        sdk, client, app = await self._ensure_app()
        modal_image = self._build_image(sdk, image)

        limits = self._runtime_cfg.sandbox_limits
        merged_env: dict[str, str] = {
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": f"{self._modal_cfg.workspace_mount_path}/backend",
            "MYPYPATH": f"{self._modal_cfg.workspace_mount_path}/backend",
            "RUFF_CACHE_DIR": "/tmp/.ruff_cache",  # noqa: S108
            "MYPY_CACHE_DIR": "/tmp/.mypy_cache",  # noqa: S108
            "PYTHONPYCACHEPREFIX": "/tmp/__pycache__",  # noqa: S108
            "XDG_CACHE_HOME": "/tmp/.cache",  # noqa: S108
            **env,
            "NODE_OPTIONS": f"--max-old-space-size={limits.node_max_old_space_mb}",
        }

        exposed_ports = sorted({int(p) for p in (preview_ports or ()) if int(p) > 0})
        if exposed_ports:
            # Modal disallows combining block_network=True with encrypted_ports
            block_network = False
        else:
            block_network = not (allow_network or self._modal_cfg.allow_package_egress)

        create_kwargs: dict[str, Any] = {
            "app": app,
            "image": modal_image,
            "client": client,
            "cpu": float(limits.cpus),
            "memory": _parse_memory_mb(limits.memory),
            "timeout": self._modal_cfg.timeout_s,
            "idle_timeout": self._modal_cfg.idle_timeout_s,
            "workdir": self._modal_cfg.workspace_mount_path,
            "env": merged_env,
            "block_network": block_network,
        }
        if exposed_ports:
            create_kwargs["encrypted_ports"] = exposed_ports

        remote_sb = await _call_modal(sdk.Sandbox.create, **create_kwargs)
        sbx_id = str(getattr(remote_sb, "object_id", ""))
        if not sbx_id:
            raise SandboxError("Modal Sandbox.create did not return an object_id")

        state = _ModalSandboxState(
            remote_sb=remote_sb,
            workspace_dir=resolved_ws,
            block_network=block_network,
            preview_ports=exposed_ports,
        )
        self._handles[sbx_id] = state
        await self._push_workspace(state, full=True)

        sbx = Sandbox(
            task_id=task_id,
            container_id=sbx_id,
            workspace_dir=resolved_ws,
            image=image,
            provider="modal",
            database_url=env.get("DATABASE_URL"),
        )
        if exposed_ports:
            urls = await self.get_preview_urls(sbx, ports=exposed_ports)
            sbx = sbx.model_copy(update={"preview_urls": urls})
        return sbx

    async def _run_exec_modal(
        self,
        sandbox: Sandbox,
        cmd: list[str],
        *,
        network: bool,
        timeout_s: int,
    ) -> ExecResult:
        state = await self._resolve_state(sandbox)
        if network and state.block_network:
            raise SandboxError(
                "Outbound network is disabled for this Modal sandbox (block_network=True). "
                "Pre-bake dependencies or enable FOUNDRY_MODAL_ALLOW_PACKAGE_EGRESS=1."
            )

        await self._push_workspace(state, full=False)
        start = time.perf_counter()
        try:
            exit_code, stdout, stderr = await asyncio.wait_for(
                self._run_raw_exec(
                    state.remote_sb,
                    cmd,
                    workdir=self._modal_cfg.workspace_mount_path,
                    timeout_s=timeout_s,
                ),
                timeout=timeout_s,
            )
        except TimeoutError:
            duration_ms = int((time.perf_counter() - start) * 1000)
            return ExecResult(
                exit_code=124,
                stdout="",
                stderr=f"Command timed out after {timeout_s}s",
                duration_ms=duration_ms,
                timed_out=True,
            )

        await self._pull_workspace(state)
        duration_ms = int((time.perf_counter() - start) * 1000)
        return ExecResult(
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            duration_ms=duration_ms,
            timed_out=False,
        )

    async def exec(
        self,
        sandbox: Sandbox,
        cmd: list[str],
        *,
        network: bool = False,
        heavy: bool = False,
        priority: ExecPriority = ExecPriority.IMPLEMENT_G1_G2,
        timeout_s: int = 600,
    ) -> ExecResult:
        if heavy:
            async with self._semaphore.acquire(priority=priority):
                return await self._run_exec_modal(
                    sandbox, cmd, network=network, timeout_s=timeout_s
                )
        return await self._run_exec_modal(sandbox, cmd, network=network, timeout_s=timeout_s)

    async def get_preview_urls(
        self,
        sandbox: Sandbox,
        *,
        ports: Sequence[int] | None = None,
    ) -> dict[int, str]:
        state = await self._resolve_state(sandbox)
        raw_tunnels = await _call_modal(state.remote_sb.tunnels, timeout=15)
        filter_ports = {int(p) for p in ports} if ports is not None else None
        resolved: dict[int, str] = {}
        if isinstance(raw_tunnels, Mapping):
            for raw_port, tunnel in raw_tunnels.items():
                port_int = int(raw_port)
                if filter_ports is not None and port_int not in filter_ports:
                    continue
                url = getattr(tunnel, "url", None)
                if isinstance(url, str) and url.strip():
                    resolved[port_int] = url.strip()
        sandbox.preview_urls.update(resolved)
        return resolved

    async def start_preview_server(
        self,
        sandbox: Sandbox,
        cmd: list[str],
        *,
        port: int = 5173,
        env: dict[str, str] | None = None,
        ready_timeout_s: int = 30,
    ) -> tuple[int, str]:
        state = await self._resolve_state(sandbox)
        if state.block_network or (state.preview_ports and port not in state.preview_ports):
            raise SandboxError(
                f"Port {port} is not exposed on preview sandbox {sandbox.container_id}"
            )
        if env:
            for key, value in env.items():
                matches = self._scanner.scan_text(value)
                if matches:
                    raise SecretLeakError(matches)
                upper_k = key.upper()
                if "API_KEY" in upper_k or "TOKEN" in upper_k:
                    raise SandboxError(f"Secrets cannot enter sandbox environment: {key}")

        await self._push_workspace(state, full=False)
        shell_cmd = shlex.join(cmd)
        launch = f"nohup {shell_cmd} >/tmp/foundry_preview_{port}.log 2>&1 </dev/null & echo $!"
        code, stdout, stderr = await self._run_raw_exec(
            state.remote_sb,
            ["sh", "-lc", launch],
            workdir=self._modal_cfg.workspace_mount_path,
            env=env,
            timeout_s=ready_timeout_s,
        )
        if code != 0:
            raise SandboxError(f"Failed to start preview server on port {port}: {stderr or stdout}")

        deadline = time.monotonic() + float(max(1, ready_timeout_s))
        while True:
            urls = await self.get_preview_urls(sandbox, ports=[port])
            if port in urls:
                return port, urls[port]
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.5)

        raise SandboxError(
            f"Modal encrypted tunnel for port {port} did not become ready within {ready_timeout_s}s"
        )

    async def destroy(self, sandbox: Sandbox) -> None:
        state = self._handles.pop(sandbox.container_id, None)
        remote_sb = state.remote_sb if state is not None else None
        if remote_sb is None:
            try:
                sdk, client, _ = await self._ensure_app()
                remote_sb = await _call_modal(
                    sdk.Sandbox.from_id,
                    sandbox.container_id,
                    client=client,
                )
            except Exception as exc:
                if "NotFound" in type(exc).__name__:
                    return
                raise
        try:
            await _call_modal(remote_sb.terminate, wait=False)
        except Exception as exc:
            if "NotFound" not in type(exc).__name__:
                raise
