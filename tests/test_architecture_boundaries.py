"""Architectural import-boundary tests for the modular monolith layout.

Enforces one-way layer dependencies via AST inspection so extracted
subpackages do not silently re-couple to ``daemon``, ``cli``, or ``proxy``.
"""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "toolrecall"


def _internal_imports(py_file: Path) -> set[str]:
    """Return all ``toolrecall.*`` module paths imported by *py_file*."""
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "toolrecall" or alias.name.startswith("toolrecall."):
                    found.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "toolrecall":
                for alias in node.names:
                    found.add(f"toolrecall.{alias.name}")
            elif mod.startswith("toolrecall."):
                found.add(mod)
    return found


def _assert_no_forbidden(paths: list[Path], forbidden_prefixes: tuple[str, ...]) -> None:
    violations: list[str] = []
    for path in paths:
        rel = path.relative_to(ROOT)
        for imp in sorted(_internal_imports(path)):
            if any(imp == p or imp.startswith(p + ".") for p in forbidden_prefixes):
                violations.append(f"{rel} imports forbidden module {imp}")
    assert not violations, "Architecture boundary violation:\n" + "\n".join(violations)


def test_layer0_keys_has_no_daemon_cache_or_io_imports():
    """Layer-0 keys.py must stay pure: no daemon, cli, cache, proxy, or storage."""
    _assert_no_forbidden(
        [ROOT / "keys.py"],
        (
            "toolrecall.daemon",
            "toolrecall.cli",
            "toolrecall.cache",
            "toolrecall.proxy",
            "toolrecall.storage",
            "toolrecall.mcp",
            "toolrecall.security",
        ),
    )


def test_security_subpackage_is_decoupled_from_runtime_shells():
    """toolrecall/security/ must not import daemon, cli, proxy, or mcp."""
    files = sorted((ROOT / "security").rglob("*.py"))
    assert files
    _assert_no_forbidden(
        files,
        (
            "toolrecall.daemon",
            "toolrecall.cli",
            "toolrecall.proxy",
            "toolrecall.mcp",
        ),
    )


def test_mcp_subpackage_is_decoupled_from_daemon_cli_and_proxy():
    """toolrecall/mcp/ must not import daemon, cli, proxy, or security."""
    files = sorted((ROOT / "mcp").rglob("*.py"))
    assert files
    _assert_no_forbidden(
        files,
        (
            "toolrecall.daemon",
            "toolrecall.cli",
            "toolrecall.proxy",
            "toolrecall.security",
        ),
    )


def test_engine_subpackage_is_layer1_only():
    """Layer-1 toolrecall/engine/ must not import Layer-2/3 subsystems."""
    files = sorted((ROOT / "engine").rglob("*.py"))
    assert files
    _assert_no_forbidden(
        files,
        (
            "toolrecall.daemon",
            "toolrecall.cli",
            "toolrecall.proxy",
            "toolrecall.mcp",
            "toolrecall.security",
            "toolrecall.telemetry",
            "toolrecall.caching",
            "toolrecall.cache",
        ),
    )


def test_telemetry_subpackage_depends_only_on_engine():
    """Layer-2 toolrecall/telemetry/ must not import caching, daemon, cli, proxy, mcp, or security."""
    files = sorted((ROOT / "telemetry").rglob("*.py"))
    assert files
    _assert_no_forbidden(
        files,
        (
            "toolrecall.daemon",
            "toolrecall.cli",
            "toolrecall.proxy",
            "toolrecall.mcp",
            "toolrecall.security",
            "toolrecall.caching",
            "toolrecall.cache",
        ),
    )


def test_caching_subpackage_domains_are_isolated():
    """Each domain module in toolrecall/caching/ must stay decoupled from runtime shells and siblings."""
    domain_files = [p for p in sorted((ROOT / "caching").glob("*.py")) if p.name != "__init__.py"]
    assert domain_files
    _assert_no_forbidden(
        domain_files,
        (
            "toolrecall.daemon",
            "toolrecall.cli",
            "toolrecall.proxy",
            "toolrecall.mcp",
            "toolrecall.security",
            "toolrecall.cache",
        ),
    )
    # Domain modules must not cross-import each other
    for path in domain_files:
        own_mod = f"toolrecall.caching.{path.stem}"
        siblings = tuple(
            f"toolrecall.caching.{other.stem}" for other in domain_files if other != path
        )
        _assert_no_forbidden([path], siblings)
        assert own_mod not in _internal_imports(path)


