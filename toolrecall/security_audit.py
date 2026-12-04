"""Read-only security posture self-check.

Maps a widely circulated nine-item agent-risk checklist — prompt injection,
excessive permissions, runaway loops, data leakage, tool exploitation, side
channels, goal misalignment, cascading failures, weak auditing — onto what this
installation actually does. Every verdict is backed by a live config value or a
row count read from ``cache.db``.

Design constraints (deliberate):

  - **read-only.** It opens the cache database ``mode=ro``, never writes,
    never invalidates, never talks to the daemon socket.
  - **stdlib only.** The zero-runtime-dependency identity holds; no imports
    outside the standard library and this package.
  - **no new config keys.** It reports the posture, it does not configure it.
    Hints name the exact key and value; the user edits ``toolrecall.toml``.
  - **falsifiable.** A verdict without evidence is not emitted. If a probe
    cannot run, the check says so instead of guessing "OK".
  - **no secret values.** Token presence is reported as ``set`` / ``none``,
    never echoed.

Verdicts: ``OK``, ``WARN``, ``CRITICAL``, ``SCOPE-OUT`` (a risk this layer does
not address and must not claim), ``NOT-IMPLEMENTED`` (known gap, tracked).

CLI: ``toolrecall security-audit [--json] [--strict] [--db PATH]``.
Exit codes: ``0`` no CRITICAL, ``1`` at least one CRITICAL, ``2`` ``--strict``
and at least one WARN.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import time
from dataclasses import asdict, dataclass, field
from typing import Any

OK = "OK"
WARN = "WARN"
CRITICAL = "CRITICAL"
SCOPE_OUT = "SCOPE-OUT"
NOT_IMPLEMENTED = "NOT-IMPLEMENTED"

#: Seven days, the retention horizon the docs already promise for archives.
STALE_AFTER_S = 7 * 86_400


@dataclass
class Check:
    """One risk, one verdict, the evidence behind it."""

    risk: str
    verdict: str
    evidence: str
    fix: str = ""


@dataclass
class Facts:
    """Measured facts about the cache database. Missing data stays None."""

    path: str = ""
    exists: bool = False
    size_mb: float | None = None
    mode: int | None = None
    file_rows: int | None = None
    file_mb: float | None = None
    file_oldest_days: float | None = None
    file_rows_stale: int | None = None
    api_rows: int | None = None
    mcp_rows: int | None = None
    mcp_shared_rows: int | None = None
    mcp_shared_no_etag: int | None = None
    mcp_ns_supported: bool | None = None
    sec_events_7d: int | None = None
    sec_event_rules: list = field(default_factory=list)
    access_rows: int | None = None
    access_unattributed: int | None = None
    top_repeat_path: str | None = None
    top_repeat_count: int | None = None


# ─── config access ──────────────────────────────────────────────────────


def _cfg(cfg: Any, name: str, default: Any = None) -> Any:
    """Read a config value that may be a property or a method.

    ``Config`` exposes some knobs as properties (``cache_db``) and some as
    methods (``mcp_allow_terminal()``); callers should not have to care.
    """
    value = getattr(cfg, name, default)
    return value() if callable(value) else value


# ─── database facts ─────────────────────────────────────────────────────


def _ro_connect(db_path: str) -> sqlite3.Connection | None:
    """Open ``db_path`` read-only. Returns None when it is absent/unreadable."""
    if not db_path or not os.path.exists(db_path):
        return None
    try:
        return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
    except sqlite3.Error:
        return None


def _one(conn: sqlite3.Connection, sql: str, params: tuple = (), default=None):
    """Run one aggregate query, tolerating a missing table or column."""
    try:
        row = conn.execute(sql, params).fetchone()
    except sqlite3.Error:
        return default
    if not row:
        return default
    return row[0] if row[0] is not None else default


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """Column names of ``table``; empty set when the table is absent."""
    try:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def collect_facts(db_path: str, now: float | None = None) -> Facts:
    """Measure the cache database. Never raises on a fresh or broken install."""
    now = time.time() if now is None else now
    facts = Facts(path=db_path or "")
    if not db_path or not os.path.exists(db_path):
        return facts

    facts.exists = True
    try:
        st = os.stat(db_path)
        facts.size_mb = round(st.st_size / 1_048_576, 1)
        facts.mode = stat.S_IMODE(st.st_mode)
    except OSError:
        pass

    conn = _ro_connect(db_path)
    if conn is None:
        return facts
    try:
        facts.file_rows = _one(conn, "SELECT COUNT(*) FROM file_cache", default=0)
        facts.file_mb = _one(
            conn,
            "SELECT ROUND(SUM(LENGTH(content)) / 1048576.0, 1) FROM file_cache",
            default=0.0,
        )
        oldest = _one(conn, "SELECT MIN(cached_at) FROM file_cache")
        if oldest:
            facts.file_oldest_days = round((now - float(oldest)) / 86_400, 1)
        facts.file_rows_stale = _one(
            conn,
            "SELECT COUNT(*) FROM file_cache WHERE cached_at < ?",
            (now - STALE_AFTER_S,),
            default=0,
        )
        facts.api_rows = _one(conn, "SELECT COUNT(*) FROM api_cache", default=0)
        facts.mcp_rows = _one(conn, "SELECT COUNT(*) FROM mcp_cache", default=0)
        # file_cache carries a per-client namespace column; mcp_cache does not
        # on every schema version. Detect instead of assuming: a missing column
        # used to make this probe report "0 shared rows" and read as safe.
        mcp_cols = _columns(conn, "mcp_cache")
        facts.mcp_ns_supported = "ns" in mcp_cols
        shared = "COALESCE(ns, '') <> ''" if facts.mcp_ns_supported else "0"
        facts.mcp_shared_rows = _one(
            conn, f"SELECT COUNT(*) FROM mcp_cache WHERE {shared}", default=0
        )
        facts.mcp_shared_no_etag = _one(
            conn,
            f"SELECT COUNT(*) FROM mcp_cache WHERE {shared} AND COALESCE(etag, '') = ''",
            default=0,
        )
        facts.sec_events_7d = _one(
            conn,
            "SELECT COUNT(*) FROM security_events WHERE ts >= ?",
            (now - STALE_AFTER_S,),
            default=None,
        )
        try:
            rows = conn.execute(
                "SELECT rule, COUNT(*) c FROM security_events WHERE ts >= ? "
                "GROUP BY rule ORDER BY c DESC LIMIT 3",
                (now - STALE_AFTER_S,),
            ).fetchall()
            facts.sec_event_rules = [(str(r), int(c)) for r, c in rows]
        except sqlite3.Error:
            pass
        facts.access_rows = _one(conn, "SELECT COUNT(*) FROM access_log", default=0)
        facts.access_unattributed = _one(
            conn,
            "SELECT COUNT(*) FROM access_log WHERE COALESCE(client, '') = ''",
            default=0,
        )
        repeat = _one(
            conn,
            "SELECT path || ' ×' || COUNT(*) FROM access_log "
            "WHERE cached_at >= ? AND path IS NOT NULL "
            "GROUP BY path ORDER BY COUNT(*) DESC LIMIT 1",
            (now - 86_400,),
        )
        if repeat:
            path, _, count = str(repeat).rpartition(" ×")
            facts.top_repeat_path = path
            facts.top_repeat_count = int(count) if count.isdigit() else None
    finally:
        conn.close()
    return facts


# ─── checks ─────────────────────────────────────────────────────────────


def _check_injection(cfg: Any, facts: Facts) -> Check:
    cognitive = bool(_cfg(cfg, "mcp_cognitive_check_enabled", True))
    ast_check = bool(_cfg(cfg, "mcp_ast_check_enabled", True))
    egress = str(cfg.get("security", "egress_mode", default="off")).lower()
    evidence = (
        f"cognitive scan={'on' if cognitive else 'OFF'}, "
        f"AST scan={'on' if ast_check else 'OFF'}, egress_mode={egress}, "
        f"sensitive-file blocklist=always on"
    )
    # Name only the knob that actually failed: a fix hint that lists a setting
    # which is already on reads like the check did not run.
    fixes = []
    if not cognitive:
        fixes.append("[security] cognitive_check_enabled = true")
    if not ast_check:
        fixes.append("[security] ast_check_enabled = true")
    if egress == "off":
        fixes.append(
            '[security] egress_mode = "allowlist" (blocks outbound calls to unlisted hosts)'
        )
    if not cognitive and not ast_check:
        return Check(
            "1. Prompt injection / malicious tool output", CRITICAL, evidence, "; ".join(fixes)
        )
    if fixes:
        return Check(
            "1. Prompt injection / malicious tool output", WARN, evidence, "; ".join(fixes)
        )
    return Check("1. Prompt injection / malicious tool output", OK, evidence)


def _is_broad(path: str) -> bool:
    home = os.path.expanduser("~")
    expanded = os.path.expanduser(str(path))
    return str(path) in {"~", "/", "*", "$HOME", home} or expanded in {home, "/"}


def _check_permissions(cfg: Any, facts: Facts) -> Check:
    paths = list(_cfg(cfg, "mcp_allowed_paths", []) or [])
    broad = [p for p in paths if _is_broad(p)]
    tac = bool(_cfg(cfg, "mcp_tool_access_control", False))
    term = bool(_cfg(cfg, "mcp_allow_terminal", False))
    net = bool(_cfg(cfg, "network_enabled", False))
    exposure = "network (remote clients reach this gate)" if net else "local single-user"
    evidence = (
        f"exposure={exposure}, allowed_paths={paths or '[]'}"
        f"{' (broad: ' + ', '.join(broad) + ')' if broad else ''}, "
        f"tool_access_control={'on' if tac else 'OFF'}, "
        f"allow_terminal={'ON' if term else 'off'}, symlink escapes="
        f"{'allowed' if bool(_cfg(cfg, 'mcp_allow_symlink_escapes', False)) else 'blocked'}"
    )
    # Severity follows the threat model, not the setting: a broad gate behind a
    # local unix socket is a documented tradeoff (SECURITY.md §1.B), the same
    # gate reachable by remote clients is an exposure.
    fix = (
        '[mcp] allowed_paths = ["~/projects", "/tmp"]  # narrow to what the agent needs'
        if broad
        else ""
    )
    if term:
        fix = (fix + "; " if fix else "") + (
            "[security] tool_access_control = true  # default-deny state-changing tools"
            if not tac
            else "review what the terminal tool can reach: allowed_terminal_commands"
        )
    if net and (broad or term):
        return Check("2. Excessive permissions", CRITICAL, evidence, fix)
    if broad or not tac or term:
        return Check(
            "2. Excessive permissions",
            WARN,
            evidence + " — acceptable for a local single-user daemon, unsafe once shared",
            fix,
        )
    return Check("2. Excessive permissions", OK, evidence)


def _check_loops(cfg: Any, facts: Facts) -> Check:
    repeat = (
        f"busiest re-read of one path in 24h: {facts.top_repeat_path} "
        f"×{facts.top_repeat_count} — repeats are measured, not blocked"
        if facts.top_repeat_path
        else "no repeated reads recorded in the last 24h"
    )
    return Check(
        "3. Runaway loops",
        NOT_IMPLEMENTED,
        f"no call/token budget in the daemon or proxy; {repeat}",
        "planned: [security] loop_guard = warn|block over repeated "
        "(client, tool, args_hash) — today this is a cost curve, not a guardrail",
    )


def _check_leakage(cfg: Any, facts: Facts) -> Check:
    problems: list[str] = []
    fix: list[str] = []
    evidence: list[str] = []

    if facts.mode is not None:
        mode = oct(facts.mode)
        evidence.append(f"cache.db mode={mode}")
        if facts.mode & 0o077:
            problems.append("cache.db readable by group/other")
            fix.append(f"chmod 600 {facts.path}")
    if facts.file_rows_stale:
        evidence.append(
            f"file_cache: {facts.file_rows} files, {facts.file_mb} MB of contents, "
            f"oldest {facts.file_oldest_days}d, {facts.file_rows_stale} rows >7d"
        )
        problems.append(f"{facts.file_rows_stale} stale file bodies retained")
        # No age-based purge ships yet: GC only handles tables with expires_at,
        # and file_cache rows live until the file's mtime changes. Say so rather
        # than suggesting a flag that does not exist.
        fix.append(
            "no age-based purge ships yet (planned: [cache] file_max_age_days wired into gc); "
            "today `toolrecall invalidate` clears file_cache wholesale"
        )
    elif facts.file_rows is not None:
        evidence.append(
            f"file_cache: {facts.file_rows} files, {facts.file_mb} MB, "
            f"oldest {facts.file_oldest_days}d"
        )
    if facts.api_rows is not None:
        evidence.append(f"api_cache: {facts.api_rows} rows (TTL-bounded, prompts included)")
    if bool(_cfg(cfg, "libsql_sync_enabled", False)):
        evidence.append("libsql sync: ON (cache leaves this host)")
        problems.append("embeddings sync to a remote libSQL endpoint")
        fix.append("[storage] libsql_sync_enabled = false")

    if not facts.exists:
        evidence.append(f"no cache.db at {facts.path}")
    if problems:
        return Check(
            "4. Data leakage",
            WARN,
            "; ".join(evidence) + " — " + "; ".join(problems),
            "; ".join(fix),
        )
    return Check("4. Data leakage", OK, "; ".join(evidence) or "no cache database yet")


def _check_tool_exploitation(cfg: Any, facts: Facts) -> Check:
    validator = bool(cfg.get("mcp", "require_validator", default=False))
    net = bool(_cfg(cfg, "network_enabled", False))
    shared = facts.mcp_shared_rows or 0
    no_etag = facts.mcp_shared_no_etag or 0
    evidence = (
        f"require_validator={'on' if validator else 'OFF'}, network={'on' if net else 'off'}, "
        f"mcp_cache scoping="
        f"{'per-client ns' if facts.mcp_ns_supported else 'none — one shared namespace'}, "
        f"shared-scope rows={shared}" + (f" ({no_etag} without ETag)" if no_etag else "")
    )
    fix = "[mcp] require_validator = true  # re-run the server instead of trusting a TTL"
    if not validator and (net or shared):
        return Check(
            "5. Tool exploitation (poisoned output replayed)",
            CRITICAL,
            evidence,
            fix,
        )
    if not validator and no_etag:
        return Check("5. Tool exploitation (poisoned output replayed)", WARN, evidence, fix)
    if not validator:
        return Check(
            "5. Tool exploitation (poisoned output replayed)",
            WARN,
            evidence + " (single-user, short TTL — validator adds a re-run check)",
            fix,
        )
    return Check("5. Tool exploitation (poisoned output replayed)", OK, evidence)


def _check_side_channels(cfg: Any, facts: Facts) -> Check:
    net = bool(_cfg(cfg, "network_enabled", False))
    tls = bool(_cfg(cfg, "network_tls", False))
    token = bool(_cfg(cfg, "network_token", None))
    public = bool(_cfg(cfg, "network_allow_public", False))
    unattributed = facts.access_unattributed or 0
    total = facts.access_rows or 0
    ratio = (unattributed / total) if total else 0.0
    evidence = (
        f"network={'on' if net else 'off'}"
        + (
            f" (tls={'on' if tls else 'OFF'}, token={'set' if token else 'none'}, "
            f"public={'yes' if public else 'no'})"
            if net
            else ""
        )
        + f"; access_log attribution: {unattributed}/{total} rows have no client id "
        f"({ratio:.0%})"
    )
    if net and not token:
        return Check(
            "6. Side channels",
            CRITICAL,
            evidence,
            '[network] token = "<secret>"  # an unauthenticated relay is a shared side channel',
        )
    if net and not tls:
        return Check(
            "6. Side channels",
            CRITICAL,
            evidence,
            "[network] tls = true",
        )
    if total and ratio > 0.5:
        return Check(
            "6. Side channels",
            WARN,
            evidence + " — a cache hit cannot be attributed to the agent that warmed it",
            "planned: populate access_log.client from the bridge/agent id "
            "(today only shim callers carry one, so cross-agent reads are unattributable)",
        )
    return Check("6. Side channels", OK, evidence)


def _check_scope_out(risk: str, why: str) -> Check:
    return Check(risk, SCOPE_OUT, why, "")


def _check_auditing(cfg: Any, facts: Facts) -> Check:
    if facts.sec_events_7d is None:
        return Check(
            "9. Weak auditing",
            WARN,
            "no security_events table in this database (schema predates the "
            "telemetry work, or the DB is empty)",
            "restart the daemon once on a build that creates the table",
        )
    rules = ", ".join(f"{r} ×{c}" for r, c in facts.sec_event_rules) or "none"
    evidence = (
        f"security_events rows in 7d={facts.sec_events_7d} ({rules}); "
        f"access_log rows={facts.access_rows} with client attribution; "
        f"path provenance recorded per access and per write"
    )
    if facts.sec_events_7d == 0:
        return Check(
            "9. Weak auditing",
            WARN,
            evidence + " — zero events: either no gate fired or recording is unwired",
            "trigger a denied read and re-run; if still zero, reporting is unwired",
        )
    return Check("9. Weak auditing", OK, evidence)


def collect(cfg: Any = None, db_path: str | None = None, now: float | None = None) -> list[Check]:
    """Run every check. Read-only and side-effect free."""
    if cfg is None:
        from toolrecall.config import Config

        cfg = Config()
    if db_path is None:
        from toolrecall.storage import active_db_path

        db_path = active_db_path(cfg)
    facts = collect_facts(db_path, now=now)
    return [
        _check_injection(cfg, facts),
        _check_permissions(cfg, facts),
        _check_loops(cfg, facts),
        _check_leakage(cfg, facts),
        _check_tool_exploitation(cfg, facts),
        _check_side_channels(cfg, facts),
        _check_scope_out(
            "7. Goal misalignment",
            "out of scope: the cache layer never chooses objectives",
        ),
        _check_scope_out(
            "8. Cascading failures",
            "out of scope: no agent-to-agent fan-out in this process",
        ),
        _check_auditing(cfg, facts),
    ]


# ─── output ─────────────────────────────────────────────────────────────


def summarize(checks: list[Check]) -> dict:
    counts = {OK: 0, WARN: 0, CRITICAL: 0, SCOPE_OUT: 0, NOT_IMPLEMENTED: 0}
    for check in checks:
        counts[check.verdict] = counts.get(check.verdict, 0) + 1
    return counts


def render(checks: list[Check], facts: Facts | None = None) -> str:
    """Human-readable table. Widths are computed, not guessed."""
    width = max(len(c.risk) for c in checks)
    lines = ["ToolRecall security audit (read-only)", ""]
    lines.append(f"{'risk'.ljust(width)}  verdict")
    lines.append(f"{'-' * width}  {'-' * 12}")
    for check in checks:
        lines.append(f"{check.risk.ljust(width)}  {check.verdict}")
        lines.append(f"  evidence: {check.evidence}")
        if check.fix:
            lines.append(f"  fix:      {check.fix}")
    counts = summarize(checks)
    lines.append("")
    lines.append(
        "summary: "
        f"{counts[OK]} OK, {counts[WARN]} WARN, {counts[CRITICAL]} CRITICAL, "
        f"{counts[SCOPE_OUT]} scope-out, {counts[NOT_IMPLEMENTED]} not-implemented"
    )
    if facts is not None:
        lines.append(
            f"database: {facts.path} ({facts.size_mb} MB, "
            f"mode {oct(facts.mode) if facts.mode is not None else 'n/a'})"
            if facts.exists
            else f"database: {facts.path} (absent)"
        )
    return "\n".join(lines)


def exit_code(checks: list[Check], strict: bool = False) -> int:
    counts = summarize(checks)
    if counts[CRITICAL]:
        return 1
    if strict and counts[WARN]:
        return 2
    return 0


def run(argv: list[str] | None = None) -> int:
    """CLI entry point. Parses only the flags this command owns."""
    args = list(argv or [])
    as_json = "--json" in args
    strict = "--strict" in args
    db_path = None
    if "--db" in args:
        index = args.index("--db")
        if index + 1 < len(args):
            db_path = args[index + 1]

    checks = collect(db_path=db_path)
    facts = collect_facts(db_path or _default_db_path())
    code = exit_code(checks, strict=strict)

    if as_json:
        payload = {
            "generated_at": time.time(),
            "db_path": facts.path,
            "checks": [asdict(c) for c in checks],
            "counts": summarize(checks),
            "exit_code": code,
        }
        print(json.dumps(payload, indent=2))
    else:
        print(render(checks, facts))
    return code


def _default_db_path() -> str:
    from toolrecall.config import Config
    from toolrecall.storage import active_db_path

    return active_db_path(Config())
