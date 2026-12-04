"""toolrecall top — zero-dependency interactive TUI dashboard (stdlib curses).

Views (``1``–``5`` or ``Tab``; ``VIEW_NAMES`` holds the internal names):
  1  Saved ("context") — the plain-language 24h summary shared with
     ``toolrecall status`` (measured numbers only), then the context tracker;
     Enter refreshes a stale file, ``c`` sets a checkpoint
  2  Access log — scrollable recent request log (HIT/MISS colored)
  3  Trend — daily hit rate and worst path classes (``toolrecall.trend``)
  4  Cache stats — per-cache hits/misses/hit-rate/token accounting (I/O)
  5  Help / keybindings and the I/O vs context vs money metric tiers

Data sources: daemon UDS when reachable ("cache_status", "context_*",
"cache_refresh_file"); read-only SQLite fallback for stats/log when the
daemon is down. Actions (refresh file, set checkpoint) require the daemon.

Read-only by design: no invalidate-all/reset-keys exposed.

Usage:
    toolrecall top [--interval SECONDS] [--db PATH] [--once]
Non-tty runs print a plain-text snapshot (stats + context summary).
"""

from __future__ import annotations

import argparse
import curses
import logging
import os
import re
import sqlite3
import sys
import threading
import time

from toolrecall.telemetry import agent_activity, light_stats, local_metrics, periods
from toolrecall.telemetry.summary import _fmt_ms, summary_lines
from toolrecall.trend import SHARE_MIN_CALLS
from typing import Any

try:
    from ..transport import TransportClient, DEFAULT_PATH
    from ..config import load_config
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    from toolrecall.transport import TransportClient, DEFAULT_PATH  # type: ignore
    from toolrecall.config import load_config  # type: ignore

CATEGORIES = [
    "file_cache",
    "terminal_cache",
    "mcp_cache",
    "api_cache",
    "skill_cache",
    "write_cache",
    "script_cache",
    "code_cache",
    "browser_cache",
]

# Context wall for the session-replay tier: naive requests above this many
# tokens cannot exist (the provider rejects/overflows them — a real-world
# run hits compaction or a fresh session instead). NOT the UI's model limit;
# the constant that separates "re-sent history the provider would refuse"
# from "expensive but billable". Disclosed in HELP_TEXT; tuning it changes
# only the wall-crossing count, never the measured token sums.
_CONTEXT_WALL = 200_000

HELP_TEXT = [
    "toolrecall top — interactive dashboard (read-only)",
    "",
    "1/2/3/4   switch view: saved (savings) / access log / trend / stats",
    "tab       cycle views",
    "up/down   scroll (log, context views); move selection",
    "enter     context view: refresh the selected stale file on disk",
    "c         context view: set a new checkpoint (context tracker)",
    "r         force refresh now",
    "q / esc   quit",
    "",
    "SAVED VIEW (press 1): what ToolRecall did for you in the last 24h.",
    "  Same lines as `toolrecall status`. Measured numbers only:",
    "  p cycles the window: last 24h -> 7 days -> 30 days -> all history.",
    "  Only agents active in that window are listed.",
    "  One block per agent (Claude Code, Hermes, Antigravity, ...):",
    "  removed from prompts   drop in the provider's own prompt count when",
    "                         ToolRecall cleaned up a session's context",
    "  deepest prompt         largest prompt sent, and how large it would",
    "                         have been with the removed tokens still in it",
    "  value at API prices    removed tokens priced at list rates (only where",
    "                         a price is known; not what you were billed)",
    "  no cost reported       the provider gives no dollar cost (subscription",
    "                         or API key look the same)",
    "  tool reads             file/MCP reads answered from the local cache,",
    "                         counted since the last stats reset",
    "  security summary       blocked reads / egress refusals enforced locally",
    "",
    "STATS VIEW (press 4): per-cache counters plus local operational metrics",
    "  (proxy latency/errors, security gate, MCP multiplexer, cache internals).",
    "",
    "Data: daemon UDS when up, read-only SQLite fallback when down.",
    "Actions need the daemon; they are safe (no cache-wide invalidation).",
]


def human_tokens(n: int) -> str:
    n = int(n)
    if abs(n) >= 1_000_000_000:
        return f"{n / 1_000_000_000:.1f}B"
    if abs(n) >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if abs(n) >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def age_str(ts: float) -> str:
    if not ts:
        return "-"
    d = max(0, int(time.time() - ts))
    if d < 60:
        return f"{d}s"
    if d < 3600:
        return f"{d // 60}m"
    if d < 86400:
        return f"{d // 3600}h"
    return f"{d // 86400}d"


def resolve_db(explicit: str | None) -> str:
    if explicit:
        return os.path.expanduser(explicit)
    env = os.environ.get("TOOLRECALL_CACHE_DB")
    if env:
        return env
    try:
        return load_config().cache_db
    except Exception:  # noqa: BLE001 — config load must never break the dashboard
        return os.path.join(os.path.expanduser("~"), ".toolrecall", "cache.db")


def _daemon_cmd(payload: dict, timeout: float = 3.0) -> dict | None:
    """Send one command to the daemon. None on any failure."""
    try:
        tc = TransportClient(DEFAULT_PATH)
        resp = tc.send(payload, timeout=timeout)
    except Exception:  # noqa: BLE001 — any transport failure = fallback mode
        return None
    if isinstance(resp, dict) and "error" in resp:
        return {"_error": resp["error"]}
    return resp if isinstance(resp, dict) else None


# ─── Data gathering ──────────────────────────────────────────


def stats_via_daemon() -> dict | None:
    """Live stats over UDS. Returns dict with _daemon=True, or None."""
    resp = _daemon_cmd({"cmd": "cache_status"})
    if resp is None or "_error" in resp:
        return None
    result = resp.get("result")
    if isinstance(result, dict):
        out = dict(result)
        out["_daemon"] = True
        return out
    return None


def _open_ro(db: str):
    """Open a cache.db read-only, with a copy-snapshot fallback.

    Plain ``mode=ro`` fails on a WAL database when the -shm index is
    missing/uncreatable (e.g. directory not writable, shm deleted by a
    cleaner while no writer exists to rebuild it) -> sqlite3.Error
    "unable to open database file". Fallback: copy db + -wal into a
    writable temp dir and read there — recovers committed-but-
    uncheckpointed WAL frames without touching the original.

    Returns a connection, or None if both paths fail.
    """
    try:
        con = sqlite3.connect("file:" + db + "?mode=ro", uri=True)
        # connect() is LAZY and even 'SELECT 1' is a constant — probe with a
        # statement that forces a real page read (sqlite_master scan), which
        # is where the ro/WAL -shm failure actually surfaces.
        con.execute("SELECT count(*) FROM sqlite_master").fetchone()
        return con
    except sqlite3.Error:
        try:
            con.close()
        except Exception as _close_err:  # noqa: BLE001 — close-failure carries no signal
            logging.getLogger("toolrecall.tui").debug("snapshot con.close failed: %s", _close_err)
    import shutil
    import tempfile

    try:
        snapdir = tempfile.mkdtemp(prefix="tr_top_read_")
        snap = os.path.join(snapdir, "cache.db")
        shutil.copy(db, snap)
        for suffix in ("-wal",):
            sidecar = db + suffix
            if os.path.exists(sidecar):
                try:
                    shutil.copy(sidecar, snap + suffix)
                except OSError:
                    pass
        con = sqlite3.connect("file:" + snap + "?mode=ro", uri=True)
        try:
            con.execute("SELECT 1").fetchone()
        except sqlite3.Error:
            return None
        try:
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass
        return con
    except (OSError, sqlite3.Error):
        return None


def stats_via_sqlite(db: str) -> dict | None:
    """Read-only SQLite fallback. Returns dict with _daemon=False, or None."""
    stats: dict[str, Any] = {}
    con = _open_ro(db)
    if con is None:
        return None
    try:
        rows = con.execute(
            "SELECT category, hits, misses, io_tokens_saved,"
            " tokens_saved_to_llm, updated_at FROM cache_stats"
        ).fetchall()
        for cat, hits, misses, t_saved, ctx_saved, upd in rows:
            total = hits + misses
            hr = (str(round(hits / total * 100)) + "%") if total else "-"
            stats[cat] = {
                "hits": hits,
                "misses": misses,
                "tokens_served_from_cache": t_saved,
                "tokens_not_sent_to_llm": ctx_saved,
                "hit_rate": hr,
                "updated_at": upd,
            }
        out = dict(stats)
        out["_daemon"] = False
        try:
            out["security_events"] = local_metrics.security_events_summary(days=1.0, db_path=db)
        except Exception:  # noqa: BLE001 — fail-soft observability
            pass
        try:
            out["mcp_health"] = local_metrics.mcp_health_summary(db_path=db)
        except Exception:  # noqa: BLE001 — fail-soft observability
            pass
        return out
    except sqlite3.Error:
        return None
    finally:
        con.close()


