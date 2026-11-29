"""Regression tests for the 5-phase modularization refactor.

Guards the subtle invariants that can break when flat modules are converted
into layered subpackages with backwards-compatible facades:

1. Standalone cold-interpreter import of every subpackage (no hidden import
   order dependencies or circular imports).
2. Package default ``toolrecall/config.toml`` discovery from ``toolrecall/config/``.
3. Live attribute forwarding + monkeypatch restoration on ``toolrecall.cache``,
   ``toolrecall.proxy``, and ``toolrecall.cli`` facades.
4. ``importlib.reload()`` compatibility for ``toolrecall.proxy`` extra hosts.
5. ``RuntimeContext`` dependency injection into ``DaemonServer``.
6. Every refactored subpackage has ``__init__.py`` for setuptools wheel discovery.
"""

import importlib
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "toolrecall"

NEW_SUBPACKAGES = (
    "toolrecall.security",
    "toolrecall.security.gate",
    "toolrecall.mcp",
    "toolrecall.mcp.multiplexer",
    "toolrecall.engine",
    "toolrecall.engine.db",
    "toolrecall.engine.lru",
    "toolrecall.engine.pipeline",
    "toolrecall.engine.ttl",
    "toolrecall.engine.gc",
    "toolrecall.telemetry",
    "toolrecall.telemetry.stats",
    "toolrecall.caching",
    "toolrecall.caching.files",
    "toolrecall.caching.terminal",
    "toolrecall.caching.mcp",
    "toolrecall.caching.api",
    "toolrecall.caching.browser",
    "toolrecall.caching.work_ledger",
    "toolrecall.proxy",
    "toolrecall.proxy.canon",
    "toolrecall.proxy.dedup_policy",
    "toolrecall.proxy.prefix",
    "toolrecall.proxy.usage",
    "toolrecall.proxy.server",
    "toolrecall.proxy.debug",
    "toolrecall.cli",
    "toolrecall.cli.setup",
    "toolrecall.cli.daemon",
    "toolrecall.cli.stats",
    "toolrecall.cli.docs",
    "toolrecall.cli.shim",
    "toolrecall.cli.doctor",
    "toolrecall.config",
    "toolrecall.config.defaults",
    "toolrecall.config.storage",
    "toolrecall.config.network",
    "toolrecall.config.mcp",
    "toolrecall.config.runtime",
    "toolrecall.config.views",
    "toolrecall.daemon_handlers",
    "toolrecall.daemon_handlers.admin",
    "toolrecall.daemon_handlers.cache",
    "toolrecall.daemon_handlers.context",
    "toolrecall.daemon_handlers.mcp",
    "toolrecall.extras",
    "toolrecall.extras.mcp_docs",
    "toolrecall.extras.mcp_fetch",
    "toolrecall.extras.mcp_github",
    "toolrecall.extras.mcp_seqthink",
    "toolrecall.extras.mcp_time",
    "toolrecall.extras.tui_top",
    "toolrecall.extras.updater",
    "toolrecall.extras.venvs",
    "toolrecall.runtime",
)