def test_proxy_subpackage_boundaries():
    """toolrecall/proxy/ stays decoupled from daemon/cli/cache internals, and leaf modules do not import server."""
    proxy_files = sorted((ROOT / "proxy").rglob("*.py"))
    assert proxy_files
    _assert_no_forbidden(
        proxy_files,
        (
            "toolrecall.daemon",
            "toolrecall.cli",
            "toolrecall.security",
            "toolrecall.mcp",
            "toolrecall.engine",
            "toolrecall.caching",
            "toolrecall.cache",
        ),
    )
    leaf_modules = [
        ROOT / "proxy" / name for name in ("canon.py", "dedup_policy.py", "prefix.py", "usage.py")
    ]
    _assert_no_forbidden(
        leaf_modules,
        ("toolrecall.proxy.server", "toolrecall.proxy.debug"),
    )


def test_cli_subpackage_boundaries():
    """Standalone CLI subcommand modules (stats, docs, doctor) must not cross-import sibling CLI modules."""
    for name in ("stats.py", "docs.py", "doctor.py"):
        path = ROOT / "cli" / name
        siblings = tuple(
            f"toolrecall.cli.{other}"
            for other in ("stats", "docs", "doctor", "daemon", "setup", "shim")
            if other != path.stem
        )
        _assert_no_forbidden([path], siblings)


def test_config_subpackage_boundaries():
    """toolrecall/config/ must not import runtime shells or cache/engine subsystems."""
    config_files = sorted((ROOT / "config").rglob("*.py"))
    assert config_files
    _assert_no_forbidden(
        config_files,
        (
            "toolrecall.daemon",
            "toolrecall.cli",
            "toolrecall.proxy",
            "toolrecall.engine",
            "toolrecall.caching",
            "toolrecall.telemetry",
            "toolrecall.security",
            "toolrecall.mcp",
            "toolrecall.cache",
        ),
    )


def test_runtime_context_injection(tmp_path):
    """DaemonServer accepts an injected RuntimeContext instead of hard-wiring services."""
    from toolrecall.config import load_config
    from toolrecall.daemon import DaemonServer
    from toolrecall.runtime import RuntimeContext

    ctx = RuntimeContext.build(cfg=load_config())
    server = DaemonServer(socket_path=str(tmp_path / "test.sock"), runtime=ctx)
    assert server.runtime is ctx
    assert server.cfg is ctx.cfg
    assert server.security is ctx.security
    assert server.multiplexer is ctx.multiplexer
    assert server._context is ctx.context


def test_daemon_handlers_boundaries():
    """Handler modules in toolrecall/daemon_handlers/ must not cross-import sibling handler modules."""
    handler_files = [
        p for p in sorted((ROOT / "daemon_handlers").glob("*.py")) if p.name != "__init__.py"
    ]
    assert handler_files
    for path in handler_files:
        siblings = tuple(
            f"toolrecall.daemon_handlers.{other.stem}" for other in handler_files if other != path
        )
        _assert_no_forbidden([path], siblings)


def test_extras_subpackage_boundaries():
    """toolrecall/extras/ stays decoupled from runtime shells, and core layers never depend on extras."""
    extras_files = sorted((ROOT / "extras").rglob("*.py"))
    assert extras_files
    _assert_no_forbidden(
        extras_files,
        (
            "toolrecall.daemon",
            "toolrecall.daemon_handlers",
            "toolrecall.cli",
            "toolrecall.proxy",
            "toolrecall.security",
            "toolrecall.mcp",
        ),
    )
    core_files = [ROOT / "keys.py", ROOT / "runtime.py"]
    for sub in ("engine", "security", "mcp", "telemetry", "caching", "config", "proxy"):
        core_files.extend(sorted((ROOT / sub).rglob("*.py")))
    _assert_no_forbidden(core_files, ("toolrecall.extras",))


def test_daemon_reexports_backwards_compatible_symbols():
    """Public symbols extracted from daemon.py remain importable from toolrecall.daemon."""
    from toolrecall import cache, daemon
    from toolrecall.caching import cached_api_check, cached_mcp_check, cached_read, cached_terminal
    from toolrecall.engine import LRUCache, garbage_collect, invalidate_all
    from toolrecall.mcp import (
        MCPClientSession,
        MCPMultiplexer,
        build_child_env,
        shutdown_all_mcp_sessions,
    )
    from toolrecall.security import SecurityGate
    from toolrecall.telemetry import get_stats, reset_stats

    assert daemon.SecurityGate is SecurityGate
    assert daemon.MCPClientSession is MCPClientSession
    assert daemon.MCPMultiplexer is MCPMultiplexer
    assert daemon.build_child_env is build_child_env
    assert daemon.shutdown_all_mcp_sessions is shutdown_all_mcp_sessions

    assert cache.LRUCache is LRUCache
    assert cache.garbage_collect is garbage_collect
    assert cache.invalidate_all is invalidate_all
    assert cache.get_stats is get_stats
    assert cache.reset_stats is reset_stats
    assert cache.cached_read is cached_read
    assert cache.cached_terminal is cached_terminal
    assert cache.cached_mcp_check is cached_mcp_check
    assert cache.cached_api_check is cached_api_check
