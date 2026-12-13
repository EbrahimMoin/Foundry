"""Hardened workspace inspection, diff parsing, ZIP bundling, and DB snapshot helpers."""

from __future__ import annotations

import base64
import hashlib
import io
import os
import re
import tarfile
import tempfile
import zipfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from foundry.blackboard.models import RunWorkspaceSnapshotRecord
from foundry.sandbox.remote_sync import (
    DEFAULT_MAX_MEMBER_BYTES,
    REMOTE_IGNORED_DIRS,
    pack_workspace_tar,
    unpack_workspace_tar,
)
from foundry.sandbox.workspace_sync import sync_worktree_to_workspace
from foundry.security.hardened_git import GitError, HardenedGit
from foundry.security.workspace_guard import (
    ForbiddenGitMetaError,
    SpecialFileViolationError,
    SymlinkViolationError,
    WorkspaceViolationError,
    is_forbidden_git_meta,
    normalize_repo_path,
    validate_workspace_tree,
)

MAX_SNAPSHOT_ARCHIVE_BYTES = 15 * 1024 * 1024  # 15 MiB (Render Free + Neon Free safe)
MAX_PREVIEW_FILE_BYTES = 512 * 1024  # 512 KiB per Code Explorer file preview
MAX_DIFF_PATCH_CHARS = 32_000

_EXT_LANG_MAP: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "jsx",
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".md": "markdown",
    ".sql": "sql",
    ".css": "css",
    ".html": "html",
    ".toml": "toml",
    ".sh": "bash",
    ".env": "dotenv",
    ".ini": "ini",
    ".mako": "mako",
}

_DIFF_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")


def detect_language(path: str) -> str:
    """Infer a concise syntax/language label for a repository-relative path."""
    name = Path(path).name
    if name == "Dockerfile" or name.startswith("Dockerfile."):
        return "dockerfile"
    if name in {"Makefile", "Justfile"}:
        return "makefile"
    suffix = Path(name).suffix.lower()
    return _EXT_LANG_MAP.get(suffix, "text")


def is_binary_payload(payload: bytes) -> bool:
    """Heuristic binary check using NUL bytes in the leading 8 KiB."""
    return b"\x00" in payload[:8192]


def parse_unified_diff(diff_text: str) -> list[dict[str, Any]]:
    """Split a `git diff` unified patch into per-file status and hunk records."""
    if not diff_text.strip():
        return []

    chunks: list[list[str]] = []
    current: list[str] = []
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            if current:
                chunks.append(current)
            current = [line]
        elif current:
            current.append(line)
    if current:
        chunks.append(current)

    results: list[dict[str, Any]] = []
    for lines in chunks:
        header = _DIFF_HEADER_RE.match(lines[0])
        raw_a = header.group(1) if header else ""
        raw_b = header.group(2) if header else ""
        status = "modified"
        target_path = raw_b or raw_a
        for ln in lines[1:8]:
            if ln.startswith("new file mode"):
                status = "added"
                break
            if ln.startswith("deleted file mode"):
                status = "deleted"
                target_path = raw_a or raw_b
                break
        try:
            norm_path = normalize_repo_path(target_path)
        except WorkspaceViolationError:
            continue
        if is_forbidden_git_meta(norm_path, allow_infra=True):
            continue

        additions = 0
        deletions = 0
        for ln in lines[1:]:
            if ln.startswith(("+++", "---", "@@")):
                continue
            if ln.startswith("+"):
                additions += 1
            elif ln.startswith("-"):
                deletions += 1

        patch = "\n".join(lines)
        if len(patch) > MAX_DIFF_PATCH_CHARS:
            patch = patch[:MAX_DIFF_PATCH_CHARS] + "\n... [diff truncated]"

        results.append(
            {
                "path": norm_path,
                "status": status,
                "additions": additions,
                "deletions": deletions,
                "patch": patch,
            }
        )
    results.sort(key=lambda item: str(item["path"]))
    return results


def _decode_file_preview(payload: bytes) -> tuple[str, int, bool, bool]:
    size = len(payload)
    if is_binary_payload(payload):
        return "", size, True, False
    truncated = size > MAX_PREVIEW_FILE_BYTES
    sliced = payload[:MAX_PREVIEW_FILE_BYTES] if truncated else payload
    text = sliced.decode("utf-8", errors="replace")
    return text, size, False, truncated


