"""Offline $0 unit tests for Slice W3: ModalSandboxProvider, remote sync, & preview API."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import shlex
import tarfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from foundry.api import DaemonState, create_app
from foundry.api.auth import AuthUser
from foundry.api.server import create_cloud_app
from foundry.api.user_store import DatabaseUserStore
from foundry.blackboard import EventDispatcher, EventRelay, InMemoryBlackboardRepository
from foundry.cli.main import app as cli_app
from foundry.config import RuntimeConfig
from foundry.decisions import DecisionService
from foundry.sandbox import (
    ExecPriority,
    HeavyExecSemaphore,
    ModalSandboxConfig,
    ModalSandboxProvider,
    PreviewCapableSandboxProvider,
    SandboxError,
    SandboxProvider,
    detect_sandbox_backend,
    pack_workspace_tar,
    unpack_workspace_tar,
)
from foundry.security import (
    ForbiddenGitMetaError,
    PathTraversalError,
    SecretLeakError,
    SecretScanner,
    SpecialFileViolationError,
    SymlinkViolationError,
    WorkspaceViolationError,
    YamlBombError,
)
from foundry.security.vault import ServerSecretCipher


class _FakeTunnel:
    def __init__(self, port: int, sb_id: str) -> None:
        self.url = f"https://{sb_id}-{port}.modal.host"


class _FakeAsyncMethod:
    """Mimics Modal's synchronicity `.aio` wrapper alongside callable."""

    def __init__(self, async_fn: Any) -> None:
        self._fn = async_fn

    async def aio(self, *args: Any, **kwargs: Any) -> Any:
        return await self._fn(*args, **kwargs)

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return await self._fn(*args, **kwargs)


class _FakeStreamReader:
    def __init__(self, read_fn: Any) -> None:
        self._read_fn = read_fn
        self.read = _FakeAsyncMethod(self._read)

    async def _read(self) -> str:
        return await self._read_fn()


class _FakeStreamWriter:
    def __init__(self) -> None:
        self.chunks: list[bytes] = []
        self.eof = False
        self.drain = _FakeAsyncMethod(self._drain)

    def write(self, data: bytes | str) -> None:
        if isinstance(data, str):
            self.chunks.append(data.encode("utf-8"))
        else:
            self.chunks.append(bytes(data))

    def write_eof(self) -> None:
        self.eof = True

    async def _drain(self) -> None:
        return None


