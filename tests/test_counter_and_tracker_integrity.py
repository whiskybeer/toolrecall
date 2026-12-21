"""Regression tests for Commit 1: counter integrity, caching fixes, and ContextTracker."""

from __future__ import annotations

import os
import warnings
from unittest import mock

import pytest

from toolrecall import _db, cache, shim
from toolrecall.config import Config
from toolrecall.context_tracker import MAX_HINT_PATHS, ContextTracker
from toolrecall.daemon_handlers.admin import AdminHandlersMixin
from toolrecall.daemon_handlers.context import ContextHandlersMixin
from toolrecall.daemon_handlers.mcp import McpHandlersMixin
from toolrecall.telemetry import agent_activity, stats as tstats


@pytest.fixture
def isolated_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLRECALL_CACHE_DB", str(tmp_path / "c1.db"))
    with _db._db_lock:
        if _db._db_real is not None:
            _db._db_real.close()
            _db._db_real = None
    _db._cached_config = None
    cache._init()
    yield tmp_path
    with _db._db_lock:
        if _db._db_real is not None:
            _db._db_real.close()
            _db._db_real = None
    _db._cached_config = None


def test_measured_tier_record_does_not_increment_hits_or_agent_stats(isolated_cache):
    tstats._record(
        "mcp_delta",
        hit=True,
        tokens_not_sent_measured=320,
        path="/tmp/a.py",
        agent_id="hermes:s1",
    )
    with _db._db() as conn:
        row = conn.execute(
            "SELECT hits, misses, tokens_not_sent_measured FROM cache_stats WHERE category = 'mcp_delta'"
        ).fetchone()
        agent_rows = conn.execute(
            "SELECT * FROM agent_cache_stats WHERE agent_id = 'hermes:s1'"
        ).fetchall()
    assert tuple(row) == (0, 0, 320)
    assert agent_rows == []


def test_read_categories_excludes_mcp_dedup():
    assert "mcp_dedup" not in agent_activity.READ_CATEGORIES


def test_shim_stub_branch_does_not_double_count_file_cache(tmp_path, monkeypatch):
    real_file = tmp_path / "big.txt"
    real_file.write_text("x" * 200)
    stub_file = tmp_path / "stub.txt"
    stub_file.write_text("stub content")

    monkeypatch.setattr(shim, "_stub_maybe", lambda *a, **kw: "stub content")
    monkeypatch.setattr(shim, "_local_materialise", lambda text: str(stub_file))
    calls = []
    monkeypatch.setattr(shim, "_local_count", lambda *a, **kw: calls.append(a))

    handle = shim._serve_local(
        {"content": "x" * 200, "lossless": True, "source": "agent_tool", "tokens": 50},
        str(real_file),
        "r",
        "text",
        (),
        {},
    )
    assert handle is not None
    with handle:
        assert handle.read() == "stub content"

    assert calls == []


def test_skill_write_and_patch_accounting_and_invalidation(isolated_cache, tmp_path):
    skill_root = tmp_path / "skills" / "cat" / "demo-skill"
    skill_root.mkdir(parents=True)
    (skill_root / "SKILL.md").write_text("# Demo Skill\n" + ("details\n" * 40))

    import toolrecall.caching.files as files_mod

    skill_dirs = [str(tmp_path / "skills")]
    files_mod._skill_cache.clear()

    miss = files_mod.cached_skill("demo-skill", skill_dirs)
    assert miss["cached"] is False
    mem_hit = files_mod.cached_skill("demo-skill", skill_dirs)
    assert mem_hit["cached"] is True

    # Evict memory cache to exercise SQLite skill hit path as well
    files_mod._skill_cache.clear()
    db_hit = files_mod.cached_skill("demo-skill", skill_dirs)
    assert db_hit["cached"] is True

    target = str(tmp_path / "target.txt")
    assert not cache.cached_write(target, "v1\n" * 20).get("unchanged", False)
    # Write hit saves IO without recording disk read
    assert cache.cached_write(target, "v1\n" * 20)["unchanged"] is True
    # Seed read cache, then overwrite via cached_write -> must invalidate SQLite too
    cache.cached_read(target)
    assert not cache.cached_write(target, "v2\n" * 20).get("unchanged", False)
    assert cache.cached_read(target)["content"] == "v2\n" * 20

    # Patch not_found is miss, already_applied is hit with io_tokens_saved
    pfile = tmp_path / "patch.txt"
    pfile.write_text("alpha = 2\n")
    assert cache.cached_patch(str(pfile), "missing_old", "missing_new")["reason"] == "not_found"
    assert cache.cached_patch(str(pfile), "alpha = 1", "alpha = 2")["reason"] == "already_applied"

    stats = cache.get_stats()
    assert stats["skill_cache"]["hits"] == 2
    assert stats["skill_cache"]["io_tokens_saved"] > 0
    assert stats["write_cache"]["hits"] == 1
    assert stats["write_cache"]["tokens_read_from_disk"] == 0
    assert stats["write_cache"]["io_tokens_saved"] > 0
    assert stats["patch_cache"]["hits"] == 1
    assert stats["patch_cache"]["misses"] == 1
    assert stats["patch_cache"]["io_tokens_saved"] > 0