def list_workspace_files_from_dir(root: Path) -> list[dict[str, Any]]:
    """List sorted regular non-ignored files in a workspace or git repo directory."""
    if not root.exists():
        return []
    has_git = (root / ".git").exists()
    validate_workspace_tree(root, ignore_git_dir=has_git)

    entries: list[dict[str, Any]] = []
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in REMOTE_IGNORED_DIRS and not (current == root and d == ".git")
        )
        for fname in sorted(filenames):
            fpath = current / fname
            if current == root and fname == ".git":
                continue
            rel = normalize_repo_path(fpath.relative_to(root).as_posix())
            if is_forbidden_git_meta(rel, allow_infra=True):
                continue
            payload = fpath.read_bytes()
            entries.append(
                {
                    "path": rel,
                    "size": len(payload),
                    "sha256": hashlib.sha256(payload).hexdigest(),
                    "language": detect_language(rel),
                    "is_binary": is_binary_payload(payload),
                }
            )
    entries.sort(key=lambda item: str(item["path"]))
    return entries


def read_workspace_file_from_dir(root: Path, rel_path: str) -> tuple[str, int, bool, bool]:
    """Validate and read a single workspace file from a host directory."""
    norm = normalize_repo_path(rel_path)
    if is_forbidden_git_meta(norm, allow_infra=True):
        raise ForbiddenGitMetaError(f"Access to git metadata is forbidden: {norm}")

    has_git = (root / ".git").exists()
    validate_workspace_tree(root, ignore_git_dir=has_git)
    resolved_root = root.resolve()
    target = (resolved_root / norm).resolve(strict=False)
    if resolved_root not in target.parents or target.is_symlink():
        raise WorkspaceViolationError(f"Invalid workspace file path: {norm}")
    if not target.is_file():
        raise FileNotFoundError(f"File not found in workspace: {norm}")

    payload = target.read_bytes()
    return _decode_file_preview(payload)


def read_workspace_file_from_snapshot(
    snapshot: RunWorkspaceSnapshotRecord,
    rel_path: str,
) -> tuple[str, int, bool, bool]:
    """Validate path and read a single file directly from a persisted tar.gz snapshot."""
    norm = normalize_repo_path(rel_path)
    if is_forbidden_git_meta(norm, allow_infra=True):
        raise ForbiddenGitMetaError(f"Access to git metadata is forbidden: {norm}")

    archive_bytes = base64.b64decode(snapshot.archive_gzip_b64.encode("ascii"))
    try:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:*") as tf:
            for member in tf.getmembers():
                raw_name = member.name.strip()
                if member.isdir():
                    continue
                if member.issym() or member.islnk():
                    raise SymlinkViolationError(f"Symlink rejected in snapshot: {raw_name}")
                if member.isfifo() or member.ischr() or member.isblk() or member.isdev():
                    raise SpecialFileViolationError(f"Special file in snapshot: {raw_name}")
                member_norm = normalize_repo_path(raw_name)
                if member_norm != norm:
                    continue
                if not member.isreg() or member.size > DEFAULT_MAX_MEMBER_BYTES:
                    raise WorkspaceViolationError(f"Invalid snapshot member '{member_norm}'")
                fh = tf.extractfile(member)
                if fh is None:
                    raise FileNotFoundError(f"File not readable in snapshot: {norm}")
                payload = fh.read(DEFAULT_MAX_MEMBER_BYTES + 1)
                if len(payload) > DEFAULT_MAX_MEMBER_BYTES:
                    raise WorkspaceViolationError(f"Snapshot file exceeds size cap: {norm}")
                return _decode_file_preview(payload)
    except tarfile.TarError as exc:
        raise WorkspaceViolationError(f"Corrupt workspace snapshot archive: {exc}") from exc

    raise FileNotFoundError(f"File not found in snapshot: {norm}")


def collect_files_from_dir(root: Path) -> dict[str, bytes]:
    """Collect validated `{normalized_rel_path: bytes}` from a host directory (no `.git`)."""
    if not root.exists():
        return {}
    has_git = (root / ".git").exists()
    validate_workspace_tree(root, ignore_git_dir=has_git)
    files: dict[str, bytes] = {}
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in REMOTE_IGNORED_DIRS and not (current == root and d == ".git")
        )
        for fname in sorted(filenames):
            if current == root and fname == ".git":
                continue
            fpath = current / fname
            rel = normalize_repo_path(fpath.relative_to(root).as_posix())
            if is_forbidden_git_meta(rel, allow_infra=True):
                continue
            files[rel] = fpath.read_bytes()
    return dict(sorted(files.items()))