class _FakeProcess:
    def __init__(
        self,
        cmd: tuple[str, ...],
        sb: _FakeRemoteSandbox,
        kwargs: dict[str, Any],
    ) -> None:
        self._cmd = list(cmd)
        self._sb = sb
        self._kwargs = kwargs
        self._exec_task: asyncio.Task[int] | None = None
        self._stdout_text = ""
        self._stderr_text = ""
        self.stdin = _FakeStreamWriter()
        self.stdout = _FakeStreamReader(self._read_stdout)
        self.stderr = _FakeStreamReader(self._read_stderr)
        self.returncode = 0
        self.wait = _FakeAsyncMethod(self._wait)

    async def _read_stdout(self) -> str:
        await self._ensure_ran()
        return self._stdout_text

    async def _read_stderr(self) -> str:
        await self._ensure_ran()
        return self._stderr_text

    async def _ensure_ran(self) -> int:
        if self._exec_task is None:
            self._exec_task = asyncio.create_task(self._execute())
        self.returncode = await self._exec_task
        return self.returncode

    async def _wait(self) -> int:
        return await self._ensure_ran()

    async def _execute(self) -> int:
        stdin_text = b"".join(self.stdin.chunks).decode("utf-8", errors="replace")
        cmd = self._cmd
        # Handle internal remote apply / pull scripts
        if len(cmd) >= 3 and cmd[0] == "python3" and cmd[1] == "-c" and "tar_b64" in cmd[2]:
            if "curr = {}" in cmd[2]:
                buf = io.BytesIO()
                manifest: dict[str, list[int]] = {}
                with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                    for rel, content in sorted(self._sb.files.items()):
                        info = tarfile.TarInfo(name=rel)
                        info.size = len(content)
                        info.mtime = 0
                        tf.addfile(info, io.BytesIO(content))
                        manifest[rel] = [1, len(content)]
                out = {
                    "tar_b64": base64.b64encode(buf.getvalue()).decode("ascii"),
                    "deletes": [],
                    "manifest": manifest,
                }
                self._stdout_text = json.dumps(out)
            else:
                payload = json.loads(stdin_text)
                b64 = payload.get("tar_b64") or ""
                if b64:
                    raw = base64.b64decode(b64.encode("ascii"))
                    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tf:
                        for member in tf.getmembers():
                            if member.isreg():
                                fh = tf.extractfile(member)
                                if fh is not None:
                                    self._sb.files[member.name] = fh.read()
                for rel in payload.get("deletes") or []:
                    self._sb.files.pop(rel, None)
            return 0

        if cmd == ["sleep_forever"]:
            await asyncio.sleep(5)
            return 0

        if cmd == ["make_openapi"]:
            self._sb.files[".foundry_tmp/openapi.json"] = b'{"openapi": "3.1.0"}\n'
            self._stdout_text = "generated openapi"
            return 0

        if len(cmd) >= 3 and cmd[0] == "sh" and cmd[1] == "-lc" and "nohup " in cmd[2]:
            self._sb.launched_commands.append(cmd[2])
            return 0

        self._sb.executed_commands.append((cmd, self._kwargs))
        self._stdout_text = f"ran:{shlex.join(cmd)}"
        return 0


class _FakeRemoteSandbox:
    def __init__(self, object_id: str, create_kwargs: dict[str, Any]) -> None:
        self.object_id = object_id
        self.create_kwargs = create_kwargs
        self.files: dict[str, bytes] = {}
        self.executed_commands: list[tuple[list[str], dict[str, Any]]] = []
        self.launched_commands: list[str] = []
        self.terminated = False
        self.exec = _FakeAsyncMethod(self._exec)
        self.tunnels = _FakeAsyncMethod(self._tunnels)
        self.terminate = _FakeAsyncMethod(self._terminate)

    async def _exec(self, *cmd: str, **kwargs: Any) -> _FakeProcess:
        return _FakeProcess(cmd, self, kwargs)

    async def _tunnels(self, **_kwargs: Any) -> dict[int, _FakeTunnel]:
        ports = self.create_kwargs.get("encrypted_ports") or []
        return {int(p): _FakeTunnel(int(p), self.object_id) for p in ports}

    async def _terminate(self, wait: bool = False) -> None:
        _ = wait
        self.terminated = True


class _FakeModalImage:
    def __init__(self, ref: str) -> None:
        self.ref = ref
        self.steps: list[Any] = []

    def apt_install(self, *pkgs: str) -> _FakeModalImage:
        self.steps.append(("apt", pkgs))
        return self

    def run_commands(self, *cmds: str) -> _FakeModalImage:
        self.steps.append(("run", cmds))
        return self

    def pip_install(self, *pkgs: str) -> _FakeModalImage:
        self.steps.append(("pip", pkgs))
        return self


