"""Async stdio JSON-RPC 2.0 ACP client and write-set permission policy evaluator."""

from __future__ import annotations

import asyncio
import contextlib
import json
import shlex
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from foundry.acp.protocol import (
    ACPError,
    ACPInitializeResult,
    ACPPermissionCallback,
    ACPPermissionDecision,
    ACPPermissionRequest,
    ACPPromptResult,
    ACPServerConfig,
    ACPSessionUpdate,
    ACPUpdateCallback,
)
from foundry.sandbox.protocol import PackageInstallPolicy
from foundry.security.workspace_guard import (
    WorkspaceViolationError,
    is_forbidden_git_meta,
    normalize_repo_path,
    path_in_write_set,
)

_STDIO_LIMIT_BYTES = 4 * 1024 * 1024
_WRITE_KINDS = frozenset({"edit", "write", "delete", "move"})
_WRITE_TOOL_HINTS = ("write", "edit", "patch", "replace", "create", "delete", "remove", "rename")


def _select_option_id(options: Sequence[dict[str, Any]], *, allow: bool) -> str | None:
    preferred_kinds = (
        ("allow_once", "allow_always", "allow")
        if allow
        else ("reject_once", "reject_always", "reject")
    )
    for target in preferred_kinds:
        for opt in options:
            kind = str(opt.get("kind") or "").lower()
            opt_id = str(opt.get("optionId") or opt.get("id") or "")
            if opt_id and (kind == target or opt_id.lower() == target):
                return opt_id
    for opt in options:
        kind = str(opt.get("kind") or "").lower()
        opt_id = str(opt.get("optionId") or opt.get("id") or "")
        if not opt_id:
            continue
        if allow and "allow" in kind:
            return opt_id
        if not allow and ("reject" in kind or "deny" in kind):
            return opt_id
    return None


def _normalize_candidate_path(raw_path: str, workspace_dir: Path) -> str:
    candidate = raw_path.strip()
    if not candidate or "\x00" in candidate:
        raise WorkspaceViolationError(f"Invalid path in ACP permission request: {raw_path!r}")
    p = Path(candidate)
    if p.is_absolute():
        ws_resolved = workspace_dir.resolve()
        try:
            rel = p.resolve(strict=False).relative_to(ws_resolved).as_posix()
        except ValueError as exc:
            raise WorkspaceViolationError(
                f"Path escapes sandbox workspace '{workspace_dir}': {raw_path}"
            ) from exc
        return normalize_repo_path(rel, allow_directory_slash=True)
    return normalize_repo_path(candidate, allow_directory_slash=True)


def _split_command_tokens(command: str) -> list[str]:
    try:
        return shlex.split(command, posix=True)
    except ValueError:
        return command.split()


def _detect_package_installs(tokens: Sequence[str]) -> tuple[str, list[str]] | None:
    if not tokens:
        return None
    # Scan past simple leading env assignments like FOO=bar
    idx = 0
    while idx < len(tokens) and "=" in tokens[idx] and not tokens[idx].startswith("-"):
        idx += 1
    rem = list(tokens[idx:])
    if not rem:
        return None

    head = Path(rem[0]).name.lower()
    if head in {"pip", "pip3"} and len(rem) >= 2 and rem[1] == "install":
        specs = [t for t in rem[2:] if t and not t.startswith("-")]
        return ("python", specs)
    if head == "uv" and len(rem) >= 3 and rem[1] == "pip" and rem[2] == "install":
        specs = [t for t in rem[3:] if t and not t.startswith("-")]
        return ("python", specs)
    if head == "uv" and len(rem) >= 2 and rem[1] == "add":
        specs = [t for t in rem[2:] if t and not t.startswith("-")]
        return ("python", specs)
    if head == "npm" and len(rem) >= 2 and rem[1] in {"install", "i"}:
        specs = [t for t in rem[2:] if t and not t.startswith("-")]
        return ("npm", specs)
    if head in {"pnpm", "yarn"} and len(rem) >= 2 and rem[1] == "add":
        specs = [t for t in rem[2:] if t and not t.startswith("-")]
        return ("npm", specs)
    return None


def _command_invokes_git(tokens: Sequence[str]) -> bool:
    for i, tok in enumerate(tokens):
        name = Path(tok).name.lower()
        if name in {"git", "git.exe"} and (
            i == 0 or tokens[i - 1] in {";", "&&", "||", "|", "env", "sudo"}
        ):
            return True
    return False


