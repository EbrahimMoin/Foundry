"""Offline $0 unit tests for SQLiteBlackboardRepository (L1 zero-Docker Blackboard)."""

from __future__ import annotations

import base64
from pathlib import Path

import pytest

from foundry.blackboard import (
    BlackboardRepository,
    NotFoundError,
    SQLiteBlackboardRepository,
    StaleWriteError,
    TaskStatus,
)


async def test_sqlite_blackboard_full_lifecycle_and_restart_persistence(tmp_path: Path) -> None:
    db_file = tmp_path / "local" / "foundry.db"
    repo = SQLiteBlackboardRepository(db_file)
    assert isinstance(repo, BlackboardRepository)
    await repo.initialize()

    try:
        run = await repo.create_run(
            project_id="demo-app",
            budget_usd=10.0,
            owner_user_id="local",
        )
        assert (await repo.get_run(run.id)).project_id == "demo-app"
        assert [r.id for r in await repo.list_runs(owner_user_id="local")] == [run.id]

        run = await repo.update_run_phase(run.id, "building", spent_usd=0.25)
        assert run.phase == "building"
        assert run.spent_usd == pytest.approx(0.25)

        agent = await repo.register_agent(
            run_id=run.id,
            role="implementer",
            domain="backend",
            model_profile="@coder",
        )
        assert (await repo.update_agent_status(agent.id, "running")).status == "running"
        assert len(await repo.list_agents(run.id)) == 1

        t1 = await repo.create_task(
            run_id=run.id,
            wave=1,
            domain="backend",
            feature="auth",
            title="Scaffold auth",
            description="Add auth routes",
            budget_implement_usd=0.6,
            budget_review_usd=0.15,
            write_set=["backend/app/auth/"],
            status=TaskStatus.READY,
        )
        t2 = await repo.create_task(
            run_id=run.id,
            wave=1,
            domain="backend",
            feature="auth",
            title="Dependent task",
            description="Depends on t1",
            budget_implement_usd=0.6,
            budget_review_usd=0.15,
            depends_on_task_ids=[t1.id],
            write_set=["backend/app/auth/router.py"],
        )
        assert await repo.get_task_dependencies(t2.id) == [t1.id]
        assert await repo.get_task_write_sets(t1.id) == ["backend/app/auth/"]

        # Optimistic locking on tasks
        t1_prog = await repo.set_task_status(t1.id, TaskStatus.IN_PROGRESS, t1.version)
        assert t1_prog.version == t1.version + 1
        with pytest.raises(StaleWriteError):
            await repo.set_task_status(t1.id, TaskStatus.VERIFIED, t1.version)

        t1_meta = await repo.update_task_metadata(
            t1.id,
            t1_prog.version,
            branch="task/t1",
            worktree_path=str(tmp_path / "wt1"),
        )
        assert t1_meta.branch == "task/t1"
        t1_reopen = await repo.increment_task_contract_reopens(t1.id, t1_meta.version)
        assert t1_reopen.contract_reopens == 1
        t1_deps = await repo.update_task_pending_deps(
            t1.id,
            [{"ecosystem": "python", "package": "httpx"}],
            t1_reopen.version,
        )
        assert len(t1_deps.pending_deps) == 1
        t1_spent = await repo.increment_task_review_spend(t1.id, 0.05)
        assert t1_spent.spent_review_usd == pytest.approx(0.05)
        assert (await repo.get_run(run.id)).spent_usd == pytest.approx(0.30)

        # Prefix-aware write reservations
        granted, conflicts = await repo.acquire_write_reservations(
            run.id,
            t1.id,
            ["backend/app/auth/"],
        )
        assert len(granted) == 1 and conflicts == []

        denied, conflicts2 = await repo.acquire_write_reservations(
            run.id,
            t2.id,
            ["backend/app/auth/router.py"],
        )
        assert denied == [] and len(conflicts2) == 1
        assert conflicts2[0].holder_task_id == t1.id

        assert await repo.renew_write_reservations(run.id, task_ids=[t1.id]) == 1
        assert await repo.release_write_reservations(run.id, t1.id) == 1
        granted2, conflicts3 = await repo.acquire_write_reservations(
            run.id,
            t2.id,
            ["backend/app/auth/router.py"],
        )
        assert len(granted2) == 1 and conflicts3 == []

        # Contracts & optimistic locking
        ctr, cv1 = await repo.save_contract_version(
            run_id=run.id,
            name="auth_api",
            domain="backend",
            kind="openapi",
            body={"openapi": "3.1.0"},
            pinned_pointers=["/paths/~1auth"],
        )
        assert cv1.version == 1
        locked = await repo.lock_contract(ctr.id, ctr.version)
        assert locked.status == "locked"
        with pytest.raises(StaleWriteError):
            await repo.lock_contract(ctr.id, ctr.version)
        await repo.subscribe_task_to_contract(ctr.id, t1.id, ["/paths/~1auth"])
        assert len(await repo.list_contract_subscriptions(ctr.id)) == 1
        ccr = await repo.create_contract_change_request(
            contract_id=ctr.id,
            requested_by=t1.id,
            proposed_body={"openapi": "3.1.0", "info": {"title": "v2"}},
            reason="Add field",
            classified_as="additive",
        )
        upd_ccr = await repo.update_contract_change_request(ccr.id, status="approved")
        assert upd_ccr.status == "approved"
        assert (await repo.increment_contract_breaking_in_wave(ctr.id, locked.version)).version == 3

        # Features
        feat = await repo.upsert_feature(run.id, "auth", status="in_progress", spent_delta_usd=0.1)
        assert feat.spent_blackbox_tests_usd == pytest.approx(0.1)
        assert (await repo.get_feature(run.id, "auth")) is not None

        # Decisions (idempotency + resolve)
        dec1, created1 = await repo.get_or_create_decision(
            run_id=run.id,
            idempotency_key="dec:auth:1",
            category="tactical",
            title="Approve auth contract",
            context="Check JWT TTL",
            options=["approve", "reject"],
            mode="approve",
        )
        dec2, created2 = await repo.get_or_create_decision(
            run_id=run.id,
            idempotency_key="dec:auth:1",
            category="tactical",
            title="Approve auth contract",
            context="Check JWT TTL",
            options=["approve", "reject"],
            mode="approve",
        )
        assert created1 is True and created2 is False and dec1.id == dec2.id
        resolved = await repo.resolve_decision(
            dec1.id,
            dec1.version,
            status="resolved",
            answer={"action": "approve"},
            decided_by="human",
        )
        assert resolved.status == "resolved"
        with pytest.raises(StaleWriteError):
            await repo.resolve_decision(
                dec1.id,
                dec1.version,
                status="resolved",
                answer={},
                decided_by="human",
            )

        # Threads, messages, notes, LLM calls
        tid = await repo.ensure_thread(run_id=run.id, kind="human_chat", subject_id="Auth chat")
        assert (await repo.get_thread(tid)) is not None
        await repo.post_message(thread_id=tid, from_id="human", body="Build auth")
        assert len(await repo.list_messages(tid)) == 1
        await repo.post_note(run_id=run.id, kind="gotcha", body="Use UTC timestamps")
        assert len(await repo.list_notes(run.id)) == 1
        await repo.record_llm_call(
            run_id=run.id,
            provider="gemini",
            model="gemini-2.5-flash",
            profile="@coder",
            transport="google_genai",
            billing_mode="paid_api",
            input_tokens=100,
            cached_tokens=20,
            output_tokens=50,
            cost_usd=0.001,
            est_value_usd=0.001,
        )
        assert len(await repo.list_llm_calls(run.id)) == 1

        # User settings, encrypted API keys, and workspace snapshot blob
        settings = await repo.upsert_user_settings("local", project_json={"name": "demo-app"})
        assert settings.project_json["name"] == "demo-app"
        await repo.upsert_user_api_key(
            user_id="local",
            key_name="API_KEY_1",
            provider="gemini",
            key_ref="vault:var_api_key_1",
            masked_preview="AIz••••1234",
            ciphertext="enc-blob",
        )
        assert (await repo.get_user_api_key("local", "API_KEY_1")) is not None
        assert len(await repo.list_user_api_keys("local")) == 1
        assert await repo.delete_user_api_key("local", "API_KEY_1") is True

        raw_archive = b"\x1f\x8b\x08\x00foundry-snapshot-bytes"
        await repo.save_workspace_snapshot(
            run_id=run.id,
            archive_gzip=raw_archive,
            manifest=[{"path": "README.md", "size": 12}],
            diff_summary=[{"path": "README.md", "status": "added"}],
            base_sha="aaa",
            head_sha="bbb",
        )
        snap = await repo.get_workspace_snapshot(run.id)
        assert snap is not None
        assert base64.b64decode(snap.archive_gzip_b64) == raw_archive

        # First batch of outbox events
        batch1 = await repo.publish_pending_events()
        assert batch1
        seqs1 = [e.publish_seq for e in batch1 if e.publish_seq is not None]
        assert seqs1 == sorted(seqs1)
        last_seq1 = max(seqs1)
        assert await repo.mark_event_processed("cg_test", last_seq1) is True
        assert await repo.mark_event_processed("cg_test", last_seq1) is False
        assert await repo.last_processed_seq("cg_test") == last_seq1
    finally:
        await repo.aclose()

    # Re-open same SQLite file and confirm monotonic publish_seq continues without reset
    reopened = SQLiteBlackboardRepository(db_file)
    await reopened.initialize()
    try:
        ev = await reopened.emit_event(run_id=run.id, event_type="acp.update", payload={"ok": True})
        assert ev.publish_seq is None
        batch2 = await reopened.publish_pending_events()
        assert len(batch2) == 1
        assert batch2[0].publish_seq == last_seq1 + 1
        after = await reopened.list_events_after(last_seq1, run_id=run.id)
        assert [e.type for e in after] == ["acp.update"]

        # Full cascade delete
        await reopened.delete_run(run.id)
        with pytest.raises(NotFoundError):
            await reopened.get_run(run.id)
        assert await reopened.list_tasks(run.id) == []
        assert await reopened.list_contracts(run.id) == []
        assert await reopened.list_decisions(run_id=run.id) == []
        assert await reopened.list_notes(run.id) == []
        assert await reopened.list_llm_calls(run.id) == []
        assert await reopened.get_workspace_snapshot(run.id) is None
    finally:
        await reopened.aclose()