class _FakeModalSDK:
    def __init__(self) -> None:
        self.created_sandboxes: list[_FakeRemoteSandbox] = []
        self.credentials_used: list[tuple[str, str]] = []
        self.app_lookups: list[str] = []
        self.by_id: dict[str, _FakeRemoteSandbox] = {}

        outer = self

        class _Client:
            from_credentials = _FakeAsyncMethod(outer._from_credentials)

        class _App:
            lookup = _FakeAsyncMethod(outer._lookup_app)

        class _Sandbox:
            create = _FakeAsyncMethod(outer._create_sandbox)
            from_id = _FakeAsyncMethod(outer._from_id)

        class _Image:
            @staticmethod
            def from_registry(ref: str) -> _FakeModalImage:
                return _FakeModalImage(ref)

            @staticmethod
            def debian_slim(python_version: str = "3.12") -> _FakeModalImage:
                return _FakeModalImage(f"debian-slim:{python_version}")

        self.Client = _Client
        self.App = _App
        self.Sandbox = _Sandbox
        self.Image = _Image

    async def _from_credentials(self, token_id: str, token_secret: str) -> SimpleNamespace:
        self.credentials_used.append((token_id, token_secret))
        return SimpleNamespace(token_id=token_id)

    async def _lookup_app(
        self,
        name: str,
        *,
        create_if_missing: bool = False,
        client: Any = None,
    ) -> SimpleNamespace:
        _ = create_if_missing, client
        self.app_lookups.append(name)
        return SimpleNamespace(name=name)

    async def _create_sandbox(self, **kwargs: Any) -> _FakeRemoteSandbox:
        sb_id = f"sb_fake_{len(self.created_sandboxes) + 1:02d}"
        sb = _FakeRemoteSandbox(sb_id, kwargs)
        self.created_sandboxes.append(sb)
        self.by_id[sb_id] = sb
        return sb

    async def _from_id(self, sandbox_id: str, *, client: Any = None) -> _FakeRemoteSandbox:
        _ = client
        return self.by_id[sandbox_id]


def _make_tar_with_entry(
    name: str,
    *,
    entry_type: bytes = tarfile.REGTYPE,
    payload: bytes = b"x",
    linkname: str = "",
) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(name=name)
        info.type = entry_type
        info.linkname = linkname
        if entry_type == tarfile.REGTYPE:
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
        else:
            tf.addfile(info)
    return buf.getvalue()