def evaluate_acp_permission(
    req: ACPPermissionRequest,
    *,
    workspace_dir: Path,
    write_set: Sequence[str],
    package_policy: PackageInstallPolicy | None = None,
    allow_infra: bool = False,
) -> ACPPermissionDecision:
    """Enforce Foundry write-set, .git-free, and curated package-install guardrails for ACP."""
    allow_opt = _select_option_id(req.options, allow=True)
    reject_opt = _select_option_id(req.options, allow=False)

    lower_tool = req.tool_name.lower()
    lower_kind = req.kind.lower()
    is_write_op = lower_kind in _WRITE_KINDS or any(h in lower_tool for h in _WRITE_TOOL_HINTS)

    if req.paths or is_write_op:
        if is_write_op and not req.paths:
            return ACPPermissionDecision(
                allowed=False,
                option_id=reject_opt,
                reason=f"Denied write tool '{req.tool_name}' with no declared target path.",
            )
        for raw_path in req.paths:
            try:
                norm_rel = _normalize_candidate_path(raw_path, workspace_dir)
            except WorkspaceViolationError as exc:
                return ACPPermissionDecision(allowed=False, option_id=reject_opt, reason=str(exc))
            if is_forbidden_git_meta(norm_rel, allow_infra=allow_infra):
                return ACPPermissionDecision(
                    allowed=False,
                    option_id=reject_opt,
                    reason=f"Denied forbidden git metadata path '{norm_rel}'.",
                )
            if is_write_op and not path_in_write_set(norm_rel, write_set):
                return ACPPermissionDecision(
                    allowed=False,
                    option_id=reject_opt,
                    reason=f"Denied edit to '{norm_rel}': outside reserved write set.",
                )

    if req.command:
        tokens = _split_command_tokens(req.command)
        if _command_invokes_git(tokens):
            return ACPPermissionDecision(
                allowed=False,
                option_id=reject_opt,
                reason="Denied git command inside .git-free ACP workspace.",
            )
        pkg_install = _detect_package_installs(tokens)
        if pkg_install is not None:
            ecosystem, specs = pkg_install
            for spec in specs:
                if package_policy is None or not package_policy.is_allowed(ecosystem, spec):
                    return ACPPermissionDecision(
                        allowed=False,
                        option_id=reject_opt,
                        reason=(
                            f"Denied unplanned {ecosystem} package install '{spec}' "
                            "(not in curated allowlist or human-approved set)."
                        ),
                    )

    return ACPPermissionDecision(allowed=True, option_id=allow_opt, reason="Allowed by policy.")


def _extract_permission_paths(tool_call: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    locations = tool_call.get("locations")
    if isinstance(locations, list):
        for loc in locations:
            if isinstance(loc, dict) and isinstance(loc.get("path"), str):
                paths.append(loc["path"])
    raw_input = tool_call.get("rawInput")
    if isinstance(raw_input, dict):
        for key in ("path", "file_path", "target_path", "filename"):
            val = raw_input.get(key)
            if isinstance(val, str) and val.strip():
                paths.append(val)
        multi = raw_input.get("paths")
        if isinstance(multi, list):
            for val in multi:
                if isinstance(val, str) and val.strip():
                    paths.append(val)
    return list(dict.fromkeys(paths))


def _extract_permission_command(tool_call: dict[str, Any]) -> str | None:
    raw_input = tool_call.get("rawInput")
    if isinstance(raw_input, dict):
        for key in ("command", "cmd", "command_line"):
            val = raw_input.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, list) and all(isinstance(x, str) for x in val):
                return " ".join(val)
    return None


def _parse_session_update(params: dict[str, Any]) -> ACPSessionUpdate:
    session_id = str(params.get("sessionId") or "")
    update = params.get("update")
    if not isinstance(update, dict):
        return ACPSessionUpdate(session_id=session_id, kind="unknown", raw=params)

    kind = str(update.get("sessionUpdate") or update.get("kind") or "unknown")
    text = ""
    content = update.get("content")
    if isinstance(content, dict) and isinstance(content.get("text"), str):
        text = content["text"]
    elif isinstance(content, str):
        text = content
    elif isinstance(update.get("text"), str):
        text = update["text"]

    tool_name = None
    for key in ("title", "name", "toolName"):
        if isinstance(update.get(key), str) and update[key].strip():
            tool_name = update[key].strip()
            break
    tool_status = str(update["status"]) if isinstance(update.get("status"), str) else None
    return ACPSessionUpdate(
        session_id=session_id,
        kind=kind,
        text=text,
        tool_name=tool_name,
        tool_status=tool_status,
        raw=update,
    )


