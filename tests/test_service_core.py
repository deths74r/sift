"""Core SiftService tests: idempotency, read vs ack, atomic task race, leases, blind reviews, knowledge."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from sift.errors import ErrorCode, SiftError


def test_idempotent_message_and_read_does_not_ack(sift_env):
    svc = sift_env["service"]
    ws = sift_env["ws"]

    r1 = svc.send_message(
        ws=ws,
        sender="antigravity",
        recipients=["claude"],
        subject="Sync check",
        body="Please review cache.py",
        idempotency_key="msg-key-001",
    )
    r2 = svc.send_message(
        ws=ws,
        sender="antigravity",
        recipients=["claude"],
        subject="Sync check",
        body="Please review cache.py",
        idempotency_key="msg-key-001",
    )
    assert r1["deduplicated"] is False
    assert r2["deduplicated"] is True
    assert r1["message"].id == r2["message"].id

    # Reading sets read_at but NEVER sets acknowledged_at or deletes the message
    inbox1 = svc.read_inbox(ws=ws, recipient="claude", mark_read=True)
    assert inbox1["total"] == 1
    msg = inbox1["messages"][0]
    assert msg.read_at is not None
    assert msg.acknowledged_at is None

    # Message still appears in unacknowledged_only inbox
    unacked = svc.read_inbox(ws=ws, recipient="claude", unacknowledged_only=True)
    assert len(unacked["messages"]) == 1

    # Explicit acknowledge sets acknowledged_at
    ack = svc.acknowledge_message(ws=ws, actor="claude", message_id=msg.id)
    assert ack["acknowledged"] is True
    assert ack["message"].acknowledged_at is not None

    unacked_after = svc.read_inbox(ws=ws, recipient="claude", unacknowledged_only=True)
    assert len(unacked_after["messages"]) == 0


def test_atomic_task_claim_race(sift_env):
    svc = sift_env["service"]
    ws = sift_env["ws"]
    task = svc.create_task(ws=ws, actor="antigravity", title="Concurrent claim target")

    barrier = threading.Barrier(2)
    winners: list[str] = []
    conflicts: list[str] = []
    lock = threading.Lock()

    def _attempt(agent: str) -> None:
        barrier.wait()
        try:
            claimed = svc.claim_task(ws=ws, actor=agent, task_id=task.id)
            with lock:
                winners.append(claimed.owner or "")
        except SiftError as exc:
            assert exc.code == ErrorCode.TASK_CLAIM_CONFLICT
            with lock:
                conflicts.append(agent)

    t1 = threading.Thread(target=_attempt, args=("claude",))
    t2 = threading.Thread(target=_attempt, args=("codex",))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert len(winners) == 1
    assert len(conflicts) == 1
    assert winners[0] in ("claude", "codex")
    history = svc.get_task_history(ws=ws, task_id=task.id)
    assert [e.event_type for e in history["events"]] == ["created", "claimed"]


def test_file_lease_conflict_traversal_and_ttl_recovery(sift_env):
    svc = sift_env["service"]
    ws = sift_env["ws"]

    # Reject path traversal and absolute paths
    for bad in ("../secret.txt", "/etc/passwd", "a/../../b.py", "C:\\Windows\\win.ini"):
        with pytest.raises(SiftError) as exc_info:
            svc.acquire_file_lease(ws=ws, owner="claude", file_path=bad)
        assert exc_info.value.code == ErrorCode.VALIDATION_ERROR

    lease = svc.acquire_file_lease(ws=ws, owner="claude", file_path="src/app.py", ttl_seconds=1)
    assert lease.file_path == "src/app.py"

    # Competing agent gets LEASE_CONFLICT
    with pytest.raises(SiftError) as conflict_exc:
        svc.acquire_file_lease(ws=ws, owner="codex", file_path="src/app.py", ttl_seconds=60)
    assert conflict_exc.value.code == ErrorCode.LEASE_CONFLICT

    # Wait for TTL expiration -> stale lease automatically expires and codex can acquire
    time.sleep(1.15)
    lease2 = svc.acquire_file_lease(ws=ws, owner="codex", file_path="src/app.py", ttl_seconds=60)
    assert lease2.owner == "codex"
    assert lease2.id != lease.id

    # Release and verify
    rel = svc.release_file_lease(ws=ws, owner="codex", file_path="src/app.py")
    assert rel["released"] is True
    assert svc.list_file_leases(ws=ws, active_only=True)["leases"] == []


def test_file_leases_enforce_session_ownership_and_per_worktree_isolation(sift_env, tmp_path):
    svc = sift_env["service"]
    ws = sift_env["ws"]
    wt_a = str(tmp_path / "wt-alpha")
    wt_b = str(tmp_path / "wt-beta")

    # Same agent, two different sessions in the SAME worktree must conflict on acquire, renew, release!
    l_a = svc.acquire_file_lease(
        ws=ws, owner="opencode", file_path="src/shared.py", session_id="ses_a", worktree_path=wt_a
    )
    assert l_a.session_id == "ses_a"

    with pytest.raises(SiftError) as exc_acq:
        svc.acquire_file_lease(
            ws=ws, owner="opencode", file_path="src/shared.py", session_id="ses_b", worktree_path=wt_a
        )
    assert exc_acq.value.code == ErrorCode.LEASE_CONFLICT

    with pytest.raises(SiftError) as exc_ren:
        svc.renew_file_lease(
            ws=ws, owner="opencode", file_path="src/shared.py", session_id="ses_b", worktree_path=wt_a
        )
    assert exc_ren.value.code == ErrorCode.AUTHORIZATION_ERROR

    with pytest.raises(SiftError) as exc_rel:
        svc.release_file_lease(
            ws=ws, owner="opencode", file_path="src/shared.py", session_id="ses_b", worktree_path=wt_a
        )
    assert exc_rel.value.code == ErrorCode.AUTHORIZATION_ERROR

    # Same agent in a DIFFERENT Git worktree can lease the same relative path concurrently!
    l_b = svc.acquire_file_lease(
        ws=ws, owner="opencode", file_path="src/shared.py", session_id="ses_b", worktree_path=wt_b
    )
    assert l_b.id != l_a.id
    assert l_b.worktree_key != l_a.worktree_key

    # Each session can renew and release only its own worktree lease
    renewed_a = svc.renew_file_lease(
        ws=ws, owner="opencode", file_path="src/shared.py", ttl_seconds=600, session_id="ses_a", worktree_path=wt_a
    )
    assert renewed_a.id == l_a.id
    assert svc.release_file_lease(
        ws=ws, owner="opencode", file_path="src/shared.py", session_id="ses_a", worktree_path=wt_a
    )["released"] is True
    assert svc.release_file_lease(
        ws=ws, owner="opencode", file_path="src/shared.py", session_id="ses_b", worktree_path=wt_b
    )["released"] is True
    assert svc.list_file_leases(ws=ws, active_only=True)["leases"] == []


def test_blind_independent_review_sealing_across_all_retrieval_tools(sift_env):
    svc = sift_env["service"]
    ws = sift_env["ws"]

    req = svc.request_review(
        ws=ws,
        actor="antigravity",
        title="Blind security review",
        problem_statement="Audit token parser for buffer edge cases.",
        reviewers=["claude", "codex"],
        independent=True,
    )["review"]
    assert req.visibility_state == "sealed"

    secret_phrase = "UNIQUE_SEALED_CLAUDE_FINDING_XYZ987"
    sub1 = svc.submit_review(
        ws=ws,
        reviewer="claude",
        review_request_id=req.id,
        verdict="request_changes",
        severity="critical",
        summary=f"Found flaw: {secret_phrase}",
        evidence=["parser.py:88"],
    )
    assert sub1["revealed_now"] is False

    # Codex (who hasn't submitted yet) and Antigravity MUST NOT see Claude's submission anywhere
    for observer in ("codex", "antigravity"):
        rev_view = svc.get_review(ws=ws, actor=observer, review_request_id=req.id)
        assert rev_view.visibility_state == "sealed"
        assert rev_view.submissions == []

        thread_view = svc.read_thread(ws=ws, actor=observer, thread_id=req.thread_id)
        assert thread_view["sealed_hidden_count"] >= 1
        assert all(secret_phrase not in m.body for m in thread_view["messages"])

        search_view = svc.search_messages(ws=ws, actor=observer, query=secret_phrase)
        assert search_view["messages"] == []

        inbox_view = svc.read_inbox(ws=ws, recipient=observer, mark_read=False)
        assert all(secret_phrase not in m.body for m in inbox_view["messages"])

    # Once Codex submits, both assessments reveal automatically!
    sub2 = svc.submit_review(
        ws=ws,
        reviewer="codex",
        review_request_id=req.id,
        verdict="approve_with_comments",
        severity="minor",
        summary="Minor cleanup needed on parser.py:102",
    )
    assert sub2["revealed_now"] is True

    rev_after = svc.get_review(ws=ws, actor="codex", review_request_id=req.id)
    assert rev_after.visibility_state == "visible"
    assert len(rev_after.submissions) == 2
    assert any(secret_phrase in s.summary for s in rev_after.submissions)

    search_after = svc.search_messages(ws=ws, actor="codex", query=secret_phrase)
    assert len(search_after["messages"]) == 1


def test_blind_review_deadline_and_human_early_reveal(sift_env):
    svc = sift_env["service"]
    ws = sift_env["ws"]
    past_deadline = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat().replace("+00:00", "Z")

    req_dl = svc.request_review(
        ws=ws,
        actor="antigravity",
        title="Deadline review",
        problem_statement="Check migration",
        reviewers=["claude", "codex"],
        independent=True,
        reveal_deadline=past_deadline,
    )["review"]
    svc.submit_review(
        ws=ws,
        reviewer="claude",
        review_request_id=req_dl.id,
        verdict="approve",
        summary="Looks good",
    )
    # Expired deadline reveals automatically on retrieval
    fetched = svc.get_review(ws=ws, actor="codex", review_request_id=req_dl.id)
    assert fetched.visibility_state == "visible"
    assert len(fetched.submissions) == 1

    # Human early reveal
    req_early = svc.request_review(
        ws=ws,
        actor="antigravity",
        title="Early reveal test",
        problem_statement="Check API",
        reviewers=["claude", "codex"],
        independent=True,
    )["review"]
    svc.submit_review(ws=ws, reviewer="claude", review_request_id=req_early.id, verdict="reject", summary="Needs redesign")

    # Non-admin cannot reveal early
    with pytest.raises(SiftError) as err:
        svc.reveal_review(ws=ws, actor="antigravity", review_request_id=req_early.id)
    assert err.value.code == ErrorCode.AUTHORIZATION_ERROR

    revealed = svc.reveal_review(ws=ws, actor=svc.config.human_admin_id, review_request_id=req_early.id)
    assert revealed.visibility_state == "visible"


def test_decisions_append_only_supersession_and_epistemic_findings(sift_env):
    svc = sift_env["service"]
    ws = sift_env["ws"]

    # Non-admin cannot approve immediately
    with pytest.raises(SiftError) as exc_info:
        svc.record_decision(
            ws=ws,
            actor="claude",
            title="Unauthorized binding",
            summary="Attempt",
            rationale="Attempt",
            approve_immediately=True,
        )
    assert exc_info.value.code == ErrorCode.AUTHORIZATION_ERROR

    d1 = svc.record_decision(
        ws=ws,
        actor="claude",
        title="Use SQLite WAL",
        summary="Local SQLite WAL",
        rationale="Zero external infrastructure",
        dissenting_opinions=[{"agent": "codex", "note": "Watch multi-host scaling limits"}],
    )
    assert d1.status == "proposed"
    assert d1.decision_type == "proposal"

    approved = svc.approve_decision(ws=ws, actor=svc.config.human_admin_id, decision_id=d1.id)
    assert approved.decision_type == "human_approved_decision"
    assert approved.status == "approved"

    sup = svc.supersede_decision(
        ws=ws,
        actor=svc.config.human_admin_id,
        old_decision_id=d1.id,
        title="Use SQLite WAL with busy_timeout=5000",
        summary="Add explicit busy_timeout and retry",
        rationale="Eliminates transient lock contention",
        approve_immediately=True,
    )
    assert sup["superseded_decision"].status == "superseded"
    assert sup["superseded_decision"].superseded_by_decision_id == sup["new_decision"].id
    assert sup["superseded_decision"].dissenting_opinions == d1.dissenting_opinions
    assert sup["new_decision"].supersedes_decision_id == d1.id

    # Epistemic findings validation
    with pytest.raises(SiftError):
        svc.record_finding(ws=ws, actor="codex", epistemic_type="guess", title="Bad", content="No")
    f = svc.record_finding(
        ws=ws,
        actor="codex",
        epistemic_type="verified_fact",
        title="WAL allows concurrent readers",
        content="Verified under 3 parallel sift-mcp processes",
        tags=["sqlite", "concurrency"],
    )
    found = svc.search_knowledge(ws=ws, query="WAL", epistemic_type="verified_fact")
    assert len(found["decisions"]) >= 1
    assert any(x.id == f.id for x in found["findings"])