def test_remote_sync_pack_and_unpack_blocks_symlinks_traversal_git_and_yaml_bombs(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    (src / "backend" / "app").mkdir(parents=True)
    (src / "backend" / "app" / "main.py").write_text("app = None\n", encoding="utf-8")
    (src / ".foundry_tmp").mkdir()
    (src / ".foundry_tmp" / "openapi.json").write_text('{"openapi":"3.1.0"}\n', encoding="utf-8")
    (src / "backend" / "__pycache__").mkdir()
    (src / "backend" / "__pycache__" / "junk.pyc").write_bytes(b"123")

    # Pack succeeds on .git-free dir and skips __pycache__ while preserving .foundry_tmp
    archive = pack_workspace_tar(src)
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tf:
        names = tf.getnames()
    assert "backend/app/main.py" in names
    assert ".foundry_tmp/openapi.json" in names
    assert not any("__pycache__" in n for n in names)

    # Rejects .git inside workspace
    (src / ".git").mkdir()
    with pytest.raises(ForbiddenGitMetaError):
        pack_workspace_tar(src)
    (src / ".git").rmdir()

    # Valid extraction succeeds
    dest = tmp_path / "dest"
    written = unpack_workspace_tar(archive, dest)
    assert written == [".foundry_tmp/openapi.json", "backend/app/main.py"]
    assert (dest / "backend" / "app" / "main.py").read_text(encoding="utf-8") == "app = None\n"

    # Security rejections BEFORE writing anything to dest
    evil_target = dest / "should_not_exist.txt"
    symlink_tar = _make_tar_with_entry(
        "evil_link", entry_type=tarfile.SYMTYPE, linkname="/etc/passwd"
    )
    with pytest.raises(SymlinkViolationError):
        unpack_workspace_tar(symlink_tar, dest)
    assert not (dest / "evil_link").exists()

    hardlink_tar = _make_tar_with_entry(
        "hard_link", entry_type=tarfile.LNKTYPE, linkname="etc/shadow"
    )
    with pytest.raises(SymlinkViolationError):
        unpack_workspace_tar(hardlink_tar, dest)

    fifo_tar = _make_tar_with_entry("pipe_node", entry_type=tarfile.FIFOTYPE)
    with pytest.raises(SpecialFileViolationError):
        unpack_workspace_tar(fifo_tar, dest)

    traversal_tar = _make_tar_with_entry("../escape.txt", payload=b"owned")
    with pytest.raises(PathTraversalError):
        unpack_workspace_tar(traversal_tar, dest)
    assert not evil_target.exists()

    abs_tar = _make_tar_with_entry("/etc/cron.d/pwn", payload=b"bad")
    with pytest.raises(PathTraversalError):
        unpack_workspace_tar(abs_tar, dest)

    git_tar = _make_tar_with_entry(".git/config", payload=b"[core]\nfsmonitor=evil\n")
    with pytest.raises(ForbiddenGitMetaError):
        unpack_workspace_tar(git_tar, dest)

    # Tar bomb / size limit
    big_tar = _make_tar_with_entry("huge.bin", payload=b"a" * 2048)
    with pytest.raises(WorkspaceViolationError, match="size limit"):
        unpack_workspace_tar(big_tar, dest, max_member_bytes=1024)

    # YAML alias bomb
    aliases = "\n".join("  - *a" for _ in range(40))
    yaml_payload = f"root: &a 1\nitems:\n{aliases}\n".encode()
    yaml_tar = _make_tar_with_entry("bomb.yaml", payload=yaml_payload)
    with pytest.raises(YamlBombError):
        unpack_workspace_tar(yaml_tar, dest)


@pytest.mark.asyncio
async def test_modal_provider_hardening_isolation_sync_and_semaphore(tmp_path: Path) -> None:
    fake_sdk = _FakeModalSDK()
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "backend").mkdir()
    (ws / "backend" / "app.py").write_text("print('hi')\n", encoding="utf-8")

    sem = HeavyExecSemaphore(max_slots=2)
    cfg = ModalSandboxConfig(
        app_name="foundry-test-app",
        token_id="ak-test-123",
        token_secret="as-test-456",
        timeout_s=900,
        idle_timeout_s=180,
    )
    provider = ModalSandboxProvider(
        RuntimeConfig(),
        sem,
        cfg,
        sdk_loader=lambda: fake_sdk,
        scanner=SecretScanner(),
    )
    assert isinstance(provider, SandboxProvider)
    assert isinstance(provider, PreviewCapableSandboxProvider)

    # Rejects .git inside workspace
    (ws / ".git").mkdir()
    with pytest.raises(SandboxError, match="\\.git-free"):
        await provider.create("t_1", "foundry-sandbox:local", ws, {})
    (ws / ".git").rmdir()

    # Rejects API keys / secret tokens in env
    with pytest.raises(SandboxError, match="Secrets cannot enter sandbox"):
        await provider.create("t_1", "foundry-sandbox:local", ws, {"OPENAI_API_KEY": "nope"})
    with pytest.raises(SecretLeakError):
        await provider.create(
            "t_1", "foundry-sandbox:local", ws, {"FOO": "sk-proj-abc123456789012345"}
        )

    sbx = await provider.create(
        "t_1",
        "foundry-sandbox:local",
        ws,
        {"APP_ENV": "test"},
    )
    assert sbx.provider == "modal"
    assert sbx.container_id == "sb_fake_01"
    assert fake_sdk.credentials_used == [("ak-test-123", "as-test-456")]
    assert fake_sdk.app_lookups == ["foundry-test-app"]

    remote_sb = fake_sdk.created_sandboxes[0]
    assert remote_sb.create_kwargs["block_network"] is True
    assert "encrypted_ports" not in remote_sb.create_kwargs
    assert remote_sb.create_kwargs["memory"] == 1536
    assert remote_sb.create_kwargs["idle_timeout"] == 180
    assert remote_sb.create_kwargs["timeout"] == 900
    assert remote_sb.files["backend/app.py"] == b"print('hi')\n"

    # Fail closed on network=True when block_network=True
    with pytest.raises(SandboxError, match="block_network=True"):
        await provider.exec(sbx, ["uv", "pip", "install", "httpx"], network=True, heavy=True)

    # Running exec pulls new files (.foundry_tmp/openapi.json) back to local workspace
    res = await provider.exec(sbx, ["make_openapi"], network=False, heavy=True)
    assert res.exit_code == 0
    assert res.timed_out is False
    assert (ws / ".foundry_tmp" / "openapi.json").read_text(encoding="utf-8").strip() == (
        '{"openapi": "3.1.0"}'
    )

    # Timeout returns exit_code=124, timed_out=True
    timeout_res = await provider.exec(sbx, ["sleep_forever"], timeout_s=0.05)  # type: ignore[arg-type]
    assert timeout_res.exit_code == 124
    assert timeout_res.timed_out is True

    # Priority semaphore ordering (G5 before G1/G2)
    single_sem = HeavyExecSemaphore(max_slots=1)
    prio_provider = ModalSandboxProvider(
        RuntimeConfig(),
        single_sem,
        cfg,
        sdk_loader=lambda: fake_sdk,
    )
    sbx2 = await prio_provider.create("t_2", "foundry-sandbox:local", ws, {})
    order: list[str] = []
    entered = asyncio.Event()
    release = asyncio.Event()

    async def _hold() -> None:
        async with single_sem.acquire(ExecPriority.IMPLEMENT_G1_G2):
            order.append("hold_start")
            entered.set()
            await release.wait()
            order.append("hold_end")

    async def _run(label: str, prio: ExecPriority) -> None:
        await prio_provider.exec(sbx2, [label], heavy=True, priority=prio)
        order.append(label)

    t_hold = asyncio.create_task(_hold())
    await entered.wait()
    t_low = asyncio.create_task(_run("impl", ExecPriority.IMPLEMENT_G1_G2))
    await asyncio.sleep(0)
    t_high = asyncio.create_task(_run("merge_g5", ExecPriority.MERGE_QUEUE_G5))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(t_hold, t_low, t_high)
    assert order == ["hold_start", "hold_end", "merge_g5", "impl"]

    await provider.destroy(sbx)
    assert remote_sb.terminated is True
    # Destroy is idempotent
    await provider.destroy(sbx)