class StdioACPClient:
    """Newline-delimited JSON-RPC 2.0 ACP client communicating over subprocess stdio."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        if not command:
            raise ACPError("ACP command cannot be empty.")
        self._command = list(command)
        self._cwd = cwd
        self._env = env
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._write_lock = asyncio.Lock()
        self._next_id = 1
        self._pending: dict[int | str, asyncio.Future[dict[str, Any]]] = {}
        self._on_update: ACPUpdateCallback | None = None
        self._on_permission: ACPPermissionCallback | None = None
        self._updates: list[ACPSessionUpdate] = []
        self._denied_permissions: list[str] = []
        self._closed = False

    async def start(self) -> None:
        if self._proc is not None:
            return
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *self._command,
                cwd=str(self._cwd) if self._cwd is not None else None,
                env=self._env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=_STDIO_LIMIT_BYTES,
            )
        except OSError as exc:
            raise ACPError(f"Failed to start ACP process '{self._command[0]}': {exc}") from exc
        self._reader_task = asyncio.create_task(self._reader_loop(), name="foundry-acp-reader")

    async def _send_json(self, payload: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise ACPError("ACP process stdin is not open.")
        line = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        async with self._write_lock:
            self._proc.stdin.write(line)
            await self._proc.stdin.drain()

    async def _request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout_s: float,
    ) -> dict[str, Any]:
        if self._proc is None:
            raise ACPError("ACP client has not been started.")
        req_id = self._next_id
        self._next_id += 1
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut
        try:
            await self._send_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": method,
                    "params": params,
                }
            )
            return await asyncio.wait_for(fut, timeout=timeout_s)
        except TimeoutError as exc:
            self._pending.pop(req_id, None)
            raise ACPError(f"ACP request '{method}' timed out after {timeout_s:.1f}s.") from exc
        except BaseException:
            self._pending.pop(req_id, None)
            raise

    async def _handle_inbound_request(
        self,
        req_id: int | str,
        method: str,
        params: dict[str, Any],
    ) -> None:
        if method == "session/request_permission":
            raw_tc = params.get("toolCall")
            tool_call: dict[str, Any] = raw_tc if isinstance(raw_tc, dict) else {}
            raw_options = params.get("options")
            options = (
                [opt for opt in raw_options if isinstance(opt, dict)]
                if isinstance(raw_options, list)
                else []
            )
            perm_req = ACPPermissionRequest(
                request_id=req_id,
                session_id=str(params.get("sessionId") or ""),
                tool_name=str(
                    tool_call.get("name")
                    or tool_call.get("title")
                    or tool_call.get("toolName")
                    or "unknown_tool"
                ),
                title=str(tool_call.get("title") or ""),
                kind=str(tool_call.get("kind") or ""),
                paths=_extract_permission_paths(tool_call),
                command=_extract_permission_command(tool_call),
                options=options,
                raw=params,
            )
            if self._on_permission is not None:
                decision = await self._on_permission(perm_req)
            else:
                decision = ACPPermissionDecision(
                    allowed=False,
                    option_id=_select_option_id(options, allow=False),
                    reason="No permission callback configured; denied by default.",
                )
            if not decision.allowed:
                self._denied_permissions.append(decision.reason or perm_req.tool_name)
            outcome: dict[str, Any]
            if decision.option_id:
                outcome = {"outcome": "selected", "optionId": decision.option_id}
            else:
                outcome = {"outcome": "cancelled"}
            await self._send_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"outcome": outcome},
                }
            )
            return

        await self._send_json(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not supported by Foundry: {method}"},
            }
        )

    async def _reader_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            while True:
                raw_line = await self._proc.stdout.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue

                if "method" in msg and "id" in msg:
                    raw_params = msg.get("params")
                    params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
                    await self._handle_inbound_request(msg["id"], str(msg["method"]), params)
                    continue

                if "method" in msg and "id" not in msg:
                    if str(msg["method"]) == "session/update":
                        raw_upd_params = msg.get("params")
                        upd_params: dict[str, Any] = (
                            raw_upd_params if isinstance(raw_upd_params, dict) else {}
                        )
                        upd = _parse_session_update(upd_params)
                        self._updates.append(upd)
                        if self._on_update is not None:
                            await self._on_update(upd)
                    continue

                if "id" in msg:
                    fut = self._pending.pop(msg["id"], None)
                    if fut is not None and not fut.done():
                        if "error" in msg and isinstance(msg["error"], dict):
                            err_msg = str(msg["error"].get("message") or msg["error"])
                            fut.set_exception(ACPError(err_msg))
                        else:
                            res = msg.get("result")
                            fut.set_result(res if isinstance(res, dict) else {"value": res})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._fail_pending(ACPError(f"ACP reader error: {exc}"))
        finally:
            if not self._closed:
                self._fail_pending(ACPError("ACP subprocess closed unexpectedly."))

    def _fail_pending(self, exc: ACPError) -> None:
        for req_id, fut in list(self._pending.items()):
            self._pending.pop(req_id, None)
            if not fut.done():
                fut.set_exception(exc)

    async def initialize(self, *, timeout_s: float = 15.0) -> ACPInitializeResult:
        res = await self._request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientInfo": {"name": "foundry", "version": "0.5.0"},
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                },
            },
            timeout_s=timeout_s,
        )
        raw_info = res.get("agentInfo")
        info: dict[str, Any] = raw_info if isinstance(raw_info, dict) else {}
        raw_caps = res.get("agentCapabilities")
        caps: dict[str, Any] = raw_caps if isinstance(raw_caps, dict) else {}
        return ACPInitializeResult(
            protocol_version=int(res.get("protocolVersion") or 1),
            server_name=str(info["name"]) if info.get("name") is not None else None,
            server_version=str(info["version"]) if info.get("version") is not None else None,
            capabilities=caps,
        )

    async def new_session(
        self,
        cwd: Path,
        *,
        mcp_servers: Sequence[dict[str, Any]] = (),
        timeout_s: float = 15.0,
    ) -> str:
        resolved_cwd = await asyncio.to_thread(cwd.resolve)
        res = await self._request(
            "session/new",
            {
                "cwd": str(resolved_cwd),
                "mcpServers": list(mcp_servers),
            },
            timeout_s=timeout_s,
        )
        session_id = str(res.get("sessionId") or "").strip()
        if not session_id:
            raise ACPError("ACP `session/new` returned no sessionId.")
        return session_id

    async def prompt(
        self,
        session_id: str,
        text: str,
        *,
        on_update: ACPUpdateCallback | None = None,
        on_permission: ACPPermissionCallback | None = None,
        timeout_s: float = 600.0,
    ) -> ACPPromptResult:
        self._updates = []
        self._denied_permissions = []
        self._on_update = on_update
        self._on_permission = on_permission
        try:
            res = await self._request(
                "session/prompt",
                {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": text}],
                },
                timeout_s=timeout_s,
            )
            chunks = [
                upd.text for upd in self._updates if upd.text and "message" in upd.kind.lower()
            ]
            if not chunks:
                chunks = [upd.text for upd in self._updates if upd.text]
            return ACPPromptResult(
                session_id=session_id,
                stop_reason=str(res.get("stopReason") or "end_turn"),
                text="".join(chunks).strip(),
                updates=list(self._updates),
                denied_permissions=list(self._denied_permissions),
            )
        finally:
            self._on_update = None
            self._on_permission = None

    async def aclose(self) -> None:
        self._closed = True
        self._fail_pending(ACPError("ACP client closed."))
        proc = self._proc
        self._proc = None
        if proc is not None:
            if proc.stdin is not None and not proc.stdin.is_closing():
                with contextlib.suppress(OSError):
                    proc.stdin.close()
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                    with contextlib.suppress(Exception):
                        await proc.wait()
        if self._reader_task is not None and not self._reader_task.done():
            self._reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader_task
        self._reader_task = None


async def probe_acp_server(
    config: ACPServerConfig,
    *,
    cwd: Path | None = None,
    command_override: Sequence[str] | None = None,
    timeout_s: float = 10.0,
) -> tuple[bool, ACPInitializeResult | None, str | None]:
    """Verify an official local ACP binary starts and completes the `initialize` handshake."""
    cmd = list(command_override or config.command)
    if not cmd:
        return False, None, "Empty ACP command."
    cmd0 = cmd[0]
    binary_ok = await asyncio.to_thread(Path(cmd0).is_file) or shutil.which(cmd0) is not None
    if not binary_ok:
        return False, None, f"Binary '{cmd0}' not found on PATH. {config.install_hint}"

    client = StdioACPClient(cmd, cwd=cwd)
    try:
        await client.start()
        init_res = await client.initialize(timeout_s=timeout_s)
        return True, init_res, None
    except ACPError as exc:
        return False, None, str(exc)
    finally:
        await client.aclose()
