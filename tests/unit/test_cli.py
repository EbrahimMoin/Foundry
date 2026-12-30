"""CLI smoke tests running offline at $0 API cost."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from foundry.blackboard.repository import InMemoryBlackboardRepository
from foundry.cli.main import app

runner = CliRunner()


def test_cli_help() -> None:
    res = runner.invoke(app, ["--help"])
    assert res.exit_code == 0
    assert "Foundry" in res.stdout


def test_cli_init_list_assign_and_replay_test(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "config"
    proj_dir = tmp_path / "project"

    init_res = runner.invoke(
        app,
        [
            "init",
            "--config-dir",
            str(cfg_dir),
            "--project-dir",
            str(proj_dir),
            "--name",
            "bookmarks",
        ],
    )
    assert init_res.exit_code == 0
    assert (cfg_dir / "foundry.yaml").exists()
    assert (cfg_dir / "models.yaml").exists()
    assert (proj_dir / ".foundry" / "project.yaml").exists()

    list_res = runner.invoke(app, ["models", "list", "--config-dir", str(cfg_dir)])
    assert list_res.exit_code == 0
    assert "openai_compat" in list_res.stdout
    assert "google_genai" in list_res.stdout
    assert "anthropic" in list_res.stdout
    assert "litellm" not in list_res.stdout.lower()

    assign_res = runner.invoke(
        app,
        ["models", "assign", "implementer", "@coder_deepseek", "--config-dir", str(cfg_dir)],
    )
    assert assign_res.exit_code == 0
    assert "@coder_deepseek" in (cfg_dir / "models.yaml").read_text(encoding="utf-8")

    test_res = runner.invoke(
        app,
        [
            "models",
            "test",
            "--replay",
            "--cassette-dir",
            "tests/cassettes",
            "--config-dir",
            str(cfg_dir),
        ],
    )
    assert test_res.exit_code == 0
    assert "replayed=True" in test_res.stdout
    assert "cost_usd=$0.000000" in test_res.stdout


def test_cli_stack_scaffold_and_sandbox_check(tmp_path: Path) -> None:
    app_dir = tmp_path / "scaffolded"
    res = runner.invoke(app, ["stack", "scaffold", str(app_dir), "--name", "demo-app"])
    assert res.exit_code == 0
    assert (app_dir / "backend" / "app" / "main.py").exists()
    assert (app_dir / "frontend" / "src" / "app" / "AppLayout.tsx").exists()

    chk = runner.invoke(app, ["sandbox", "check"])
    # In WSL2 git & infra files exist; docker binary may or may not be present yet
    assert "Daemon git binary:" in chk.stdout
    assert "infra/docker-compose.yml: present" in chk.stdout
    assert "infra/sandbox.Dockerfile: present" in chk.stdout


def test_cli_build_and_bench_b1_replay_offline(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    proj_dir = tmp_path / "proj"
    assert (
        runner.invoke(
            app,
            ["init", "--config-dir", str(cfg_dir), "--project-dir", str(proj_dir), "--name", "s1"],
        ).exit_code
        == 0
    )

    build_dir = tmp_path / "cli_build"
    build_res = runner.invoke(
        app,
        [
            "build",
            "bench/specs/s1_bookmarks/spec.md",
            "--name",
            "s1_bookmarks",
            "--spec-dir",
            "bench/specs/s1_bookmarks",
            "--target-dir",
            str(build_dir),
            "--config-dir",
            str(cfg_dir),
            "--replay",
            "--sandbox",
            "replay-mock",
            "--cassette-dir",
            "tests/cassettes",
        ],
    )
    assert build_res.exit_code == 0, build_res.stdout
    assert "passed" in build_res.stdout

    # replay-mock without --replay must be rejected
    bad_res = runner.invoke(
        app,
        [
            "build",
            "Build something",
            "--sandbox",
            "replay-mock",
            "--config-dir",
            str(cfg_dir),
        ],
    )
    assert bad_res.exit_code != 0

    bench_dir = tmp_path / "cli_bench"
    bench_res = runner.invoke(
        app,
        [
            "bench",
            "run-b1",
            "--spec",
            "bench/specs/s1_bookmarks",
            "--out-dir",
            str(bench_dir),
            "--config-dir",
            str(cfg_dir),
            "--replay",
            "--sandbox",
            "replay-mock",
            "--cassette-dir",
            "tests/cassettes",
        ],
    )
    assert bench_res.exit_code == 0, bench_res.stdout
    assert (bench_dir / "result.json").is_file()


def test_cli_run_start_status_and_resume_offline(tmp_path: Path) -> None:
    import re

    cfg_dir = tmp_path / "cfg_run"
    proj_dir = tmp_path / "proj_run"
    state_file = tmp_path / "bb_state.json"
    assert (
        runner.invoke(
            app,
            ["init", "--config-dir", str(cfg_dir), "--project-dir", str(proj_dir), "--name", "s1"],
        ).exit_code
        == 0
    )

    start_res = runner.invoke(
        app,
        [
            "run",
            "start",
            "bench/specs/s1_bookmarks/spec.md",
            "--name",
            "s1_bookmarks",
            "--spec-dir",
            "bench/specs/s1_bookmarks",
            "--autonomy",
            "autopilot",
            "--config-dir",
            str(cfg_dir),
            "--replay",
            "--cassette-dir",
            "tests/cassettes",
            "--state-file",
            str(state_file),
        ],
    )
    assert start_res.exit_code == 0, start_res.stdout
    assert "completed" in start_res.stdout
    match = re.search(r"(run_[0-9a-z]+)", start_res.stdout)
    assert match is not None
    run_id = match.group(1)

    status_res = runner.invoke(
        app,
        ["run", "status", run_id, "--state-file", str(state_file)],
    )
    assert status_res.exit_code == 0, status_res.stdout
    assert "4/4" in status_res.stdout
    assert "MERGED" in status_res.stdout
    assert "Reopens" in status_res.stdout

    locks_res = runner.invoke(
        app,
        ["run", "locks", run_id, "--state-file", str(state_file)],
    )
    assert locks_res.exit_code == 0, locks_res.stdout
    assert "No active write reservations" in locks_res.stdout


def test_compose_restart_policy_is_no() -> None:
    compose = yaml.safe_load(Path("infra/docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    assert services["postgres"]["restart"] == "no"
    assert services["egress-proxy"]["restart"] == "no"


def test_cli_serve_auto_manages_infra_on_start_and_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import uvicorn

    calls: list[list[str]] = []
    fake_infra = tmp_path / "infra"
    fake_infra.mkdir()
    (fake_infra / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")

    def _fake_compose(args: list[str], compose_path: Path) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(
            args=["docker", "compose", "-f", str(compose_path), *args],
            returncode=0,
            stdout="",
            stderr="",
        )

    monkeypatch.delenv("FOUNDRY_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("POSTGRES_URL", raising=False)

    monkeypatch.setattr("foundry.cli.main._run_compose", _fake_compose)
    monkeypatch.setattr(
        "foundry.cli.main._open_blackboard",
        lambda *_args, **_kwargs: (InMemoryBlackboardRepository(), None),
    )
    monkeypatch.setattr(uvicorn, "run", lambda *_args, **_kwargs: None)

    cfg_dir = tmp_path / "cfg"
    proj_dir = tmp_path / "proj"
    res = runner.invoke(
        app,
        [
            "serve",
            "--docker-postgres",
            "--config-dir",
            str(cfg_dir),
            "--project-dir",
            str(proj_dir),
            "--infra-dir",
            str(fake_infra),
        ],
    )
    assert res.exit_code == 0, res.stdout
    assert calls == [["up", "-d", "--wait"], ["down"]]

    # Verify Ctrl+C / KeyboardInterrupt still stops containers via finally block
    calls.clear()

    def _interrupt(*_args: Any, **_kwargs: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(uvicorn, "run", _interrupt)
    runner.invoke(
        app,
        [
            "serve",
            "--docker-postgres",
            "--config-dir",
            str(cfg_dir),
            "--project-dir",
            str(proj_dir),
            "--infra-dir",
            str(fake_infra),
        ],
    )
    assert calls == [["up", "-d", "--wait"], ["down"]]


def test_cli_serve_defaults_to_zero_docker_sqlite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import uvicorn

    calls: list[list[str]] = []

    def _fake_compose(args: list[str], compose_path: Path) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(
            args=["docker", "compose", "-f", str(compose_path), *args],
            returncode=0,
            stdout="",
            stderr="",
        )

    captured_backend: dict[str, Any] = {}

    def _fake_uvicorn_run(fastapi_app: Any, *_args: Any, **_kwargs: Any) -> None:
        st = fastapi_app.state.daemon
        captured_backend["blackboard_backend"] = st.blackboard_backend
        captured_backend["repo_type"] = type(st.repo).__name__
        captured_backend["db_path"] = getattr(st.repo, "db_path", None)
        captured_backend["default_repo_path"] = st.default_repo_path

    monkeypatch.delenv("FOUNDRY_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("POSTGRES_URL", raising=False)
    monkeypatch.setattr("foundry.cli.main._run_compose", _fake_compose)
    monkeypatch.setattr(uvicorn, "run", _fake_uvicorn_run)

    cfg_dir = tmp_path / "cfg_sqlite"
    proj_dir = tmp_path / "proj_sqlite"
    sqlite_db = tmp_path / "local" / "foundry.db"
    res = runner.invoke(
        app,
        [
            "serve",
            "--config-dir",
            str(cfg_dir),
            "--project-dir",
            str(proj_dir),
            "--db-path",
            str(sqlite_db),
            "--repo",
            str(proj_dir),
        ],
    )
    assert res.exit_code == 0, res.stdout
    assert calls == []
    assert captured_backend["blackboard_backend"] == "sqlite"
    assert captured_backend["repo_type"] == "SQLiteBlackboardRepository"
    assert captured_backend["db_path"] == sqlite_db
    assert captured_backend["default_repo_path"] == proj_dir.resolve()
    assert "blackboard=sqlite" in res.stdout


def test_cli_serve_skips_infra_with_no_manage_infra_or_state_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import uvicorn

    calls: list[list[str]] = []

    def _fake_compose(args: list[str], compose_path: Path) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(
            args=["docker", "compose", "-f", str(compose_path), *args],
            returncode=0,
            stdout="",
            stderr="",
        )

    monkeypatch.delenv("FOUNDRY_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("POSTGRES_URL", raising=False)

    monkeypatch.setattr("foundry.cli.main._run_compose", _fake_compose)
    monkeypatch.setattr(
        "foundry.cli.main._open_blackboard",
        lambda *_args, **_kwargs: (InMemoryBlackboardRepository(), None),
    )
    monkeypatch.setattr(uvicorn, "run", lambda *_args, **_kwargs: None)

    cfg_dir = tmp_path / "cfg2"
    proj_dir = tmp_path / "proj2"
    state_file = tmp_path / "state.json"

    for extra in [
        ["--no-manage-infra"],
        ["--state-file", str(state_file)],
        ["--dsn", "postgresql+asyncpg://foundry:pw@127.0.0.1:5433/db"],
    ]:
        res = runner.invoke(
            app,
            [
                "serve",
                "--config-dir",
                str(cfg_dir),
                "--project-dir",
                str(proj_dir),
                *extra,
            ],
        )
        assert res.exit_code == 0, res.stdout
        assert calls == []


def test_cli_serve_skips_infra_automatically_for_remote_neon_database_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import uvicorn

    calls: list[list[str]] = []

    def _fake_compose(args: list[str], compose_path: Path) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(
            args=["docker", "compose", "-f", str(compose_path), *args],
            returncode=0,
            stdout="",
            stderr="",
        )

    monkeypatch.delenv("FOUNDRY_DATABASE_URL", raising=False)
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://user:pass@ep-test-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require",
    )
    monkeypatch.setenv("FOUNDRY_MASTER_KEY", "test-master-secret-key-w1")
    monkeypatch.setattr("foundry.cli.main._run_compose", _fake_compose)
    monkeypatch.setattr(
        "foundry.cli.main._open_blackboard",
        lambda *_args, **_kwargs: (InMemoryBlackboardRepository(), None),
    )
    monkeypatch.setattr(uvicorn, "run", lambda *_args, **_kwargs: None)

    cfg_dir = tmp_path / "cfg_neon"
    proj_dir = tmp_path / "proj_neon"
    res = runner.invoke(
        app,
        [
            "serve",
            "--config-dir",
            str(cfg_dir),
            "--project-dir",
            str(proj_dir),
        ],
    )
    assert res.exit_code == 0, res.stdout
    assert calls == []
    assert "storage=db" in res.stdout