def test_mcp_lookup_key_does_not_record_phantom_miss(isolated_cache):
    class _DummyMCP(McpHandlersMixin):
        pass

    h = _DummyMCP()
    h._handle_mcp_store(
        {"key": "my-lookup-key", "content": "payload-v1", "scope": "local", "etag": '"v1"'}
    )
    served = h._handle_mcp_serve({"key": "my-lookup-key", "scope": "local"})
    assert served["served"] is True
    assert served["data"] == "payload-v1"

    stats = cache.get_stats()
    assert stats.get("mcp_cache", {}).get("misses", 0) == 0
    assert stats.get("mcp_cache", {}).get("hits", 0) == 0

    hit = cache.cached_mcp_check("_generic", "_lookup", {"key": "my-lookup-key"}, scope="local")
    assert hit["cached"] is True
    assert cache.get_stats()["mcp_cache"]["hits"] == 1
    assert cache.get_stats()["mcp_cache"]["misses"] == 0


def test_recall_get_records_io_without_context_tokens(isolated_cache, monkeypatch):
    class _DummyAdmin(AdminHandlersMixin):
        cfg = mock.Mock(recall_enabled=True, spill_enabled=False)

    monkeypatch.setattr(
        "toolrecall.recall.get",
        lambda *a, **kw: {
            "content": "hello",
            "tokens": 250,
            "summary": "",
            "content_type": "text",
            "reproducible": False,
        },
    )
    res = _DummyAdmin()._handle_recall_get({"node_id": "n1"})
    assert res["entry"]["tokens"] == 250
    stats = cache.get_stats()
    assert stats["recall"]["io_tokens_saved"] == 250
    assert stats["recall"]["tokens_saved_to_llm"] == 0


def test_access_log_money_keep_days_accepted_in_config(tmp_path):
    toml_file = tmp_path / "toolrecall.toml"
    toml_file.write_text("[cache]\naccess_log_money_keep_days = 14\n")
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        cfg = Config(str(toml_file))
    assert cfg.get("cache", "access_log_money_keep_days") == 14
    assert [x for x in w if "unknown" in str(x.message).lower()] == []


def test_context_tracker_dirty_before_checkpoint_not_marked_clean_and_hint_capped(tmp_path):
    f1 = tmp_path / "edited.py"
    f2 = tmp_path / "clean.py"
    f1.write_text("x = 1\n" * 20)
    f2.write_text("y = 2\n" * 20)

    ct = ContextTracker()
    ct.set_checkpoint("init")
    ct.mark_read(str(f1))
    ct.mark_read(str(f2))
    ct.mark_dirty(str(f1))
    # Advance checkpoint after writing f1 without re-reading f1
    ct.set_checkpoint("after_edit")

    res = ct.get_dirty()
    assert str(f1.resolve()) not in res["dirty"]  # checkpoint-scoped
    assert str(f1.resolve()) not in res["clean"]  # edited-since-read never treated as clean
    assert str(f2.resolve()) in res["clean"]
    # Clean tokens banked only f2, not f1
    assert ct.get_stats()["ctx_dropped_tokens_total"] == os.path.getsize(f2) // 4

    # If agent re-reads f1 after writing it, f1 becomes clean again
    f1.write_text("x = 2\n" * 20)
    ct.mark_read(str(f1))
    res2 = ct.get_dirty()
    assert str(f1.resolve()) in res2["clean"]

    class _DummyCtx(ContextHandlersMixin):
        _context = None

    huge_clean = [f"/tmp/project/file_{i}.py" for i in range(MAX_HINT_PATHS + 15)] + [
        "/home/user/.env",
        "/tmp/bad\nline.py",
    ]
    hint = _DummyCtx()._format_context_hint({"clean": huge_clean, "dirty": []})
    assert ".env" not in hint
    assert "bad\nline" not in hint
    bullet_lines = [line for line in hint.splitlines() if line.startswith("  - ")]
    assert len(bullet_lines) == MAX_HINT_PATHS