@pytest.mark.asyncio
async def test_modal_provider_preview_tunnels_and_start_server(tmp_path: Path) -> None:
    fake_sdk = _FakeModalSDK()
    ws = tmp_path / "preview_ws"
    ws.mkdir()
    (ws / "frontend").mkdir()
    (ws / "frontend" / "index.html").write_text("<h1>Foundry Preview</h1>\n", encoding="utf-8")

    cfg = ModalSandboxConfig(token_id="ak-1", token_secret="as-1")
    provider = ModalSandboxProvider(
        RuntimeConfig(),
        HeavyExecSemaphore(2),
        cfg,
        sdk_loader=lambda: fake_sdk,
    )
    sbx = await provider.create(
        "preview_run_1",
        "foundry-sandbox:local",
        ws,
        {},
        preview_ports=[5173],
    )
    remote_sb = fake_sdk.created_sandboxes[0]
    assert remote_sb.create_kwargs["block_network"] is False
    assert remote_sb.create_kwargs["encrypted_ports"] == [5173]
    assert sbx.preview_urls[5173] == "https://sb_fake_01-5173.modal.host"

    port, url = await provider.start_preview_server(
        sbx,
        ["python3", "-m", "http.server", "5173", "--directory", "frontend"],
        port=5173,
        ready_timeout_s=5,
    )
    assert port == 5173
    assert url == "https://sb_fake_01-5173.modal.host"
    assert len(remote_sb.launched_commands) == 1
    assert "http.server 5173" in remote_sb.launched_commands[0]


def test_sandbox_factory_auto_selects_modal_without_docker() -> None:
    assert detect_sandbox_backend("auto", env={}, docker_available=False) == "unconfigured"
    assert (
        detect_sandbox_backend(
            "auto",
            env={"MODAL_TOKEN_ID": "ak-x", "MODAL_TOKEN_SECRET": "as-y"},
            docker_available=False,
        )
        == "modal"
    )
    assert detect_sandbox_backend("auto", env={}, docker_available=True) == "docker"


