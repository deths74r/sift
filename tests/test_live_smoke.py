"""Opt-in live smoke test (strictly skipped unless SIFT_RUN_LIVE=1)."""

from __future__ import annotations

import os
import shutil

import pytest

from sift.providers import AntigravityAdapter, ClaudeAdapter, CodexAdapter

pytestmark = pytest.mark.skipif(
    os.environ.get("SIFT_RUN_LIVE") != "1",
    reason="Opt-in live provider test; set SIFT_RUN_LIVE=1 to execute.",
)


@pytest.mark.parametrize(
    ("adapter_cls", "binary"),
    [
        (ClaudeAdapter, "claude"),
        (CodexAdapter, "codex"),
        (AntigravityAdapter, "agy"),
    ],
)
def test_live_read_only_provider_smoke(tmp_path, adapter_cls, binary):
    if not shutil.which(binary):
        pytest.skip(f"{binary} not installed on PATH")
    (tmp_path / "hello.txt").write_text("SIFT_LIVE_SMOKE_TOKEN_42\n", encoding="utf-8")
    adapter = adapter_cls()
    res = adapter.run(
        cwd=tmp_path,
        prompt="Read hello.txt and reply with ONLY the exact token string inside it.",
        execution_mode="read_only",
        timeout_seconds=120,
    )
    assert res.ok is True, f"{binary} failed: {res.error_message}\nstderr={res.stderr}"
    assert "SIFT_LIVE_SMOKE_TOKEN_42" in res.response_text
