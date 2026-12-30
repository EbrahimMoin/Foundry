"""Safe local repository inspector for Existing-Repo (brownfield) Foundry runs."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

from pydantic import BaseModel, Field

from foundry.security.hardened_git import GitError, HardenedGit
from foundry.security.workspace_guard import validate_workspace_tree

BROWNFIELD_IGNORED_DIRS: frozenset[str] = frozenset(
    {
        "node_modules",
        ".venv",
        "venv",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "__pycache__",
        "dist",
        "build",
        ".next",
        "target",
    }
)

_OPENAPI_FILENAMES = frozenset({"openapi.yaml", "openapi.yml", "openapi.json"})
_MAX_SCAN_FILES = 25_000


class RepoInspectionResult(BaseModel):
    """Sanitized metadata returned when inspecting an existing local directory/repository."""

    path: str
    name: str
    is_git_repo: bool = False
    current_branch: str | None = None
    head_sha: str | None = None
    is_dirty: bool = False
    detected_stacks: list[str] = Field(default_factory=list)
    openapi_paths: list[str] = Field(default_factory=list)
    file_count: int = 0
    warnings: list[str] = Field(default_factory=list)


def _detect_stacks_and_openapi(root: Path) -> tuple[list[str], list[str], int]:
    stacks: set[str] = set()
    openapi_paths: list[str] = []
    file_count = 0

    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current = Path(dirpath)
        rel_dir = current.relative_to(root)
        depth = 0 if rel_dir == Path(".") else len(rel_dir.parts)
        dirnames[:] = [d for d in dirnames if d != ".git" and d not in BROWNFIELD_IGNORED_DIRS]
        for fname in filenames:
            file_count += 1
            if file_count > _MAX_SCAN_FILES:
                break
            fpath = current / fname
            rel_posix = (rel_dir / fname).as_posix() if rel_dir != Path(".") else fname

            if depth <= 3 and fname.lower() in _OPENAPI_FILENAMES:
                openapi_paths.append(rel_posix)

            if depth <= 2:
                lower = fname.lower()
                if lower in {"pyproject.toml", "requirements.txt"}:
                    stacks.add("python")
                    if lower == "pyproject.toml":
                        try:
                            text = fpath.read_text(encoding="utf-8", errors="ignore").lower()
                            if "fastapi" in text:
                                stacks.add("fastapi")
                        except OSError:
                            pass
                elif lower == "package.json":
                    stacks.add("node")
                    try:
                        pkg = json.loads(fpath.read_text(encoding="utf-8", errors="ignore"))
                        deps: dict[str, object] = {}
                        for key in ("dependencies", "devDependencies"):
                            sec = pkg.get(key)
                            if isinstance(sec, dict):
                                deps.update(sec)
                        if "react" in deps:
                            stacks.add("react")
                        if "next" in deps:
                            stacks.add("next")
                        if "typescript" in deps:
                            stacks.add("typescript")
                    except (OSError, json.JSONDecodeError):
                        pass
                elif lower == "tsconfig.json":
                    stacks.add("typescript")
                elif lower == "go.mod":
                    stacks.add("go")
                elif lower == "cargo.toml":
                    stacks.add("rust")
                elif lower in {"dockerfile", "docker-compose.yml", "docker-compose.yaml"}:
                    stacks.add("docker")
        if file_count > _MAX_SCAN_FILES:
            break

    openapi_paths.sort()
    return sorted(stacks), openapi_paths, min(file_count, _MAX_SCAN_FILES)


async def inspect_local_repo(
    repo_path: Path,
    *,
    git: HardenedGit | None = None,
) -> RepoInspectionResult:
    """Validate safety and detect git/stack/OpenAPI metadata for a local repository path."""
    exists = await asyncio.to_thread(repo_path.exists)
    is_dir = await asyncio.to_thread(repo_path.is_dir)
    if not exists or not is_dir:
        raise ValueError(f"Repository path does not exist or is not a directory: {repo_path}")

    resolved = await asyncio.to_thread(repo_path.resolve)
    await asyncio.to_thread(
        validate_workspace_tree,
        resolved,
        ignore_git_dir=True,
        ignored_dirs=BROWNFIELD_IGNORED_DIRS,
    )

    warnings: list[str] = []
    git_marker = resolved / ".git"
    is_git = await asyncio.to_thread(git_marker.exists)
    current_branch: str | None = None
    head_sha: str | None = None
    is_dirty = False

    if is_git:
        hardened = git or HardenedGit()
        try:
            current_branch = await hardened.current_branch(resolved)
        except GitError:
            current_branch = None
        try:
            head_sha = await hardened.head_sha(resolved, "HEAD")
        except GitError:
            head_sha = None
            warnings.append(
                "Repository has no commits yet; create an initial commit before starting a run."
            )
        if head_sha is not None:
            try:
                is_dirty = await hardened.is_dirty(resolved)
            except GitError:
                is_dirty = False
            if is_dirty:
                warnings.append(
                    "Uncommitted changes detected; Foundry clones from HEAD onto an isolated "
                    "foundry/<run_id> branch without modifying your working tree."
                )
    else:
        warnings.append("Directory is not a git repository; run `git init` and make a commit.")

    stacks, openapi_paths, file_count = await asyncio.to_thread(
        _detect_stacks_and_openapi,
        resolved,
    )
    return RepoInspectionResult(
        path=str(resolved),
        name=resolved.name or "repo",
        is_git_repo=is_git,
        current_branch=current_branch,
        head_sha=head_sha,
        is_dirty=is_dirty,
        detected_stacks=stacks,
        openapi_paths=openapi_paths,
        file_count=file_count,
        warnings=warnings,
    )