def _build_multi_tenant_cloud_app(
    fake_sdk: _FakeModalSDK,
    *,
    max_preview_sandboxes: int = 2,
    with_modal_provider: bool = True,
) -> tuple[Any, DaemonState, InMemoryBlackboardRepository]:
    repo = InMemoryBlackboardRepository()
    dispatcher = EventDispatcher(repo)
    relay = EventRelay(repo, dispatcher)
    decisions = DecisionService(repo)
    cipher = ServerSecretCipher(master_key="w3-test-master-key-32-characters!!")
    user_store = DatabaseUserStore(repo=repo, cipher=cipher, default_project_name="foundr")

    class _HeaderAuth:
        async def verify_token(self, token: str) -> AuthUser:
            return AuthUser(user_id=token.strip(), auth_mode="clerk")

    provider = None
    if with_modal_provider:
        provider = ModalSandboxProvider(
            RuntimeConfig(),
            HeavyExecSemaphore(2),
            ModalSandboxConfig(
                app_name="foundry-preview-app", token_id="ak-x", token_secret="as-y"
            ),
            sdk_loader=lambda: fake_sdk,
        )

    state = DaemonState(
        repo=repo,
        dispatcher=dispatcher,
        relay=relay,
        decisions=decisions,
        storage_mode="db",
        user_store=user_store,
        auth_mode="clerk",
        auth_provider=_HeaderAuth(),
        sandbox_provider_name="modal" if with_modal_provider else "unconfigured",
        sandbox_provider=provider,
        modal_app_name="foundry-preview-app",
        max_active_preview_sandboxes=max_preview_sandboxes,
    )
    return create_app(state), state, repo


