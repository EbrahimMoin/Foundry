"""Hardened .git-free tar pack/unpack & delta manifest helpers for remote cloud sandboxes."""

from __future__ import annotations

import io
import os
import re
import tarfile
from collections.abc import Sequence
from pathlib import Path

from foundry.security.workspace_guard import (
    ForbiddenGitMetaError,
    PathTraversalError,
    SpecialFileViolationError,
    SymlinkViolationError,
    WorkspaceViolationError,
    YamlBombError,
    is_forbidden_git_meta,
    normalize_repo_path,
    validate_workspace_tree,
)

REMOTE_IGNORED_DIRS = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".hypothesis",
        "node_modules",
        ".venv",
    }
)

DEFAULT_MAX_ARCHIVE_BYTES = 25 * 1024 * 1024  # 25 MiB (Render Free 512 MB RAM safe)
DEFAULT_MAX_MEMBER_BYTES = 10 * 1024 * 1024  # 10 MiB per member
DEFAULT_MAX_YAML_BYTES = 1_048_576
DEFAULT_MAX_YAML_ALIASES = 32

_YAML_ALIAS_RE = re.compile(r"(?:^|[\s,\[\{])\*[A-Za-z0-9_-]+")
_YAML_ANCHOR_RE = re.compile(r"(?:^|[\s,\[\{:])&[A-Za-z0-9_-]+")


def _validate_yaml_bytes(rel_path: str, payload: bytes, max_bytes: int, max_aliases: int) -> None:
    if len(payload) > max_bytes:
        raise YamlBombError(
            f"YAML file '{rel_path}' exceeds size limit ({len(payload)} > {max_bytes} bytes)"
        )
    text = payload.decode("utf-8", errors="replace")
    aliases = _YAML_ALIAS_RE.findall(text)
    if len(aliases) > max_aliases:
        raise YamlBombError(
            f"YAML file '{rel_path}' exceeds alias limit ({len(aliases)} > {max_aliases})"
        )
    anchors = _YAML_ANCHOR_RE.findall(text)
    if len(anchors) > 16 and len(aliases) >= 4 * len(anchors):
        raise YamlBombError(f"Potential YAML anchor/alias expansion bomb in '{rel_path}'")


def _assert_no_git_dir(root: Path) -> None:
    git_entry = root / ".git"
    if git_entry.exists() or git_entry.is_symlink():
        raise ForbiddenGitMetaError(
            f"Remote sandbox workspace must be .git-free (found {git_entry})"
        )


def snapshot_workspace_manifest(root: Path) -> dict[str, tuple[int, int]]:
    """Return `{normalized_rel_path: (mtime_ns, size)}` skipping heavy caches and `.git`."""
    _assert_no_git_dir(root)
    validate_workspace_tree(root, ignore_git_dir=False)

    manifest: dict[str, tuple[int, int]] = {}
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in REMOTE_IGNORED_DIRS and not (current == root and d == ".git")
        )
        for fname in sorted(filenames):
            fpath = current / fname
            rel = normalize_repo_path(fpath.relative_to(root).as_posix())
            st = os.lstat(fpath)
            manifest[rel] = (int(st.st_mtime_ns), int(st.st_size))
    return manifest


def diff_workspace_manifests(
    prev: dict[str, tuple[int, int]],
    curr: dict[str, tuple[int, int]],
) -> tuple[list[str], list[str]]:
    """Return `(sorted_changed_or_added, sorted_deleted)` relative paths."""
    changed = sorted(rel for rel, meta in curr.items() if prev.get(rel) != meta)
    deleted = sorted(rel for rel in prev if rel not in curr)
    return changed, deleted


def pack_workspace_tar(
    root: Path,
    *,
    paths: Sequence[str] | None = None,
    max_bytes: int = DEFAULT_MAX_ARCHIVE_BYTES,
) -> bytes:
    """Pack regular `.git`-free workspace files into deterministic gzipped tar bytes."""
    _assert_no_git_dir(root)
    validate_workspace_tree(root, ignore_git_dir=False)

    if paths is None:
        manifest = snapshot_workspace_manifest(root)
        target_paths = sorted(manifest)
    else:
        target_paths = sorted({normalize_repo_path(p) for p in paths})

    buf = io.BytesIO()
    total_raw_bytes = 0
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel in target_paths:
            if is_forbidden_git_meta(rel, allow_infra=True):
                raise ForbiddenGitMetaError(f"Cannot pack git internals: {rel}")
            fpath = root / rel
            if not fpath.is_file() or fpath.is_symlink():
                continue
            payload = fpath.read_bytes()
            total_raw_bytes += len(payload)
            if total_raw_bytes > max_bytes:
                raise WorkspaceViolationError(
                    f"Workspace payload exceeds archive limit "
                    f"({total_raw_bytes} > {max_bytes} bytes)"
                )
            info = tarfile.TarInfo(name=rel)
            info.size = len(payload)
            info.mode = 0o644
            info.mtime = 0
            tf.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