def collect_files_from_snapshot(snapshot: RunWorkspaceSnapshotRecord) -> dict[str, bytes]:
    """Safely validate and unpack a persisted tar.gz snapshot into `{path: bytes}` in memory."""
    archive_bytes = base64.b64decode(snapshot.archive_gzip_b64.encode("ascii"))
    if len(archive_bytes) > MAX_SNAPSHOT_ARCHIVE_BYTES:
        raise WorkspaceViolationError("Snapshot archive exceeds maximum byte limit")

    files: dict[str, bytes] = {}
    total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:*") as tf:
            for member in tf.getmembers():
                raw_name = member.name.strip()
                if member.isdir():
                    continue
                if member.issym() or member.islnk():
                    raise SymlinkViolationError(f"Symlink rejected in snapshot: {raw_name}")
                if member.isfifo() or member.ischr() or member.isblk() or member.isdev():
                    raise SpecialFileViolationError(f"Special file rejected: {raw_name}")
                norm = normalize_repo_path(raw_name)
                if is_forbidden_git_meta(norm, allow_infra=True):
                    raise ForbiddenGitMetaError(f"Forbidden git file in snapshot: {norm}")
                if not member.isreg():
                    continue
                if member.size < 0 or member.size > DEFAULT_MAX_MEMBER_BYTES:
                    raise WorkspaceViolationError(f"Oversized snapshot member: {norm}")
                total += member.size
                if total > MAX_SNAPSHOT_ARCHIVE_BYTES:
                    raise WorkspaceViolationError("Uncompressed snapshot exceeds limit")
                fh = tf.extractfile(member)
                if fh is None:
                    continue
                payload = fh.read(DEFAULT_MAX_MEMBER_BYTES + 1)
                if len(payload) > DEFAULT_MAX_MEMBER_BYTES:
                    raise WorkspaceViolationError(f"Snapshot member '{norm}' exceeded limit")
                files[norm] = payload
    except tarfile.TarError as exc:
        raise WorkspaceViolationError(f"Corrupt snapshot archive: {exc}") from exc
    return dict(sorted(files.items()))


def hydrate_snapshot_to_dir(snapshot: RunWorkspaceSnapshotRecord, target_dir: Path) -> Path:
    """Materialize a persisted DB snapshot safely into a `.git`-free directory."""
    raw = base64.b64decode(snapshot.archive_gzip_b64.encode("ascii"))
    unpack_workspace_tar(raw, target_dir, max_total_bytes=MAX_SNAPSHOT_ARCHIVE_BYTES)
    return target_dir


def build_zip_from_files(files: Mapping[str, bytes]) -> bytes:
    """Create a deterministic `.git`-free ZIP bundle in memory."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel in sorted(files):
            norm = normalize_repo_path(rel)
            if is_forbidden_git_meta(norm, allow_infra=True):
                raise ForbiddenGitMetaError(f"Forbidden git path in ZIP export: {norm}")
            info = zipfile.ZipInfo(filename=norm, date_time=(2026, 1, 1, 0, 0, 0))
            info.external_attr = 0o644 << 16
            zf.writestr(info, files[rel])
    return buf.getvalue()


def build_zip_from_dir(root: Path) -> bytes:
    return build_zip_from_files(collect_files_from_dir(root))


def build_zip_from_snapshot(snapshot: RunWorkspaceSnapshotRecord) -> bytes:
    return build_zip_from_files(collect_files_from_snapshot(snapshot))


async def build_workspace_snapshot_payload(
    repo_dir: Path,
    *,
    base_sha: str | None = None,
    git: HardenedGit | None = None,
) -> tuple[bytes, list[dict[str, Any]], list[dict[str, Any]], str | None]:
    """Build `(archive_gzip, manifest, diff_summary, head_sha)` from a run repo or directory."""
    has_git = (repo_dir / ".git").exists()
    if has_git:
        with tempfile.TemporaryDirectory(prefix="foundry-snap-") as tmp_dir:
            clean_dir = Path(tmp_dir) / "ws"
            sync_worktree_to_workspace(repo_dir, clean_dir)
            archive_gzip = pack_workspace_tar(clean_dir, max_bytes=MAX_SNAPSHOT_ARCHIVE_BYTES)
            manifest = list_workspace_files_from_dir(clean_dir)
    else:
        archive_gzip = pack_workspace_tar(repo_dir, max_bytes=MAX_SNAPSHOT_ARCHIVE_BYTES)
        manifest = list_workspace_files_from_dir(repo_dir)

    head_sha: str | None = None
    diff_summary: list[dict[str, Any]] = []
    if has_git and git is not None:
        try:
            head_sha = await git.head_sha(repo_dir, "HEAD")
            if base_sha and base_sha != head_sha:
                raw_diff = await git.diff(repo_dir, base_sha)
                diff_summary = parse_unified_diff(raw_diff)
        except (GitError, WorkspaceViolationError):
            diff_summary = []

    return archive_gzip, manifest, diff_summary, head_sha
