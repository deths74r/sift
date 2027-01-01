"""Tests for blind-review disagreement digest and reusable evidence snippets."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from sift.cli import app
from sift.errors import ErrorCode, SiftError
from sift.notifications import format_review_reveal_notification
from sift.service import MAX_EVIDENCE_BYTES
from sift.workspace import ResolvedWorkspace, compute_workspace_id
from tests.conftest import init_git_repo

runner = CliRunner()


def test_blind_review_disagreement_digest_and_no_sealed_leak(sift_env):
    svc = sift_env["service"]
    ws_dir = sift_env["ws_dir"]
    paths = sift_env["paths"]
    init_git_repo(ws_dir)
    ws = ResolvedWorkspace(compute_workspace_id(ws_dir), ws_dir, ws_dir.name)

    rev = svc.request_review(
        ws=ws,
        actor="antigravity",
        title="Audio Callback Lock Audit",
        problem_statement="Verify zero heap allocations and lock safety on audio thread.",
        reviewers=["claude", "codex"],
        independent=True,
    )["review"]

    # First reviewer submits -> still sealed, digest MUST remain None (zero leakage!)
    r1 = svc.submit_review(
        ws=ws,
        reviewer="claude",
        review_request_id=rev.id,
        verdict="approve_with_comments",
        severity="minor",
        summary="Looks mostly clean; minor naming nit in audio.rs.",
        file_refs=[
            {"path": "src/audio.rs", "lines": "140-155"},
            {"path": "src/ui.rs", "lines": "22"},
        ],
        confidence=0.85,
        unresolved_concerns=["Verify buffer wrap under 48kHz"],
    )
    assert r1["revealed_now"] is False
    sealed_view = svc.get_review(ws, actor="codex", review_request_id=rev.id)
    assert sealed_view.visibility_state == "sealed"
    assert sealed_view.digest is None
    assert sealed_view.submissions == []

    # Second reviewer disagrees with blocker on overlapping hotspot -> auto-reveals!
    r2 = svc.submit_review(
        ws=ws,
        reviewer="codex",
        review_request_id=rev.id,
        verdict="request_changes",
        severity="blocker",
        summary="Vec::push allocates inside callback in src/audio.rs:148.",
        file_refs=[
            {"path": "./src\\audio.rs", "line": 148},
            {"path": "src/dsp.rs", "line": 91},
        ],
        alternative_implementations=["Pre-allocate fixed ringbuffer on init"],
        confidence=0.95,
        unresolved_concerns=["Allocates on RT thread under PipeWire"],
    )
    assert r2["revealed_now"] is True

    revealed = svc.get_review(ws, actor="antigravity", review_request_id=rev.id)
    assert revealed.visibility_state == "visible"
    assert revealed.digest is not None
    d = revealed.digest
    assert d["outcome"] == "split_verdict"
    assert d["is_split"] is True
    assert d["has_high_severity"] is True
    assert d["highest_severity"] == "blocker"
    assert d["severity_gap"] is True
    assert d["confidence_min"] == 0.85
    assert d["confidence_max"] == 0.95
    assert d["confidence_spread"] == 0.1

    # Convergent hotspot matched normalized src/audio.rs across both reviewers!
    assert len(d["convergent_hotspots"]) == 1
    assert d["convergent_hotspots"][0]["path"] == "src/audio.rs"
    assert d["convergent_hotspots"][0]["reviewers"] == ["claude", "codex"]
    solo_paths = {s["path"] for s in d["solo_file_refs"]}
    assert solo_paths == {"src/ui.rs", "src/dsp.rs"}
    assert len(d["unresolved_concerns"]) == 2
    assert len(d["alternative_implementations"]) == 1

    # Reveal posted an idempotent `review_digest` message to the thread (and did NOT auto-escalate!)
    thread_msgs = svc.read_thread(ws, actor="antigravity", thread_id=rev.thread_id)["messages"]
    digest_msgs = [m for m in thread_msgs if m.kind == "review_digest"]
    assert len(digest_msgs) == 1
    assert "split_verdict" in digest_msgs[0].body
    assert "src/audio.rs" in digest_msgs[0].body
    assert svc.list_escalations(ws, status="open")["escalations"] == []

    # Notification formatting for split review
    n_title, n_body = format_review_reveal_notification(rev.id, rev.title, d)
    assert "Split blind review" in n_title
    assert "1 shared hotspot" in n_body

    # CLI `sift reviews show` renders the Disagreement Digest cleanly
    base = ["--db", str(paths.db_path), "--config", str(paths.config_path), "--workspace", str(ws_dir)]
    res_cli = runner.invoke(app, [*base, "reviews", "show", rev.id])
    assert res_cli.exit_code == 0, res_cli.output
    assert "Disagreement Digest" in res_cli.output
    assert "SPLIT VERDICT" in res_cli.output
    assert "src/audio.rs" in res_cli.output

    # Unanimous approve case
    rev2 = svc.request_review(
        ws=ws,
        actor="antigravity",
        title="Docs Fix Review",
        problem_statement="Check README wording",
        reviewers=["claude", "codex"],
        independent=True,
    )["review"]
    svc.submit_review(ws, reviewer="claude", review_request_id=rev2.id, verdict="approve", severity="info", summary="Good")
    svc.submit_review(ws, reviewer="codex", review_request_id=rev2.id, verdict="approve_with_comments", severity="minor", summary="LGTM")
    rev2_done = svc.get_review(ws, actor="antigravity", review_request_id=rev2.id)
    assert rev2_done.digest is not None
    assert rev2_done.digest["outcome"] == "unanimous_approve"
    assert rev2_done.digest["is_split"] is False
    assert rev2_done.digest["has_high_severity"] is False


def test_reusable_evidence_snippets_dedupe_windowing_and_cli(sift_env):
    svc = sift_env["service"]
    ws_dir = sift_env["ws_dir"]
    paths = sift_env["paths"]
    init_git_repo(ws_dir)
    ws = ResolvedWorkspace(compute_workspace_id(ws_dir), ws_dir, ws_dir.name)

    # Reject unknown kind and >128 KiB payload
    with pytest.raises(SiftError) as bad_kind:
        svc.attach_evidence(ws, actor="claude", kind="binary_blob", title="Nope", content="abc")
    assert bad_kind.value.code == ErrorCode.VALIDATION_ERROR

    with pytest.raises(SiftError) as too_big:
        svc.attach_evidence(ws, actor="claude", kind="log", title="Huge", content="x" * (MAX_EVIDENCE_BYTES + 10))
    assert too_big.value.code == ErrorCode.VALIDATION_ERROR

    # Attach multi-line log with Windows CRLF
    lines = [f"line {i:03d}: {'ERROR audio underrun' if i in (12, 45) else 'ok'}" for i in range(1, 61)]
    raw_crlf = "\r\n".join(lines) + "\r\n"
    att1 = svc.attach_evidence(
        ws=ws,
        actor="claude",
        kind="log",
        title="PipeWire xrun capture",
        content=raw_crlf,
        command="pw-top -b -n 1",
        exit_code=0,
        tags=["audio", "fedora-45"],
        file_refs=[{"path": "src/audio.rs", "line": 148}],
    )
    assert att1["deduplicated"] is False
    ev1 = att1["evidence"]
    assert ev1.id.startswith("ev_")
    assert ev1.line_count == 60
    assert ev1.source_os is not None

    # Identical content with POSIX LF deduplicates to the exact same evidence ID!
    raw_lf = "\n".join(lines) + "\n"
    att2 = svc.attach_evidence(
        ws=ws,
        actor="codex",
        kind="log",
        title="Duplicate capture",
        content=raw_lf,
    )
    assert att2["deduplicated"] is True
    assert att2["evidence"].id == ev1.id

    # Windowed read (start_line=10, max_lines=5)
    win = svc.get_evidence(ws, evidence_id=ev1.id, start_line=10, max_lines=5)
    assert win["slice"]["start_line"] == 10
    assert win["slice"]["end_line"] == 14
    assert win["slice"]["total_lines"] == 60
    assert win["slice"]["truncated"] is True
    assert "line 012: ERROR audio underrun" in win["slice"]["content"]
    assert "line 015:" not in win["slice"]["content"]

    # Query-filtered read returns only matching lines with original 1-indexed line numbers
    qres = svc.get_evidence(ws, evidence_id=ev1.id, query="ERROR")
    assert qres["slice"]["matched_lines"] == 2
    assert "12: line 012: ERROR audio underrun" in qres["slice"]["content"]
    assert "45: line 045: ERROR audio underrun" in qres["slice"]["content"]

    # list_evidence filters by kind and tag without returning giant content blobs
    listed = svc.list_evidence(ws, kind="log", tag="fedora-45")["evidence"]
    assert [e.id for e in listed] == [ev1.id]

    # CLI evidence add, list, show
    base = ["--db", str(paths.db_path), "--config", str(paths.config_path), "--workspace", str(ws_dir)]
    r_add = runner.invoke(
        app,
        [*base, "--json", "evidence", "add", "--kind", "benchmark", "--title", "Win11 latency", "--content", "p50=1.2ms\np99=2.4ms", "--tag", "perf"],
    )
    assert r_add.exit_code == 0, r_add.output
    ev2_id = json.loads(r_add.output)["data"]["evidence"]["id"]

    r_list = runner.invoke(app, [*base, "--json", "evidence", "list", "--tag", "perf"])
    assert r_list.exit_code == 0, r_list.output
    assert [e["id"] for e in json.loads(r_list.output)["data"]["evidence"]] == [ev2_id]

    r_show = runner.invoke(app, [*base, "evidence", "show", ev2_id, "--query", "p99"])
    assert r_show.exit_code == 0, r_show.output
    assert "2: p99=2.4ms" in r_show.output