def test_every_new_subpackage_imports_cleanly_in_cold_subprocess(tmp_path):
    """Importing any subpackage first in a fresh interpreter must never hit a circular import."""
    # Batch in one subprocess per top-level subpackage to stay fast while testing cold import order.
    top_packages = [
        "toolrecall.security",
        "toolrecall.mcp",
        "toolrecall.engine",
        "toolrecall.telemetry",
        "toolrecall.caching",
        "toolrecall.proxy",
        "toolrecall.cli",
        "toolrecall.config",
        "toolrecall.daemon_handlers",
        "toolrecall.extras",
        "toolrecall.runtime",
    ]
    env = {
        "PATH": "",
        "PYTHONPATH": str(ROOT),
        "TOOLRECALL_CACHE_DB": str(tmp_path / "cold.db"),
        "TOOLRECALL_KNOWLEDGE_DB": str(tmp_path / "cold_k.db"),
    }
    for mod in top_packages:
        proc = subprocess.run(
            [sys.executable, "-c", f"import {mod}"],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
        assert proc.returncode == 0, f"Cold import of {mod} failed:\n{proc.stderr}"


def test_all_refactored_submodules_are_importable():
    """Every module in the refactored layout imports cleanly."""
    for mod in NEW_SUBPACKAGES:
        loaded = importlib.import_module(mod)
        assert loaded is not None


def test_config_package_loads_bundled_config_toml(monkeypatch, tmp_path):
    """toolrecall/config/__init__.py must resolve ../config.toml, not config/config.toml."""
    from toolrecall.config import Config

    monkeypatch.delenv("TOOLRECALL_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    cfg = Config()
    # Package default config.toml defines [cache] and [mcp] sections; if it
    # failed to load, _data would be missing package defaults.
    assert "cache" in cfg._data
    assert "mcp" in cfg._data
    assert isinstance(cfg.mcp_allowed_terminal_commands, list)
    assert len(cfg.mcp_allowed_terminal_commands) > 0


def test_cache_facade_attribute_forwarding_and_restore(monkeypatch):
    """Monkeypatching mutable globals on toolrecall.cache forwards to canonical submodules."""
    from toolrecall import cache
    from toolrecall.engine import db as engine_db
    from toolrecall.engine import ttl as engine_ttl
    from toolrecall.telemetry import stats as telemetry_stats

    orig_prune = telemetry_stats._LAST_ACCESS_PRUNE
    orig_check = engine_db._LAST_INTEGRITY_CHECK
    orig_swr = engine_ttl._swr_window

    monkeypatch.setattr(cache, "_LAST_ACCESS_PRUNE", 12345.0)
    monkeypatch.setattr(cache, "_LAST_INTEGRITY_CHECK", 67890.0)
    monkeypatch.setattr(cache, "_swr_window", lambda: 999)

    assert telemetry_stats._LAST_ACCESS_PRUNE == 12345.0
    assert cache._LAST_ACCESS_PRUNE == 12345.0
    assert engine_db._LAST_INTEGRITY_CHECK == 67890.0
    assert engine_ttl._swr_window() == 999

    monkeypatch.undo()
    assert telemetry_stats._LAST_ACCESS_PRUNE == orig_prune
    assert engine_db._LAST_INTEGRITY_CHECK == orig_check
    assert engine_ttl._swr_window is orig_swr


def test_proxy_facade_forwarding_and_reload(monkeypatch):
    """Proxy facade forwards _USAGE_LOG_PATH and refreshes FORWARD_HOSTS on reload."""
    from toolrecall import proxy
    from toolrecall.proxy import server as proxy_server
    from toolrecall.proxy import usage as proxy_usage

    monkeypatch.setattr(proxy, "_USAGE_LOG_PATH", "/tmp/test_usage_facade.csv")
    assert proxy_usage._USAGE_LOG_PATH == "/tmp/test_usage_facade.csv"
    monkeypatch.undo()

    monkeypatch.setenv("TOOLRECALL_FORWARD_EXTRA_HOSTS", "facade-check.internal")
    try:
        importlib.reload(proxy)
        assert "facade-check.internal" in proxy.FORWARD_HOSTS
        assert "facade-check.internal" in proxy_server.FORWARD_HOSTS
    finally:
        monkeypatch.delenv("TOOLRECALL_FORWARD_EXTRA_HOSTS", raising=False)
        importlib.reload(proxy)
    assert "facade-check.internal" not in proxy.FORWARD_HOSTS


def test_cli_facade_forwarding(monkeypatch):
    """CLI facade forwards monkeypatched helpers to cli.daemon and cli.setup."""
    from toolrecall import cli
    from toolrecall.cli import daemon as cli_daemon
    from toolrecall.cli import setup as cli_setup

    monkeypatch.setattr(cli, "_ensure_daemon", lambda *a, **k: "patched-daemon")
    monkeypatch.setattr(cli, "_host_os", lambda: "patched-os")

    assert cli_daemon._ensure_daemon() == "patched-daemon"
    assert cli_setup._host_os() == "patched-os"


def test_runtime_context_injected_security_gate_is_used_by_daemon(tmp_path):
    """DaemonServer must use the SecurityGate passed via RuntimeContext, not construct a second one."""
    from unittest import mock

    from toolrecall.config import load_config
    from toolrecall.daemon import DaemonServer
    from toolrecall.runtime import RuntimeContext

    custom_gate = mock.Mock()
    custom_gate.check_read_path.return_value = "blocked-by-injected-gate"
    ctx = RuntimeContext.build(cfg=load_config(), security=custom_gate)
    server = DaemonServer(socket_path=str(tmp_path / "rt.sock"), runtime=ctx)

    assert server.security is custom_gate
    assert server.security.check_read_path("/etc/passwd") == "blocked-by-injected-gate"


def test_engine_pipeline_classify_touch_adaptive_and_size_cap(monkeypatch):
    """engine.pipeline enforces allowlists, bumps hit counters by tier, and checks byte caps."""
    import sqlite3

    from toolrecall import ttl_policy
    from toolrecall.engine import ttl as engine_ttl
    from toolrecall.engine.pipeline import (
        check_body_size_cap,
        classify_and_touch_row,
        resolve_adaptive_ttl,
    )

    with pytest.raises(ValueError, match="Unsupported cache table"):
        classify_and_touch_row(
            None,
            table="evil_table",
            key_col="request_hash",
            key_val="k",
            expires_at=9999999999.0,
            now=1.0,
        )

    with pytest.raises(ValueError, match="Unsupported cache table"):
        resolve_adaptive_ttl(
            None,
            table="evil_table",
            key_col="request_hash",
            key_val="k",
            content_col="data",
            new_content="x",
            base_ttl=60,
        )

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE api_cache (request_hash TEXT PRIMARY KEY, response_body TEXT, hits INTEGER, hit_streak INTEGER)"
    )
    conn.execute("INSERT INTO api_cache VALUES ('k1', 'body-a', 1, 2)")

    monkeypatch.setattr(engine_ttl, "_swr_window", lambda: 60)

    tier_fresh = classify_and_touch_row(
        conn, table="api_cache", key_col="request_hash", key_val="k1", expires_at=200.0, now=100.0
    )
    assert tier_fresh == ttl_policy.SWR_FRESH
    row = conn.execute(
        "SELECT hits, hit_streak FROM api_cache WHERE request_hash = 'k1'"
    ).fetchone()
    assert (row["hits"], row["hit_streak"]) == (2, 3)

    tier_stale = classify_and_touch_row(
        conn,
        table="api_cache",
        key_col="request_hash",
        key_val="k1",
        expires_at=80.0,
        now=100.0,
        bump_hits_on_stale=True,
    )
    assert tier_stale == ttl_policy.SWR_SERVE_STALE
    row = conn.execute(
        "SELECT hits, hit_streak FROM api_cache WHERE request_hash = 'k1'"
    ).fetchone()
    assert (row["hits"], row["hit_streak"]) == (3, 3)

    tier_exp = classify_and_touch_row(
        conn,
        table="api_cache",
        key_col="request_hash",
        key_val="k1",
        expires_at=10.0,
        now=100.0,
        bump_hits_on_stale=True,
    )
    assert tier_exp == ttl_policy.SWR_EXPIRED
    row = conn.execute(
        "SELECT hits, hit_streak FROM api_cache WHERE request_hash = 'k1'"
    ).fetchone()
    assert (row["hits"], row["hit_streak"]) == (3, 3)

    seen_rows = []

    def _spy_next_ttl(base_ttl, existing_row):
        seen_rows.append(existing_row["hit_streak"] if existing_row is not None else None)
        return base_ttl * 2 if existing_row is not None else base_ttl

    monkeypatch.setattr(engine_ttl, "_next_ttl", _spy_next_ttl)
    assert (
        resolve_adaptive_ttl(
            conn,
            table="api_cache",
            key_col="request_hash",
            key_val="k1",
            content_col="response_body",
            new_content="body-a",
            base_ttl=60,
        )
        == 120
    )
    assert (
        resolve_adaptive_ttl(
            conn,
            table="api_cache",
            key_col="request_hash",
            key_val="k1",
            content_col="response_body",
            new_content="body-b",
            base_ttl=60,
        )
        == 60
    )
    assert seen_rows == [3, None]

    assert check_body_size_cap("abc", 3) == (False, 3)
    assert check_body_size_cap("abcd", 3) == (True, 4)
    assert check_body_size_cap(b"\x00\x01", 1) == (True, 2)
    assert check_body_size_cap("é", 1) == (True, 2)


def test_config_views_are_narrow_and_wired_by_runtime_context():
    """Config views expose only their subsystem's attributes and wire through RuntimeContext."""
    from toolrecall.config import (
        McpMultiplexConfigView,
        SecurityConfigView,
        TrackerConfigView,
        load_config,
    )
    from toolrecall.runtime import RuntimeContext

    cfg = load_config()
    sec_view = cfg.security_view
    mcp_view = cfg.mcp_multiplex_view
    trk_view = cfg.tracker_view

    assert isinstance(sec_view, SecurityConfigView)
    assert isinstance(mcp_view, McpMultiplexConfigView)
    assert isinstance(trk_view, TrackerConfigView)

    assert sec_view.mcp_allowed_paths == cfg.mcp_allowed_paths
    assert mcp_view.mcp_multiplex_servers == cfg.mcp_multiplex_servers
    assert mcp_view.cache_db == cfg.cache_db
    assert trk_view.tracker_persist_ttl == cfg.tracker_persist_ttl

    with pytest.raises(AttributeError):
        _ = sec_view.cache_db
    with pytest.raises(AttributeError):
        _ = sec_view.update_auto_apply
    with pytest.raises(AttributeError):
        _ = mcp_view.update_auto_apply
    with pytest.raises(AttributeError):
        _ = trk_view.cache_db

    ctx = RuntimeContext.build(cfg=cfg)
    assert isinstance(ctx.security.cfg, SecurityConfigView)
    assert isinstance(ctx.multiplexer.cfg, McpMultiplexConfigView)


def test_extras_alias_shims_preserve_identity_and_exec_module():
    """Top-level aliases resolve to toolrecall.extras.* and support spec.loader.exec_module()."""
    import importlib.util

    import toolrecall.extras.mcp_fetch as extras_mcp_fetch
    import toolrecall.extras.tui_top as extras_tui_top
    import toolrecall.extras.updater as extras_updater
    import toolrecall.mcp_fetch as alias_mcp_fetch
    import toolrecall.tui_top as alias_tui_top
    import toolrecall.updater as alias_updater

    assert alias_updater is extras_updater
    assert alias_tui_top is extras_tui_top
    assert alias_mcp_fetch is extras_mcp_fetch

    spec = importlib.util.find_spec("toolrecall.mcp_fetch")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert callable(getattr(mod, "_validate_url", None))


def test_review_findings_f1_f2_f4_f7_regressions(monkeypatch):
    """Guard against review defects F1, F2, F4, and F7."""
    import inspect

    from toolrecall import cache, daemon, proxy
    from toolrecall.caching import terminal as caching_terminal
    from toolrecall.daemon_handlers import mcp as daemon_mcp
    from toolrecall.engine import lru as engine_lru
    from toolrecall.proxy import debug as proxy_debug
    from toolrecall.transport import TransportClient

    # F1: _fetch_revalidate_once delegator signature must match daemon._fetch_revalidate_once
    assert inspect.signature(daemon_mcp._fetch_revalidate_once) == inspect.signature(
        daemon._fetch_revalidate_once
    )

    # F2: proxy.debug must import TransportClient
    assert getattr(proxy_debug, "TransportClient", None) is TransportClient

    # F4: cache facade forwards mutable constants to canonical submodules
    monkeypatch.setattr(cache, "MAX_MEMORY_MB", 7)
    assert engine_lru.MAX_MEMORY_MB == 7
    monkeypatch.setattr(cache, "DEFAULT_CACHEABLE", {"echo": 10})
    assert caching_terminal.DEFAULT_CACHEABLE == {"echo": 10}
    monkeypatch.undo()

    # F7: FORWARD_HOSTS must stay a mutable set, not a frozenset
    assert isinstance(proxy.FORWARD_HOSTS, set)


def test_all_refactored_packages_have_init_for_wheel_discovery():
    """Every new subpackage directory must contain __init__.py so setuptools packages.find includes it."""
    for subdir in (
        "security",
        "mcp",
        "engine",
        "telemetry",
        "caching",
        "proxy",
        "cli",
        "config",
        "daemon_handlers",
        "extras",
    ):
        init_file = PKG / subdir / "__init__.py"
        assert init_file.is_file(), f"Missing {init_file}"