def test_preview_api_routes_multi_tenant_cap_and_cloud_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_sdk = _FakeModalSDK()
    app, state, _repo = _build_multi_tenant_cloud_app(fake_sdk, max_preview_sandboxes=1)

    with TestClient(app) as client:
        alice_hdr = {"Authorization": "Bearer user_alice"}
        bob_hdr = {"Authorization": "Bearer user_bob"}

        # Runtime settings advertise Modal provider
        rt = client.get("/api/settings/runtime", headers=alice_hdr)
        assert rt.status_code == 200
        assert rt.json()["sandbox_provider"] == "modal"
        assert rt.json()["modal_configured"] is True
        assert rt.json()["modal_app_name"] == "foundry-preview-app"

        # Alice creates Run 1 & Run 2
        r1 = client.post("/api/runs", json={"prompt": "Build app 1"}, headers=alice_hdr).json()[
            "run"
        ]["id"]
        r2 = client.post("/api/runs", json={"prompt": "Build app 2"}, headers=alice_hdr).json()[
            "run"
        ]["id"]

        # Cloud mode env=local must NOT falsely claim 127.0.0.1 is available
        loc = client.get(f"/api/preview/{r1}/url?env=local", headers=alice_hdr)
        assert loc.status_code == 200
        assert loc.json()["available"] is False
        assert loc.json()["url"] is None

        # Alice starts live Modal preview for r1
        started = client.post(
            f"/api/preview/{r1}/sandbox",
            json={"port": 5173, "target": "frontend"},
            headers=alice_hdr,
        )
        assert started.status_code == 200, started.text
        s_body = started.json()
        assert s_body["env"] == "sandbox"
        assert s_body["available"] is True
        assert s_body["provider"] == "modal"
        assert s_body["url"] == "https://sb_fake_01-5173.modal.host"

        # GET env=sandbox resolves active tunnel URL
        got = client.get(f"/api/preview/{r1}/url?env=sandbox", headers=alice_hdr)
        assert got.status_code == 200
        assert got.json()["url"] == "https://sb_fake_01-5173.modal.host"
        assert got.json()["available"] is True

        # Cross-tenant isolation: Bob cannot read/start/stop Alice's run preview
        assert client.get(f"/api/preview/{r1}/url?env=sandbox", headers=bob_hdr).status_code == 404
        assert (
            client.post(f"/api/preview/{r1}/sandbox", json={}, headers=bob_hdr).status_code == 404
        )
        assert client.delete(f"/api/preview/{r1}/sandbox", headers=bob_hdr).status_code == 404

        # Cap enforcement: max_active_preview_sandboxes=1 blocks r2 with 429
        cap_res = client.post(
            f"/api/preview/{r2}/sandbox",
            json={"port": 5173, "target": "frontend"},
            headers=alice_hdr,
        )
        assert cap_res.status_code == 429

        # Stop deletes remote sandbox and clears URL
        stopped = client.delete(f"/api/preview/{r1}/sandbox", headers=alice_hdr)
        assert stopped.status_code == 200
        assert stopped.json()["available"] is False
        assert fake_sdk.created_sandboxes[0].terminated is True

    # Unconfigured provider returns clean 503 instead of crashing
    no_modal_app, _, _ = _build_multi_tenant_cloud_app(fake_sdk, with_modal_provider=False)
    with TestClient(no_modal_app) as client2:
        hdr = {"Authorization": "Bearer user_alice"}
        r_no = client2.post("/api/runs", json={"prompt": "Test"}, headers=hdr).json()["run"]["id"]
        res503 = client2.post(f"/api/preview/{r_no}/sandbox", json={}, headers=hdr)
        assert res503.status_code == 503

    # create_cloud_app() wires Modal when credentials exist and includes Render env vars
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql://u:p@ep-test-pooler.aws.neon.tech/db?sslmode=require"
    )
    monkeypatch.setenv(
        "DATABASE_URL_UNPOOLED", "postgresql://u:p@ep-test.aws.neon.tech/db?sslmode=require"
    )
    monkeypatch.setenv("FOUNDRY_MASTER_KEY", "w3-cloud-factory-master-key-32ch")
    monkeypatch.setenv("CLERK_ISSUER", "https://example.clerk.accounts.dev")
    monkeypatch.setenv("MODAL_TOKEN_ID", "ak-cloud")
    monkeypatch.setenv("MODAL_TOKEN_SECRET", "as-cloud")
    cloud_app = create_cloud_app()
    assert cloud_app.state.daemon.sandbox_provider_name == "modal"
    assert cloud_app.state.daemon.sandbox_provider is not None

    render_doc = yaml.safe_load(Path("render.yaml").read_text(encoding="utf-8"))
    env_keys = {item["key"] for item in render_doc["services"][0]["envVars"]}
    assert {
        "FOUNDRY_SANDBOX_PROVIDER",
        "FOUNDRY_MODAL_APP_NAME",
        "MODAL_TOKEN_ID",
        "MODAL_TOKEN_SECRET",
    } <= env_keys


def test_cli_sandbox_check_succeeds_with_modal_without_docker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CliRunner()
    empty_infra = tmp_path / "no_infra"
    empty_infra.mkdir()

    monkeypatch.setenv("MODAL_TOKEN_ID", "ak-cli")
    monkeypatch.setenv("MODAL_TOKEN_SECRET", "as-cli")
    monkeypatch.setattr("foundry.cli.main.shutil.which", lambda _name: None)

    res = runner.invoke(cli_app, ["sandbox", "check", "--infra-dir", str(empty_infra)])
    assert res.exit_code == 0, res.stdout
    assert "Modal Python SDK: installed" in res.stdout
    assert "Active default sandbox backend: modal" in res.stdout

    # Without Modal credentials and without Docker/infra files, exit code is non-zero
    monkeypatch.delenv("MODAL_TOKEN_ID", raising=False)
    monkeypatch.delenv("MODAL_TOKEN_SECRET", raising=False)
    assert os.environ.get("MODAL_TOKEN_ID") is None
    bad = runner.invoke(cli_app, ["sandbox", "check", "--infra-dir", str(empty_infra)])
    assert bad.exit_code != 0