def access_rows(db: str, limit: int = 200) -> list:
    """Recent access_log rows, newest last. [] if unavailable."""
    con = _open_ro(db)
    if con is None:
        return []
    try:
        rows = con.execute(
            "SELECT category, COALESCE(path, ''), hit, tokens, cached_at"
            " FROM access_log ORDER BY id DESC LIMIT " + str(int(limit))
        ).fetchall()
        rows.reverse()
        return rows
    except sqlite3.Error:
        return []
    finally:
        con.close()


def money_today(usage_csv: str | None = None) -> dict | None:
    """Billed-truth aggregation from the proxy usage CSV (today, UTC).

    Returns None when the CSV is absent or has no rows today — the honest
    'no proxy traffic' state. Fields:
      requests, prompt, completion, replays (cache_status=HIT),
      median (prompt-token median — the re-sent-history diagnostic),
      dedup_tokens (wire-verified tokens removed from requests pre-billing
      — the per-request Y in "sent X, not sent Y"),
      cache_read_tokens (provider prefix-cache reads — v4 rows carry the
      OpenAI prompt_tokens_details.cached_tokens nesting; 0 on pre-v4 rows),
      cache_discount_usd (provider-reported cache discount in dollars —
      0 = not reported, never guessed).
    """
    path = usage_csv or os.path.join(os.path.expanduser("~"), ".toolrecall", "proxy_usage.csv")
    if not os.path.isfile(path):
        return None
    import csv as _csv
    from datetime import datetime, timezone

    requests = prompt = completion = replays = 0
    sizes = []
    dedup_tokens = 0
    cache_read = 0
    cache_discount = 0.0
    cost = 0.0
    cost_rows = 0
    replay_tokens = 0
    miss_durations: list[float] = []
    hit_durations: list[float] = []
    ttft_values: list[float] = []
    overhead_values: list[float] = []
    upstream_errors = 0
    upstream_retries = 0
    upstream_errors_by_status: dict[str, int] = {}
    day_start = (
        datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    )
    try:
        with open(path, errors="replace") as f:
            for row in _csv.DictReader(f):
                try:
                    ts = float(row.get("timestamp") or 0)
                    p = int(row.get("prompt_tokens") or 0)
                except ValueError:
                    continue
                if ts < day_start:
                    continue
                requests += 1
                is_hit = (row.get("cache_status") or "").strip().upper() == "HIT"
                dur = local_metrics._safe_float(row.get("duration_ms"))
                ovh = local_metrics._safe_float(row.get("overhead_ms"))
                if ovh > 0.0:
                    overhead_values.append(ovh)
                # A HIT is a call ToolRecall answered from cache — the model
                # never saw it. Its prompt tokens are NOT sent; counting them
                # in `prompt` put ToolRecall's single largest saving on the
                # cost side of the ledger (2026-09-21: 7,289 lifetime HITs,
                # 39.1M tokens, all mis-signed). Split before summing.
                if is_hit:
                    if dur > 0.0:
                        hit_durations.append(dur)
                    replays += 1
                    replay_tokens += p
                    # Cost on a HIT row is the cached body's ORIGINAL price
                    # replayed, not money charged again — the provider was
                    # never called. Skipping it keeps `cost_usd` billed-truth.
                    continue
                if dur > 0.0:
                    miss_durations.append(dur)
                ttft = local_metrics._safe_float(row.get("ttft_ms"))
                if ttft > 0.0:
                    ttft_values.append(ttft)
                sc = local_metrics._safe_int(row.get("status_code"))
                if sc >= 400:
                    upstream_errors += 1
                    sc_key = str(sc)
                    upstream_errors_by_status[sc_key] = upstream_errors_by_status.get(sc_key, 0) + 1
                ret = local_metrics._safe_int(row.get("retries"))
                if ret > 0:
                    upstream_retries += ret
                prompt += p
                completion += int(row.get("completion_tokens") or 0)
                if p > 0:
                    sizes.append(p)
                try:
                    dedup_tokens += int(row.get("dedup_tokens") or 0)
                except (TypeError, ValueError):
                    pass
                try:
                    cache_read += int(row.get("cache_read_tokens") or 0)
                except (TypeError, ValueError):
                    pass
                try:
                    cache_discount += float(row.get("cache_discount_usd") or 0.0)
                except (TypeError, ValueError):
                    pass
                try:
                    c = float(row.get("cost_usd") or 0.0)
                except (TypeError, ValueError):
                    c = 0.0
                else:
                    cost += c
                if c > 0:
                    cost_rows += 1
    except OSError:
        return None
    if not requests:
        return None
    sizes.sort()
    median = sizes[len(sizes) // 2] if sizes else 0
    return {
        "requests": requests,
        "prompt": prompt,
        "completion": completion,
        "replays": replays,
        "median": median,
        "dedup_tokens": dedup_tokens,
        # Prompt tokens of calls answered entirely from cache — the model was
        # never asked, so these are NOT sent (see the HIT split above).
        "replay_tokens": replay_tokens,
        # Provider prefix-cache reads (cache_read_tokens column; v4 rows carry
        # the OpenAI prompt_tokens_details.cached_tokens nesting) and the
        # provider-reported cache discount in dollars (v4; 0 = not reported —
        # never claim a dollar saving the provider didn't report).
        "cache_read_tokens": cache_read,
        "cache_discount_usd": cache_discount,
        # Provider-reported dollars summed over rows that carried a cost.
        # cost_rows == 0 means the column held no provider cost at all
        # (pre-v2 rows, estimate fallbacks) — report None, not $0.00.
        "cost_usd": cost if cost_rows else None,
        "miss_p50_ms": round(local_metrics.percentile(miss_durations, 50.0), 2),
        "miss_p95_ms": round(local_metrics.percentile(miss_durations, 95.0), 2),
        "hit_p50_ms": round(local_metrics.percentile(hit_durations, 50.0), 2),
        "ttft_p50_ms": round(local_metrics.percentile(ttft_values, 50.0), 2),
        "overhead_p50_ms": round(local_metrics.percentile(overhead_values, 50.0), 2),
        "upstream_errors": upstream_errors,
        "upstream_retries": upstream_retries,
        "upstream_errors_by_status": upstream_errors_by_status,
    }


def stubbed_today(db: str) -> tuple[int, int]:
    """Today-scoped wire-verified stub tokens from access_log (+ all-days).

    The bridge logs every dedup-stub event to access_log under the
    ``mcp_dedup`` category (daemon cmd ``dedup_tokens``). That per-day
    attribution is what the cumulative ``cache_stats.tokens_not_sent_measured``
    counter lacks — the saved view used to print that cumulative number
    under a "today" header (12.6M next to a 15.9M billed-today; most of it
    earned on earlier days). Sums the log instead:

    Returns (today_tokens, window_tokens); day boundary = UTC midnight,
    matching money_today(). (0, 0) when the db/log is unavailable — callers
    treat that as "no stub data", never as zero savings.
    """
    con = _open_ro(db)
    if con is None:
        return 0, 0
    try:
        rows = con.execute(
            "SELECT cached_at, tokens FROM access_log WHERE category IN ('mcp_dedup', 'mcp_delta', 'incremental_reads')"
        ).fetchall()
    except sqlite3.Error:
        return 0, 0
    finally:
        con.close()
    from datetime import datetime, timezone

    day_start = (
        datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    )
    today = 0
    window = 0
    for ts, tokens in rows:
        try:
            tokens = int(tokens or 0)
        except (TypeError, ValueError):
            continue
        window += tokens
        if (ts or 0) >= day_start:
            today += tokens
    return today, window


def session_replay_today(usage_csv: str | None = None, db: str | None = None) -> dict | None:
    """Naive-equivalent context load via REPLAY (deterministic, wire-measured).

    The umbrella counts tokens REMOVED at the stub event once — but in a
    naive world (no ToolRecall) that removed content would ride along in
    EVERY subsequent request of the conversation (prompt = full history).
    The session-length claim (7-9x) lives in that amplification, which no
    per-event counter can see. This collector reconstructs it:

      - Sessions: CSV requests (non-HIT) split at >15 min gaps — the same
        gap rule attaches a stub to the next request in its session.
      - Actual request size  = billed prompt p (what the provider saw).
      - Naive request size   = p + dedup_tokens (blocks TR removed within
        the request) + Σ stub tokens stubbed earlier in the session (the
        content a naive world would re-send every turn).
      - Wall = _CONTEXT_WALL tokens: naive requests above it are requests
        the naive world CANNOT make (context overflow → compaction or a
        new session). That count IS the session-capacity story.

    Every input is measured (billed prompts, wire-verified stubs, logged
    timestamps); the construction is the replay: one deterministic
    re-computation with the stubs/dedup switched off. Estimates here are
    the segmentation choices (15-min gap, wall constant), disclosed in
    HELP_TEXT — never a hidden multiplier.

    Returns None when there is no traffic today. HIT rows are excluded
    from the request stream (their prompt column carries the synthesized
    response size, not a request prompt).
    """
    path = usage_csv or os.path.join(os.path.expanduser("~"), ".toolrecall", "proxy_usage.csv")
    if not os.path.isfile(path):
        return None
    import bisect
    import csv as _csv
    from datetime import datetime, timezone

    day_start = (
        datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    )
    reqs: list[tuple[float, int, int]] = []
    try:
        with open(path, errors="replace") as f:
            for row in _csv.DictReader(f):
                try:
                    ts = float(row.get("timestamp") or 0)
                except ValueError:
                    continue
                if ts < day_start:
                    continue
                if (row.get("cache_status") or "").strip().upper() == "HIT":
                    continue  # replay rows carry no request prompt
                try:
                    p = int(float(row.get("prompt_tokens") or 0))
                    d = int(float(row.get("dedup_tokens") or 0))
                except (TypeError, ValueError):
                    continue
                reqs.append((ts, p, d))
    except OSError:
        return None
    if not reqs:
        return None
    reqs.sort()

    # Wire-verified stub events (tokens, timestamp) from access_log.
    stubs: list[tuple[float, int]] = []
    con = _open_ro(db) if db else None
    if con is not None:
        try:
            for ts, tokens in con.execute(
                "SELECT cached_at, tokens FROM access_log"
                " WHERE category IN ('mcp_dedup', 'mcp_delta', 'incremental_reads') AND cached_at >= ? AND tokens > 0",
                (day_start,),
            ):
                stubs.append((float(ts), int(tokens or 0)))
        except sqlite3.Error:
            stubs = []  # unreadable log → replay tier degrades to None downstream
        finally:
            con.close()
    stubs.sort()

    # Attach each stub to its session: the next request within GAP seconds.
    GAP = 900  # 15 min idle = session boundary (same rule for both uses)
    rts = [t for t, _, _ in reqs]
    attached: list[tuple[float, int]] = []
    for ts, tk in stubs:
        i = bisect.bisect_right(rts, ts)
        if i < len(rts) and rts[i] - ts < GAP:
            attached.append((ts, tk))
    attached.sort()

    # Split sessions at the same gap.
    sessions: list[list[tuple[float, int, int]]] = []
    cur = [reqs[0]]
    for prev, nxt in zip(reqs, reqs[1:]):
        if nxt[0] - prev[0] > GAP:
            sessions.append(cur)
            cur = []
        cur.append(nxt)
    sessions.append(cur)

    act_total = naive_total = act_peak = naive_peak = 0
    dedup_sum = 0
    ride_slots = 0  # measured: requests that carry at least one removed part
    # Pass 1: totals and peaks (the limit is only knowable after the peak).
    for s in sessions:
        s_first, s_last = s[0][0], s[-1][0]
        s_stubs = [t for t in attached if s_first <= t[0] <= s_last]
        out = 0
        si = 0
        for ts, p, d in s:
            while si < len(s_stubs) and s_stubs[si][0] <= ts:
                out += s_stubs[si][1]
                si += 1
            a = p
            n = p + d + out
            dedup_sum += d
            if out:
                ride_slots += 1
            act_total += a
            naive_total += n
            act_peak = max(act_peak, a)
            naive_peak = max(naive_peak, n)
    if naive_total <= 0:
        return None
    # MEASURED context limit (2026-09-20): the old hard-coded 200K was
    # empirically wrong — a 245,947-token request was accepted and billed,
    # so the view claimed "over the limit" for requests the provider took.
    # The largest ACTUAL request proves the model accepts at least that
    # much; the floor keeps a sane value on tiny days. Only naive requests
    # above this proven-acceptable size count as impossible.
    limit = max(_CONTEXT_WALL, act_peak)
    # Pass 2: limit crossings against the measured limit.
    wall_naive = wall_act = 0
    for s in sessions:
        s_first, s_last = s[0][0], s[-1][0]
        s_stubs = [t for t in attached if s_first <= t[0] <= s_last]
        out = 0
        si = 0
        for ts, p, d in s:
            while si < len(s_stubs) and s_stubs[si][0] <= ts:
                out += s_stubs[si][1]
                si += 1
            if p + d + out > limit:
                wall_naive += 1
            if p > limit:
                wall_act += 1
    attached_tokens = sum(tk for _, tk in attached)
    # Bridge arithmetic (what the saved view explains): naive = actual +
    # avoided. avoided splits into the request's own deduped blocks (counted
    # once — conservative: a naive client would re-send duplicates in later
    # turns too, so this UNDERcounts) and the attached stub tokens riding
    # along in every later request of their session (the amplification).
    amplified_stubs = naive_total - act_total - dedup_sum
    return {
        "requests": len(reqs),
        "sessions": len(sessions),
        "stubs_attached": len(attached),
        "stubs_dropped": len(stubs) - len(attached),
        "actual_total": act_total,
        "naive_total": naive_total,
        "avoided_total": naive_total - act_total,
        "dedup_sum": dedup_sum,
        "stub_attached_tokens": attached_tokens,
        "amp_stubs": (amplified_stubs / attached_tokens) if attached_tokens else 0.0,
        "ride_slots": ride_slots,
        "savings_pct": 100.0 * (1.0 - act_total / naive_total),
        "amp": naive_total / max(1, act_total),
        "peak_actual": act_peak,
        "peak_naive": naive_peak,
        "wall_naive": wall_naive,
        "wall_act": wall_act,
        "limit": limit,
    }


def blocked_reads_today(log_path: str | None = None) -> list[dict]:
    """Blocked reads today (sensitive-file / policy-denied), from the
    daemon log. Bounded tail (8k lines), today only, deduped per path
    with count + current size (content never reached the LLM — the
    size shown is what the security gate kept out).
    """
    path = log_path or os.path.join(
        os.path.expanduser("~"), ".toolrecall", "logs", "toolrecall.log"
    )
    if not os.path.isfile(path):
        return []
    day_start = time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d"))
    blocked: dict[str, dict] = {}
    try:
        with open(path, errors="replace") as f:
            tail = f.readlines()[-8000:]
    except OSError:
        return []
    rx = re.compile(
        r"^(\S+ \S+) \w+ toolrecall\.\w+ "
        r"(?:Blocked read of sensitive file: (.+?) \(matched"
        r"|Blocked path not in allowed_paths[^:]*: )(.+)$"
    )
    for line in tail:
        if "Blocked" not in line:
            continue
        m = rx.match(line)
        if not m:
            continue
        path = (m.group(2) or m.group(3) or "").strip()
        if not path:
            continue
        try:
            ts = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
        except ValueError:
            continue
        if ts < day_start:
            continue
        entry = blocked.setdefault(path, {"path": path, "count": 0, "last": 0.0})
        entry["count"] += 1
        entry["last"] = max(entry["last"], ts)
    out = sorted(blocked.values(), key=lambda e: -e["count"])
    for e in out:
        try:
            e["size_str"] = human_tokens(os.path.getsize(e["path"]))
        except OSError:
            e["size_str"] = "?"  # deleted or permission-denied — still blocked
    return out


def context_via_daemon() -> dict | None:
    """Context tracker snapshot over UDS: stats + stale. None if daemon down.

    Response-shape note: context handlers return the tracker dict at TOP
    level (transport only adds ``v: 1``), unlike cache_status which nests
    under ``result``. Accept both.
    """
    stats = _daemon_cmd({"cmd": "context_get_stats"})
    stale = _daemon_cmd({"cmd": "context_get_stale"})
    if stats is None or "_error" in stats:
        return None
    out = dict(stats.get("result") or {k: v for k, v in stats.items() if k != "v"})
    if stale and "_error" not in stale:
        s = stale.get("result") or {k: v for k, v in stale.items() if k != "v"}
        out["stale"] = s.get("stale", [])
        out["est_reclaimable_tokens"] = s.get("est_reclaimable_tokens", 0)
    else:
        out["stale"] = []
        out["est_reclaimable_tokens"] = 0
    return out


def health_header() -> dict:
    """Cheap health subset: pid alive, socket exists."""
    info = {"pid_alive": False, "socket": False, "pid": ""}
    pid_file = os.path.join(os.path.expanduser("~"), ".toolrecall", "daemon.pid")
    try:
        with open(pid_file) as f:
            pid = f.read().strip()
        info["pid"] = pid
        if pid.isdigit():
            info["pid_alive"] = os.path.exists("/proc/" + pid)
    except FileNotFoundError:
        pass  # no pid file = daemon not running — the normal down case
    except OSError:
        info["pid_alive"] = False
    # os.path.exists() never raises — no handler needed for the socket probe.
    info["socket"] = os.path.exists(DEFAULT_PATH)
    return info


def daemon_running() -> bool:
    """Same liveness rule as ``toolrecall status``: pid alive and socket present."""
    h = health_header()
    return bool(h.get("pid_alive") and h.get("socket"))


def summary_for(snapshot: dict) -> list[str]:
    """The shared 24h summary for a snapshot (see ``toolrecall.telemetry.summary``)."""
    health = snapshot.get("health")
    kwargs = {"health": health} if health else {}
    return summary_lines(
        snapshot.get("stats") or {},
        snapshot.get("agents") or [],
        daemon_running(),
        snapshot.get("period") or periods.DEFAULT,
        snapshot.get("since"),
        bool(snapshot.get("loading")),
        **kwargs,
    )


# Week/month/total windows parse a large part of the usage log (up to ~2 s), so the
# dashboard computes them in a background thread and keeps showing the previous
# result meanwhile; the 24h window is cheap and always computed inline.
TREND_TTL = 30.0  # seconds; the trend view's queries cost ~1.4 s
_AGENTS_TTL = {"day": 0.0, "week": 15.0, "month": 60.0, "total": 60.0}
_agents_cache: dict[str, tuple[float, tuple[list[dict], float | None]]] = {}
_agents_threads: dict[str, threading.Thread] = {}
_agents_lock = threading.Lock()


def _compute_agents(db: str, p: periods.Period) -> tuple[list[dict], float | None]:
    info: dict = {}
    agents = agent_activity.collect(
        p.days,
        agent_stats=light_stats.agent_stats(db),
        max_bytes=p.max_bytes,
        info=info,
    )
    return agents, info.get("since")


def _agents_worker(db: str, p: periods.Period) -> None:
    try:
        result = _compute_agents(db, p)
    except Exception:  # noqa: BLE001 — a dashboard must not die on data
        result = ([], None)
    with _agents_lock:
        _agents_cache[p.key] = (time.time(), result)
        _agents_threads.pop(p.key, None)


def agents_loading(period: str = periods.DEFAULT) -> bool:
    """True while ``period`` has no result yet and one is being computed."""
    with _agents_lock:
        return period in _agents_threads and period not in _agents_cache


def agents_snapshot(
    db: str, period: str = periods.DEFAULT, block: bool = False
) -> tuple[list[dict], float | None]:
    """``(per-agent activity for the period, oldest request timestamp)``.

    Never raises: ``([], None)`` on any error. Same collector ``toolrecall status``
    uses, so the two cannot disagree. The 24h window (and ``block=True``, used by
    ``--once``) computes inline; wider windows return the cached result at once —
    stale if need be, empty on the very first call — and refresh in the background.
    """
    p = periods.PERIODS.get(period, periods.PERIODS[periods.DEFAULT])
    ttl = _AGENTS_TTL.get(p.key, 0.0)
    if ttl <= 0 or block:
        try:
            result = _compute_agents(db, p)
        except Exception:  # noqa: BLE001
            return [], None
        if ttl > 0:
            with _agents_lock:
                _agents_cache[p.key] = (time.time(), result)
        return result
    with _agents_lock:
        hit = _agents_cache.get(p.key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        if p.key not in _agents_threads:
            t = threading.Thread(target=_agents_worker, args=(db, p), daemon=True)
            _agents_threads[p.key] = t
            t.start()
    return hit[1] if hit else ([], None)


def snapshot_factory(db: str, period: str = periods.DEFAULT, block: bool = False) -> dict:
    """One stats snapshot for ``period``: daemon stats w/ sqlite fallback."""
    stats = stats_via_daemon()
    if stats is None:
        stats = stats_via_sqlite(db)
    agents, since = agents_snapshot(db, period, block)
    p = periods.PERIODS.get(period, periods.PERIODS[periods.DEFAULT])
    st_dict = stats if isinstance(stats, dict) else {}
    sec = st_dict.get("security_events") if p.days == 1.0 and "security_events" in st_dict else None
    if not isinstance(sec, dict):
        try:
            sec = light_stats.security_summary(db, p.days)
        except Exception:  # noqa: BLE001 — fail-soft
            sec = {}
    mcp = st_dict.get("mcp_health") if "mcp_health" in st_dict else None
    if not isinstance(mcp, dict):
        try:
            mcp = light_stats.mcp_health(db)
        except Exception:  # noqa: BLE001 — fail-soft
            mcp = {}
    mcp_totals = mcp.get("totals") or {} if isinstance(mcp, dict) else {}
    has_health = (
        int(sec.get("in_window") or 0) > 0
        or int(mcp_totals.get("calls") or 0) > 0
        or int(mcp_totals.get("restarts") or 0) > 0
        or int(mcp_totals.get("errors") or 0) > 0
    )
    snap: dict[str, Any] = {
        "stats": stats,
        "db": db,
        "db_path": db,
        "period": period,
        "since": since,
        "agents": agents,
        "loading": (not block) and agents_loading(period),
    }
    if has_health:
        snap["health"] = {"security": sec, "mcp": mcp}
    return snap


# ─── Actions (all safe; require daemon) ──────────────────────


def action_refresh_file(path: str) -> tuple[bool, str]:
    """Invalidate + re-read one file via the daemon (safe, ungated)."""
    resp = _daemon_cmd({"cmd": "cache_refresh_file", "path": path}, timeout=10.0)
    if resp is None:
        return False, "daemon unreachable — cannot refresh"
    if "_error" in resp:
        return False, "refresh failed: " + str(resp["_error"])
    if isinstance(resp.get("result"), dict) and resp["result"].get("error"):
        return False, "refresh failed: " + str(resp["result"]["error"])
    return True, "refreshed " + path


def action_set_checkpoint() -> tuple[bool, str]:
    """Mark a context-tracker checkpoint (safe)."""
    resp = _daemon_cmd({"cmd": "context_set_checkpoint"})
    if resp is None:
        return False, "daemon unreachable — cannot set checkpoint"
    if "_error" in resp:
        return False, "checkpoint failed: " + str(resp["_error"])
    return True, "checkpoint set"


# ─── Plain rendering (non-tty) ───────────────────────────────


def _operational_blocks(st: dict, money: dict | None) -> list[tuple[str, list[tuple[str, str]]]]:
    """Build concise operational metric blocks shared by View 4 and plain rendering."""
    blocks: list[tuple[str, list[tuple[str, str]]]] = []

    if isinstance(money, dict) and (
        float(money.get("miss_p50_ms") or 0) > 0
        or float(money.get("hit_p50_ms") or 0) > 0
        or int(money.get("upstream_errors") or 0) > 0
        or int(money.get("upstream_retries") or 0) > 0
    ):
        items: list[tuple[str, str]] = []
        lat_bits: list[str] = []
        miss_p50 = float(money.get("miss_p50_ms") or 0)
        if miss_p50 > 0:
            miss_p95 = float(money.get("miss_p95_ms") or miss_p50)
            lat_bits.append(f"miss {_fmt_ms(miss_p50)}/{_fmt_ms(miss_p95)}")
        ttft = float(money.get("ttft_p50_ms") or 0)
        if ttft > 0:
            lat_bits.append(f"ttft {_fmt_ms(ttft)}")
        ovh = float(money.get("overhead_p50_ms") or 0)
        if ovh > 0:
            lat_bits.append(f"overhead {_fmt_ms(ovh)}")
        hit_p50 = float(money.get("hit_p50_ms") or 0)
        if hit_p50 > 0:
            lat_bits.append(f"hit {_fmt_ms(hit_p50)}")
        if lat_bits:
            items.append(("  ".join(lat_bits), ""))
        err_n = int(money.get("upstream_errors") or 0)
        ret_n = int(money.get("upstream_retries") or 0)
        if err_n > 0 or ret_n > 0:
            by_st = money.get("upstream_errors_by_status") or {}
            st_str = ", ".join(
                f"{int(c)}× {k}"
                for k, c in sorted(by_st.items(), key=lambda kv: (-int(kv[1]), str(kv[0])))[:3]
                if int(c) > 0
            )
            msg = f"upstream errors {err_n}"
            if st_str:
                msg += f" ({st_str})"
            if ret_n > 0:
                msg += f"  retries {ret_n}"
            items.append((msg, "err" if err_n > 0 else ""))
        if items:
            blocks.append(("proxy latency & errors [today]:", items))

    sec = st.get("security_events") if isinstance(st, dict) else None
    if isinstance(sec, dict) and (
        int(sec.get("in_window") or 0) > 0 or int(sec.get("total") or 0) > 0
    ):
        by_rule = sec.get("by_rule") or {}
        rules = ", ".join(
            f"{r}: {int(c)}"
            for r, c in sorted(by_rule.items(), key=lambda kv: (-int(kv[1]), str(kv[0])))[:4]
            if int(c) > 0
        )
        line = f"{int(sec.get('in_window') or 0)} in window ({int(sec.get('total') or 0)} total)"
        if rules:
            line += f"  [{rules}]"
        blocks.append(("security gate & egress [24h]:", [(line, "")]))

    mcp = st.get("mcp_health") if isinstance(st, dict) else None
    mcp_tot = (mcp.get("totals") or {}) if isinstance(mcp, dict) else {}
    mcp_srv = (mcp.get("servers") or {}) if isinstance(mcp, dict) else {}
    if int(mcp_tot.get("calls") or 0) > 0 or mcp_srv:
        items = [
            (
                "calls %d (avg %s)  warm/cold %d/%d  restarts %d  err %d"
                % (
                    int(mcp_tot.get("calls") or 0),
                    _fmt_ms(float(mcp_tot.get("avg_ms") or 0.0)),
                    int(mcp_tot.get("warm_reuses") or 0),
                    int(mcp_tot.get("cold_starts") or 0),
                    int(mcp_tot.get("restarts") or 0),
                    int(mcp_tot.get("errors") or 0),
                ),
                "",
            )
        ]
        for srv, s in sorted(
            mcp_srv.items(), key=lambda kv: (-int(kv[1].get("calls") or 0), kv[0])
        )[:4]:
            items.append(
                (
                    "  %-16s calls=%d  avg=%s  err=%d  restarts=%d"
                    % (
                        srv[:16],
                        int(s.get("calls") or 0),
                        _fmt_ms(float(s.get("avg_ms") or 0.0)),
                        int(s.get("errors") or 0),
                        int(s.get("restarts") or 0),
                    ),
                    "dim",
                )
            )
        blocks.append(("mcp multiplexer:", items))

    ci = st.get("cache_internals") if isinstance(st, dict) else None
    if isinstance(ci, dict) and ci.get("available"):
        lru = ci.get("lru") or {}
        swr = ci.get("swr") or {}
        dbl = ci.get("db_lock") or {}
        blocks.append(
            (
                "cache internals:",
                [
                    (
                        "lru %.2f/%.2f MB (evictions %d)  swr %d fresh/%d stale  lock %d acq/%d cont (max %.1fms)"
                        % (
                            float(lru.get("memory_mb") or 0.0),
                            float(lru.get("max_mb") or 0.0),
                            int(lru.get("evictions") or 0),
                            int(swr.get("fresh") or 0),
                            int(swr.get("serve_stale") or 0),
                            int(dbl.get("acquires") or 0),
                            int(dbl.get("contended") or 0),
                            float(dbl.get("max_wait_ms") or 0.0),
                        ),
                        "",
                    )
                ],
            )
        )

    return blocks


def render_plain(snapshot: dict) -> str:
    """Plain-text snapshot (non-tty / agentic mode, --once).

    The shared 24h summary first, then the details a person acts on: stale
    files and the recent access log. Measured numbers only — no chars/4 figures.
    """
    lines = ["toolrecall top  " + time.strftime("%Y-%m-%d %H:%M:%S"), ""]
    lines.extend(summary_for(snapshot))

    st = snapshot.get("stats") or {}
    rows = [(c, st[c]) for c in CATEGORIES if st.get(c) and (st[c]["hits"] or st[c]["misses"])]
    if rows:
        lines.append("")
        lines.append("DETAILS")
        lines.append("  %-14s %12s %12s %6s" % ("cache", "hits", "misses", "rate"))
        for cat, c in rows:
            lines.append(
                "  %-14s %12s %12s %6s" % (cat, f"{c['hits']:,}", f"{c['misses']:,}", c["hit_rate"])
            )

    ctx = context_via_daemon()
    stale = (ctx or {}).get("stale", [])
    if stale:
        lines.append("")
        lines.append("  changed on disk since the agent read them (%d):" % len(stale))
        for e in stale[:10]:
            lines.append("    " + e["path"])
    log = snapshot.get("log") or []
    if log:
        lines.append("")
        lines.append("  recent accesses:")
        for cat, path, hit, _tokens, ts in log[-10:]:
            lines.append(
                "    %6s  %-13s %-4s  %s"
                % (age_str(ts), cat, "hit" if hit else "miss", (path or "")[-60:])
            )

    try:
        money = money_today()
    except Exception:  # noqa: BLE001 — fail-soft plain rendering
        money = None
    for header, items in _operational_blocks(st, money):
        lines.append("")
        lines.append("  " + header)
        for text, _kind in items:
            lines.append("    " + text)
    return "\n".join(lines)


# ─── Curses UI ───────────────────────────────────────────────

VIEW_NAMES = ["context", "log", "trend", "stats", "help"]


def refresh_view_data(
    state: dict, snapshot_fn, log_fn, interval: float, force: bool = False
) -> None:
    """Fetch only what the visible view shows (the dashboard's refresh step).

    Every pass used to recompute everything (trend, log, context, money: ~2.3 s)
    whichever view was open, so each key waited for a full refresh. Now the saved
    view loads the summary + context tracker, stats the cache counters and the
    billed-money block, log the access tail, and trend (the slowest: ~1.4 s) is
    cached for ``TREND_TTL`` seconds. A view switch sets ``state["last"] = 0`` so
    the new view's data loads on the next pass. The timer restarts when the work
    ends. Runs on the dashboard's background thread (``run_curses``): daemon IPC
    alone can take ~0.5 s per call on a busy machine, which must never block keys.
    """
    now = time.time()
    if not force and now - state["last"] < interval:
        return
    view, period = state["view"], state["period"]
    if view in ("context", "stats"):
        state["snap"] = snapshot_fn(period)
        state["stats"] = state["snap"].get("stats") if isinstance(state["snap"], dict) else None
    if view == "context":
        state["ctx"] = context_via_daemon()
        state["blocked"] = blocked_reads_today()
    elif view == "stats":
        try:  # billed-truth block shown only in this view (usage CSV read)
            state["money"] = money_today()
        except Exception:  # noqa: BLE001 — money block must never break the TUI
            state["money"] = None
    elif view == "log":
        state["log"] = log_fn()
    elif view == "trend" and (force or now - state["trend_ts"] >= TREND_TTL):
        try:
            from toolrecall.trend import coverage, daily_trend, miss_classes, savings_trend

            state["trend"] = {
                "days": daily_trend(7),
                "mcp": daily_trend(7, "mcp_cache"),
                "classes": miss_classes(min_reads=10),
                "coverage": coverage(),
                "savings": savings_trend(7),
            }
        except Exception:  # noqa: BLE001 — trend must never break the dashboard
            state["trend"] = None
        state["trend_ts"] = time.time()
    # Restart the timer only if the user is still looking at what was just loaded;
    # a view/period switch made meanwhile keeps ``last == 0`` and loads next pass.
    if (state["view"], state["period"]) == (view, period):
        state["last"] = time.time()


def run_curses(scr, snapshot_fn, log_fn, interval: float, period: str = periods.DEFAULT) -> int:
    """Interactive loop. ``snapshot_fn(period)`` builds a snapshot. Returns exit code."""
    curses.curs_set(0)
    scr.nodelay(True)
    try:
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_GREEN, -1)
        curses.init_pair(2, curses.COLOR_RED, -1)
        curses.init_pair(3, curses.COLOR_YELLOW, -1)
        curses.init_pair(4, curses.COLOR_CYAN, -1)
    except curses.error:
        pass
    A_HIT = curses.color_pair(1)
    A_MISS = curses.color_pair(2)
    A_DIM = curses.color_pair(3)
    A_SEL = curses.color_pair(4) | curses.A_REVERSE
    A_BOLD = curses.A_BOLD

    state: dict[str, Any] = {
        "view": "context",
        "period": period,
        "sel": 0,
        "scroll": 0,
        "snap": None,
        "log": [],
        "ctx": None,
        "stats": None,
        "trend": None,
        "toast": "",
        "toast_ts": 0.0,
        "last": 0.0,
        "trend_ts": 0.0,
        "blocked": [],
        "force": False,
    }

    def toast(msg: str) -> None:
        state["toast"] = msg
        state["toast_ts"] = time.time()

    wake = threading.Event()
    stop = threading.Event()

    def refresher() -> None:
        """Background data loader: the UI thread only draws and reads keys."""
        while not stop.is_set():
            forced, state["force"] = bool(state["force"]), False
            try:
                refresh_view_data(state, snapshot_fn, log_fn, interval, force=forced)
            except Exception:  # noqa: BLE001 — a failed refresh must not kill the loader
                state["last"] = time.time()
            wake.wait(0.2)
            wake.clear()

    def request_refresh(force: bool = False) -> None:
        state["last"] = 0.0
        state["force"] = state["force"] or force
        wake.set()

    def put(y: int, s: str, attr=0) -> int:
        max_y, max_x = scr.getmaxyx()
        if y < 0 or y >= max_y:
            return y
        try:
            scr.addnstr(y, 0, s[: max_x - 1], max_x - 1, attr)
        except curses.error:
            pass
        return y + 1

    def draw() -> None:
        scr.erase()
        max_y, max_x = scr.getmaxyx()
        view = state["view"]
        snap = state["snap"] or {}
        st = snap.get("stats") or {}
        daemon = st.get("_daemon", False)

        # header: status line, then key hints on their own line (visibility)
        y = put(
            0,
            " toolrecall top  [%s]  period: %s  stats from: %s  pid %s%s  %ds"
            % (
                view,
                periods.PERIODS[state["period"]].label,
                "daemon" if daemon else "disk (daemon unreachable)",
                (state["snap"] and snap and health_header().get("pid")) or "-",
                "" if health_header().get("pid_alive") else " (dead)",
                interval,
            ),
            A_BOLD,
        )
        y = put(y, " 1 saved  2 log  3 trend  4 stats  5 help  p period  r refresh  q quit", A_DIM)
        y = put(y, "", 0)  # gap between chrome and view body

        # wrong-user warning: own db missing but another user's exists
        if view in ("stats", "trend") and not daemon and not any(c in st for c in CATEGORIES):
            db_path = snap.get("db", "?")
            other_db: str | None = None
            for cand in os.listdir("/home") if os.path.isdir("/home") else []:
                if cand == os.environ.get("USER", ""):
                    continue
                other_db = "/home/%s/.toolrecall/cache.db" % cand
                if os.path.exists(other_db):
                    y = put(
                        y,
                        "  ⚠ no cache data for user '%s' — but %s exists (another user's daemon state)"
                        % (os.environ.get("USER", "?"), other_db),
                        A_MISS,
                    )
                    y = put(
                        y,
                        "  daemon state is per-user: run as that user, e.g."
                        " sudo -u %s -i toolrecall top" % cand,
                        A_DIM,
                    )
                    y = put(y, "", 0)
                    break

        if view == "help":
            for line in HELP_TEXT:
                y = put(y, " " + line)
        elif view == "context":
            # ── VIEW 1: SAVED — the shared 24h summary (same lines as
            # `toolrecall status`; measured numbers only) ──
            _have = state["snap"]
            if _have is None or _have.get("period") != state["period"]:
                # data for this window is still loading in the background
                _have = {
                    "period": state["period"],
                    "stats": (_have or {}).get("stats"),
                    "agents": [],
                    "loading": True,
                }
            for _i, _line in enumerate(summary_for(_have)):
                _attr = A_BOLD if (_line and not _line.startswith(" ")) else 0
                if _i == 0:
                    _attr = A_BOLD if daemon_running() else A_MISS
                y = put(y, " " + _line, _attr)
            # Blocked reads: security-gate refusals — also wire-verified
            # never-sent (content never reached the LLM).
            sec_events = st.get("security_events") if isinstance(st, dict) else None
            sec: dict = sec_events if isinstance(sec_events, dict) else {}
            sec_in_win = int(sec.get("in_window") or 0)
            blocked = state.get("blocked") or []
            if sec_in_win > 0:
                by_rule = sec.get("by_rule") or {}
                rules = ", ".join(
                    f"{r}: {int(c)}"
                    for r, c in sorted(by_rule.items(), key=lambda kv: (-int(kv[1]), str(kv[0])))[
                        :4
                    ]
                    if int(c) > 0
                )
                y = put(y + 1, "", 0)  # section gap
                hdr = (
                    "  security gate (refused, never sent to the model): %d in window" % sec_in_win
                )
                if rules:
                    hdr += " (%s)" % rules
                y = put(y, hdr, A_BOLD)
                targets = sec.get("recent_targets") or []
                if targets:
                    for t in targets[:4]:
                        y = put(
                            y,
                            "    %4dx  [%s] %s"
                            % (
                                int(t.get("count") or 1),
                                str(t.get("rule") or ""),
                                str(t.get("target") or "")[: max(24, max_x - 24)],
                            ),
                            A_DIM,
                        )
                elif blocked:
                    for b in blocked[:4]:
                        y = put(
                            y,
                            "    %4dx  %s" % (b["count"], b["path"][: max(24, max_x - 12)]),
                            A_DIM,
                        )
            elif blocked:
                n_blocked = sum(b["count"] for b in blocked)
                y = put(y + 1, "", 0)  # section gap
                y = put(
                    y,
                    "  blocked reads (refused, never sent to the model): %d on %d paths"
                    % (n_blocked, len(blocked)),
                    A_BOLD,
                )
                for b in blocked[:4]:
                    y = put(
                        y,
                        "    %4dx  %s" % (b["count"], b["path"][: max(24, max_x - 12)]),
                        A_DIM,
                    )
            # ── VIEW 1 (cont.): context tracker hygiene — stale + clean ──
            ctx = state["ctx"]
            if max_y - y > 4:
                y = put(y + 1, "", 0)  # section gap
                y = put(
                    y,
                    " context tracker (requires the daemon — state lives in daemon memory):",
                    A_BOLD,
                )
                if ctx is None:
                    y = put(y + 1, "  daemon unreachable — context data unavailable", A_DIM)
                    y = put(y + 1, "  start it:  toolrecall daemon start", A_DIM)
                else:
                    y = put(
                        y,
                        "  checkpoint %s   dirty %d   clean %d   total read %d"
                        % (
                            ctx.get("checkpoint", "-"),
                            ctx.get("total_dirty", 0),
                            ctx.get("total_clean", 0),
                            ctx.get("total_read", 0),
                        ),
                    )
                    stale = ctx.get("stale", [])
                    y = put(y + 1, "", 0)  # section gap
                    y = put(
                        y,
                        "  changed on disk since the agent read them (its copy is out of date): %d"
                        % len(stale),
                        A_BOLD if stale else 0,
                    )
                    body_h = max(1, max_y - y - 2)
                    state["scroll"] = max(0, min(state["scroll"], max(0, len(stale) - body_h)))
                    state["sel"] = max(0, min(state["sel"], max(0, len(stale) - 1)))
                    for i, e in enumerate(stale[state["scroll"] : state["scroll"] + body_h]):
                        idx = state["scroll"] + i
                        line = "  %s %s"
                        args = (">" if idx == state["sel"] else " ", e["path"])
                        y = put(
                            y,
                            line % args,
                            A_SEL if idx == state["sel"] else 0,
                        )
                    if stale:
                        y = put(
                            y + 1,
                            "  enter: refresh selected   c: set checkpoint",
                            A_DIM,
                        )
                    clean_paths = ctx.get("clean") or []
                    if clean_paths and max_y - y > 4:
                        avail = max_y - y - 2
                        shown = clean_paths[: max(1, avail)]
                        y = put(y + 1, "", 0)  # section gap
                        y = put(
                            y,
                            "  clean files (safe to drop; %d of %d shown):"
                            % (len(shown), len(clean_paths)),
                            A_BOLD,
                        )
                        for p in shown:
                            y = put(y, "    " + p, A_DIM)
        elif view == "stats":
            # ── VIEW 4: per-cache IO stats (tech view) ──
            narrow = max_x < 88
            if narrow:
                # phone/narrow SSH: drop the last-act column (low value)
                y = put(
                    y,
                    " %-14s %8s %8s %6s %10s" % ("cache [IO]", "hits", "miss", "rate", "IO saved"),
                    A_BOLD,
                )
            else:
                y = put(
                    y,
                    " %-14s %9s %9s %7s %12s %10s"
                    % ("cache [IO]", "hits", "misses", "rate", "IO saved", "last-act"),
                    A_BOLD,
                )
            if not any(cat in st for cat in CATEGORIES):
                db_path = snap.get("db", "?")
                # multi-user scan: any OTHER user's ~/.toolrecall/cache.db
                other_db = None
                home_root = "/home"
                if os.path.isdir(home_root):
                    for cand in sorted(os.listdir(home_root)):
                        if cand == os.environ.get("USER", ""):
                            continue
                        cand_db = os.path.join(home_root, cand, ".toolrecall", "cache.db")
                        if os.path.exists(cand_db):
                            other_db = cand_db
                            other_user = cand
                            break
                if not os.path.exists(db_path) and other_db:
                    # Classic multi-user box: the daemon runs as another user
                    # (its state is private to that user), we run as someone
                    # else. Say so instead of a bare 'no data'.
                    y = put(
                        y + 1,
                        "  no cache data for user '%s' — but %s exists (owned by another user)"
                        % (os.environ.get("USER", "?"), other_db),
                        A_MISS,
                    )
                    y = put(
                        y + 1,
                        "  (daemon state is per-user; view it as that user:"
                        " sudo -u %s -i toolrecall top, or copy the db)" % other_user,
                        A_DIM,
                    )
                elif not os.path.exists(db_path):
                    y = put(
                        y + 1,
                        "  no cache data on this machine: %s does not exist" % db_path,
                        A_MISS,
                    )
                    y = put(
                        y + 1,
                        "  (the dashboard shows the machine it runs on — run it where the daemon lives)",
                        A_DIM,
                    )
                else:
                    y = put(
                        y + 1,
                        "  no cache data — daemon down AND db unreadable: %s" % db_path,
                        A_MISS,
                    )
                    y = put(
                        y + 1,
                        "  (check TOOLRECALL_CACHE_DB / start the daemon: toolrecall daemon start)",
                        A_DIM,
                    )
            for cat in CATEGORIES:
                c = st.get(cat)
                if not c:
                    continue
                attr = A_DIM if (c["hits"] + c["misses"]) == 0 else 0
                if narrow:
                    y = put(
                        y,
                        " %-14s %8s %8s %6s %10s"
                        % (
                            cat,
                            f"{c['hits']:,}",
                            f"{c['misses']:,}",
                            c["hit_rate"],
                            human_tokens(c["tokens_served_from_cache"]),
                        ),
                        attr,
                    )
                else:
                    y = put(
                        y,
                        " %-14s %9s %9s %7s %12s %10s"
                        % (
                            cat,
                            f"{c['hits']:,}",
                            f"{c['misses']:,}",
                            c["hit_rate"],
                            human_tokens(c["tokens_served_from_cache"]),
                            age_str(c.get("updated_at", 0)),
                        ),
                        attr,
                    )
            # ── MONEY reconciliation (usage CSV — billed truth) ──
            money = state.get("money")
            if money:
                y = put(y + 1, "", 0)  # section gap
                y = put(y, " money [billed via proxy, today]:", A_BOLD)
                y = put(
                    y,
                    "  requests %d   billed-prompt %s"
                    % (money["requests"], human_tokens(money["prompt"])),
                )
                y = put(
                    y,
                    "  completions %s   replays %d"
                    % (human_tokens(money["completion"]), money["replays"]),
                )
                if money["median"] and money["median"] > 100_000:
                    y = put(
                        y,
                        "  median request %s tok — cost dominated by re-sent history"
                        % human_tokens(money["median"]),
                        A_MISS,
                    )
                    y = put(
                        y,
                        "  → run the checkpoint flow (view 4, press c) to cut history re-billing",
                        A_DIM,
                    )
            else:
                y = put(y + 1, "", 0)  # section gap
                y = put(y, " money [billed]: no proxy traffic captured today", A_DIM)
            for header, items in _operational_blocks(st, money):
                if max_y - y <= 2:
                    break
                y = put(y + 1, "", 0)  # section gap
                y = put(y, " " + header, A_BOLD)
                for text, kind in items:
                    if max_y - y <= 1:
                        break
                    item_attr = A_MISS if kind == "err" else (A_DIM if kind == "dim" else 0)
                    y = put(y, "  " + text, item_attr)
        elif view == "log":
            rows = state["log"]
            body_h = max(1, max_y - y - 2)
            state["scroll"] = max(0, min(state["scroll"], max(0, len(rows) - body_h)))
            y = put(y, " recent access log (%d rows, scroll up/down):" % len(rows), A_BOLD)
            for row in rows[state["scroll"] : state["scroll"] + body_h]:
                cat, path, hit, tokens, ts = row
                y = put(
                    y,
                    "  %5s  %-13s %-4s %6s  %s"
                    % (
                        age_str(ts),
                        cat,
                        "HIT" if hit else "MISS",
                        human_tokens(tokens) if tokens else "-",
                        path,
                    ),
                    A_HIT if hit else A_MISS,
                )
        elif view == "trend":
            t = state.get("trend")
            y = put(y, " daily savings trend (7d, from the usage log):", A_BOLD)
            if not t and not state["trend_ts"]:
                y = put(y + 1, "  Loading … (first load takes a few seconds)", A_DIM)
            elif not t:
                y = put(y + 1, "  trend data unavailable (db unreadable?)", A_DIM)
            else:
                # ── LLM savings (append-only usage CSV: real history) ──
                y = put(y + 1, "", 0)  # section gap
                y = put(
                    y,
                    "  date          calls          sent      not sent   dedup  replay     cost",
                    A_DIM,
                )
                for s in t.get("savings") or []:
                    live = bool(s.get("partial"))
                    dp = s.get("dedup_pct")
                    rp = s.get("replay_pct")
                    # A live day or a 3-call day cannot carry a share; the
                    # numbers are withheld rather than shown as a claim.
                    if live or s["calls"] < SHARE_MIN_CALLS:
                        d_cell = r_cell = "  -"
                    else:
                        d_cell = "%4.1f%%" % dp if dp is not None else "    -"
                        r_cell = "%4.1f%%" % rp if rp is not None else "    -"
                    y = put(
                        y,
                        "  %s  %6s  %12s  %12s   %s   %s  $%6.2f%s"
                        % (
                            s["date"],
                            f"{s['calls']:,}",
                            f"{s['sent']:,}",
                            f"{s['not_sent']:,}",
                            d_cell,
                            r_cell,
                            s["cost_usd"],
                            " *" if live else "",
                        ),
                        A_HIT if not live and (dp or 0) >= 1.0 else 0,
                    )
                if not (t.get("savings") or []):
                    y = put(
                        y,
                        "  no model calls logged yet — this fills in as your agent works",
                        A_DIM,
                    )
                y = put(y + 1, "", 0)  # section gap

                # ── Disk I/O hit rate (rolling 50k access_log window) ──
                cov = t["coverage"]
                y = put(
                    y,
                    "  disk reads served from cache (I/O, not tokens):",
                    A_BOLD,
                )
                y = put(
                    y,
                    "  coverage: %s → %s  (%d/%d entries)"
                    % (cov["oldest"], cov["newest"], cov["window_entries"], cov["window_max"]),
                    A_DIM,
                )
                if cov.get("infra_entries"):
                    y = put(
                        y,
                        "  (%s agent-infrastructure reads excluded — never sent to a model)"
                        % f"{cov['infra_entries']:,}",
                        A_DIM,
                    )
                y = put(y + 1, "  date        reads   hits  misses  hit%")
                for d in t["days"]:
                    hp = "-" if d["hit_pct"] is None else "%5.1f" % d["hit_pct"]
                    # crude bar: one ▄ per ~5% — instant visual anchor
                    bar = "▄" * int((d["hit_pct"] or 0) / 5)
                    y = put(
                        y,
                        "  %s  %6d  %6d  %6d  %s  %s"
                        % (d["date"], d["reads"], d["hits"], d["misses"], hp, bar),
                        A_HIT
                        if (d["hit_pct"] or 0) >= 70
                        else (A_MISS if (d["hit_pct"] or 0) < 50 else 0),
                    )
                # ── MCP replays (mcp_cache) ────────────────────────────────
                # Its own section on purpose: these replay MCP server responses
                # (synthetic mcp:<server>/<tool> paths), they are not disk
                # reads, and their saving is I/O only — the body still reaches
                # the model, so folding them into the file table above would
                # claim a token saving that does not exist.
                mcp_days = t.get("mcp") or []
                if mcp_days:
                    y = put(y + 1, "", 0)  # section gap
                    y = put(y, "  MCP server replays (I/O, not tokens):", A_BOLD)
                    y = put(y, "  date       replays   hits   hit%", A_DIM)
                    for d in mcp_days:
                        hp = "-" if d["hit_pct"] is None else "%5.1f" % d["hit_pct"]
                        y = put(
                            y,
                            "  %s  %7d  %6d  %s" % (d["date"], d["reads"], d["hits"], hp),
                            A_HIT if (d["hit_pct"] or 0) >= 70 else 0,
                        )
                classes = t["classes"]
                if classes:
                    y = put(y + 1, "", 0)  # section gap
                    y = put(y, "  worst hit-rate classes (min 10 reads):", A_BOLD)
                    for c in classes:
                        # path_class can exceed 42 chars — truncate to tail so
                        # numeric columns stay aligned on narrow terminals.
                        cls = c["path_class"]
                        if len(cls) > 42:
                            cls = "…" + cls[-41:]
                        y = put(
                            y,
                            "  %-42s %6d  %5s%%  %5s"
                            % (cls, c["reads"], c["share_pct"], c["hit_pct"]),
                            A_MISS if (c["hit_pct"] or 100) < 50 else A_DIM,
                        )

        # footer: toast or hint
        msg = state["toast"] if time.time() - state["toast_ts"] < 4 else ""
        if not msg:
            msg = {
                "context": "view: saved (last 24h, measured) — press 4 for cache counters, 5 for help",
                "stats": "view: per-cache IO stats (tech)",
                "log": "view: access log (up/down scroll)",
                "trend": "view: daily hit-rate trend",
                "help": "view: help",
            }.get(view, "")
        put(max_y - 1, " " + msg, A_DIM)
        scr.refresh()

    loader = threading.Thread(target=refresher, name="top-refresh", daemon=True)
    loader.start()
    try:
        while True:
            draw()

            try:
                key = scr.getch()
            except curses.error:
                key = -1
            if key == 27:
                # ESC starts an escape sequence (arrow keys etc.). Peek: if no
                # follow-up byte arrives within 40ms, treat lone ESC as quit.
                scr.timeout(40)
                try:
                    k2 = scr.getch()
                except curses.error:
                    k2 = -1
                scr.nodelay(True)
                if k2 == -1:
                    return 0  # lone ESC → quit
                if k2 in (ord("["), ord("O")):
                    try:
                        k3 = scr.getch()  # final byte: A/B/C/D
                    except curses.error:
                        k3 = -1
                    if k3 == ord("A"):
                        key = curses.KEY_UP
                    elif k3 == ord("B"):
                        key = curses.KEY_DOWN
                    elif k3 == ord("C"):
                        key = curses.KEY_RIGHT
                    elif k3 == ord("D"):
                        key = curses.KEY_LEFT
                    else:
                        key = -1
                else:
                    key = -1
            if key == ord("q"):
                return 0
            elif key in (ord("1"), ord("2"), ord("3"), ord("4"), ord("5")):
                state["view"] = VIEW_NAMES[key - ord("1")]
                state["sel"] = 0
                state["scroll"] = 0
                request_refresh()  # load the new view's data in the background
            elif key == 9:  # tab
                i = VIEW_NAMES.index(state["view"])
                state["view"] = VIEW_NAMES[(i + 1) % len(VIEW_NAMES)]
                state["sel"] = 0
                state["scroll"] = 0
                request_refresh()
            elif key in (curses.KEY_DOWN, ord("j")):
                state["sel"] += 1
                state["scroll"] += 1 if state["sel"] > state["scroll"] else 0
            elif key in (curses.KEY_UP, ord("k")):
                state["sel"] = max(0, state["sel"] - 1)
                state["scroll"] = max(0, min(state["scroll"], state["sel"]))
            elif key == curses.KEY_PPAGE:
                state["scroll"] = max(0, state["scroll"] - 10)
            elif key == curses.KEY_NPAGE:
                state["scroll"] += 10
            elif key == ord("p"):
                state["period"] = periods.next_period(state["period"])
                state["scroll"] = 0
                toast("period: " + periods.PERIODS[state["period"]].label)
                # The loader thread recomputes the summary; until it lands, the view
                # shows "Loading ..." for the new window. The key itself is instant.
                request_refresh()
            elif key in (ord("r"), curses.KEY_REFRESH):
                request_refresh(force=True)
            elif key == ord("c") and state["view"] == "context":
                ok, msg = action_set_checkpoint()
                toast(("OK: " if ok else "ERR: ") + msg)
            elif key in (10, 13, curses.KEY_ENTER) and state["view"] == "context":
                ctx = state["ctx"] or {}
                stale = ctx.get("stale", [])
                if stale and 0 <= state["sel"] < len(stale):
                    path = stale[state["sel"]]["path"]
                    ok, msg = action_refresh_file(path)
                    toast(("OK: " if ok else "ERR: ") + msg)
                    request_refresh(force=True)
                else:
                    toast("no stale file selected")
            time.sleep(0.1)  # drawing is cheap now; keys are read ten times a second
    finally:
        stop.set()
        wake.set()


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(prog="toolrecall top", description=__doc__)
    ap.add_argument("--interval", type=float, default=2.0, help="refresh seconds")
    ap.add_argument("--db", default=None, help="cache.db path override")
    ap.add_argument("--once", action="store_true", help="one snapshot, no curses")
    ap.add_argument(
        "--period",
        default=periods.DEFAULT,
        help="window for the summary: day (default), week, month, total (key p cycles)",
    )
    for flag in periods.SHORTCUT_FLAGS:
        ap.add_argument(
            flag, dest="shortcut", action="store_const", const=flag[2:], help=argparse.SUPPRESS
        )
    args = ap.parse_args(argv)
    chosen = periods.resolve(args.shortcut or args.period)
    if chosen is None:
        ap.error("unknown period %r (use: %s)" % (args.period, ", ".join(periods.ORDER)))

    db = resolve_db(args.db)
    snapshot = lambda period=chosen.key: snapshot_factory(db, period)  # noqa: E731
    log_fn = lambda: access_rows(db)  # noqa: E731

    if args.once or not sys.stdout.isatty():
        snap = snapshot_factory(db, chosen.key, block=True)
        snap["db"] = db
        print(render_plain(snap))
        return 0

    try:
        return curses.wrapper(run_curses, snapshot, log_fn, args.interval, chosen.key)
    except KeyboardInterrupt:
        # Ctrl+C: terminal already restored by curses.wrapper's finally.
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