def _safe_extract_path(dest_root: Path, rel_path: str) -> Path:
    resolved_root = dest_root.resolve()
    cur = resolved_root
    for part in Path(rel_path).parts:
        cur = cur / part
        if cur.is_symlink():
            raise SymlinkViolationError(f"Symlink ancestor prohibited in workspace: {cur}")
    candidate = cur.resolve(strict=False)
    if resolved_root not in candidate.parents and candidate != resolved_root:
        raise PathTraversalError(f"Resolved path escapes workspace root: {rel_path}")
    return cur


def unpack_workspace_tar(
    archive_bytes: bytes,
    dest_root: Path,
    *,
    deleted_paths: Sequence[str] = (),
    max_total_bytes: int = DEFAULT_MAX_ARCHIVE_BYTES,
    max_member_bytes: int = DEFAULT_MAX_MEMBER_BYTES,
    max_yaml_bytes: int = DEFAULT_MAX_YAML_BYTES,
    max_yaml_aliases: int = DEFAULT_MAX_YAML_ALIASES,
    allow_infra: bool = True,
) -> list[str]:
    """Strictly validate every tar member in memory BEFORE touching `dest_root`, then extract."""
    _assert_no_git_dir(dest_root)
    dest_root.mkdir(parents=True, exist_ok=True)
    validate_workspace_tree(dest_root, ignore_git_dir=False)

    if len(archive_bytes) > max_total_bytes:
        raise WorkspaceViolationError(
            f"Compressed archive exceeds byte limit ({len(archive_bytes)} > {max_total_bytes})"
        )

    staged_files: list[tuple[str, bytes]] = []
    staged_dirs: list[str] = []
    total_uncompressed = 0

    try:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:*") as tf:
            for member in tf.getmembers():
                raw_name = member.name.strip()
                if raw_name in {"", ".", "./"} and member.isdir():
                    continue
                if member.issym() or member.islnk():
                    raise SymlinkViolationError(
                        f"Symlink/hardlink rejected in remote tar: {raw_name}"
                    )
                if member.isfifo() or member.ischr() or member.isblk() or member.isdev():
                    raise SpecialFileViolationError(
                        f"Special FIFO/device rejected in remote tar: {raw_name}"
                    )

                norm = normalize_repo_path(raw_name, allow_directory_slash=member.isdir())
                if is_forbidden_git_meta(norm, allow_infra=allow_infra):
                    raise ForbiddenGitMetaError(f"Forbidden git metadata in remote tar: {norm}")

                if member.isdir():
                    staged_dirs.append(norm.rstrip("/"))
                    continue
                if not member.isreg():
                    raise SpecialFileViolationError(
                        f"Unsupported non-regular tar entry rejected: {raw_name}"
                    )

                if member.size < 0 or member.size > max_member_bytes:
                    raise WorkspaceViolationError(
                        f"Remote tar member '{norm}' exceeds size limit "
                        f"({member.size} > {max_member_bytes})"
                    )
                total_uncompressed += member.size
                if total_uncompressed > max_total_bytes:
                    raise WorkspaceViolationError(
                        f"Remote tar payload exceeds total uncompressed limit "
                        f"({total_uncompressed} > {max_total_bytes})"
                    )

                extracted = tf.extractfile(member)
                if extracted is None:
                    raise WorkspaceViolationError(f"Unreadable tar member '{norm}'")
                payload = extracted.read(max_member_bytes + 1)
                if len(payload) > max_member_bytes:
                    raise WorkspaceViolationError(
                        f"Remote tar member '{norm}' exceeded declared size limit"
                    )
                if Path(norm).suffix.lower() in {".yaml", ".yml"}:
                    _validate_yaml_bytes(norm, payload, max_yaml_bytes, max_yaml_aliases)
                staged_files.append((norm, payload))
    except tarfile.TarError as exc:
        raise WorkspaceViolationError(f"Corrupt or unsupported sandbox archive: {exc}") from exc

    normalized_deletes: list[str] = []
    for raw_del in deleted_paths:
        norm_del = normalize_repo_path(raw_del)
        if is_forbidden_git_meta(norm_del, allow_infra=allow_infra):
            raise ForbiddenGitMetaError(f"Forbidden git metadata deletion: {norm_del}")
        normalized_deletes.append(norm_del)

    # All members validated cleanly in memory — apply directories, files, and deletions
    for drel in staged_dirs:
        if drel:
            target_dir = _safe_extract_path(dest_root, drel)
            target_dir.mkdir(parents=True, exist_ok=True)

    written: list[str] = []
    for rel, payload in staged_files:
        target = _safe_extract_path(dest_root, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        written.append(rel)

    for rel_del in normalized_deletes:
        target = _safe_extract_path(dest_root, rel_del)
        if target.is_file():
            target.unlink()

    validate_workspace_tree(dest_root, ignore_git_dir=False)
    return sorted(written)
