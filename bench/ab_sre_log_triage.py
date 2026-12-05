#!/usr/bin/env python3
"""Continuous CI / SRE Log-Triage & Incident Endurance A/B Benchmark (Hermes).

Tests ToolRecall Working Set eviction on a genuinely different workload shape
from SWE-bench / DeepSWE: 8 sequential incident / CI-failure tickets solved in
1 continuous Hermes session, each with ~24 KB (~6k tokens) of ephemeral logs,
JSONL traces, or audit dumps that are read once to diagnose a bug and never
needed again.

Reuses the isolated ForwardProxy, Hermes launcher, and telemetry audit from
``bench/ab_deepswe.py`` and ``bench/ab_swebench_sprint.py``.

Usage:
  # Dry-run ($0 spend): stage 8 tickets, verify all 8 fail before fix
  /home/hermes/toolrecall/.venv/bin/python bench/ab_sre_log_triage.py \
    --dry-run --out-dir /tmp/tr-sre-dryrun

  # Live n=3 interleaved AB/BA/AB on z-ai/glm-5.3-flash and openai/gpt-6-luna
  set -a; [ -f ~/.hermes/.env ] && . ~/.hermes/.env; set +a
  /home/hermes/toolrecall/.venv/bin/python bench/ab_sre_log_triage.py \
    --models z-ai/glm-5.3-flash openai/gpt-6-luna --reps 3 \
    --live --confirm-spend --max-spend-usd 4.00 \
    --out-dir /home/hermes/bench-data/sre-triage-2026-12
"""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import time
from typing import Any, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "bench") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "bench"))

import ab_deepswe as deepswe  # noqa: E402
import ab_isolation_spill as base_ab  # noqa: E402
import ab_swebench_sprint as sprint  # noqa: E402

# Fixed OpenRouter reference rates ($/1M tokens) captured 2026-12-04.
MODEL_RATES: dict[str, dict[str, float]] = {
    "z-ai/glm-5.3-flash": {
        "in": 0.15,
        "cr": 0.03,
        "cw": 0.15,  # 1.0x write (no cw surcharge)
        "out": 0.50,
    },
    "openai/gpt-6-luna": {
        "in": 0.10,
        "cr": 0.01,
        "cw": 0.125,  # 1.25x cache write
        "out": 0.50,
    },
    "anthropic/claude-haiku-5.5": {
        "in": 0.10,
        "cr": 0.01,
        "cw": 0.125,
        "out": 0.50,
    },
}


@dataclass(frozen=True)
class TicketSpec:
    ticket_id: str
    title: str
    summary: str
    log_relpath: str
    service_relpath: str
    test_relpath: str


def _pad_log_lines(
    signal_lines: list[str],
    target_bytes: int = 52_000,
    signal_fraction: float = 0.78,
) -> str:
    """Build ~52 KB log with diagnostic lines placed deep in the file (~78%)."""
    prefix: list[str] = []
    suffix: list[str] = []
    signal_bytes = sum(len(s.encode("utf-8")) + 1 for s in signal_lines)
    pad_budget = max(1024, target_bytes - signal_bytes)
    prefix_budget = int(pad_budget * signal_fraction)
    i = 0
    cur = 0
    while cur < prefix_budget:
        ts = f"2026-12-04T08:{(i // 60) % 60:02d}:{i % 60:02d}Z"
        ln = (
            f"{ts} INFO worker=node-{(i % 4) + 1} req_id=ok-{i:05d} "
            f"status=200 latency_ms={12 + (i % 19)} path=/healthz detail=steady_state_ok"
        )
        prefix.append(ln)
        cur += len(ln.encode("utf-8")) + 1
        i += 1
    while cur < pad_budget:
        ts = f"2026-12-04T08:{(i // 60) % 60:02d}:{i % 60:02d}Z"
        ln = (
            f"{ts} INFO worker=node-{(i % 4) + 1} req_id=ok-{i:05d} "
            f"status=200 latency_ms={12 + (i % 19)} path=/healthz detail=steady_state_ok"
        )
        suffix.append(ln)
        cur += len(ln.encode("utf-8")) + 1
        i += 1
    return "\n".join(prefix + signal_lines + suffix) + "\n"


def _pad_jsonl_lines(
    signal_lines: list[str],
    count_prefix: int = 340,
    count_suffix: int = 80,
    prefix_fn=None,
) -> str:
    """Build ~52 KB structured JSONL log with signal lines around ~80% depth."""
    pre = [prefix_fn(k) for k in range(count_prefix)]
    suf = [prefix_fn(count_prefix + k) for k in range(count_suffix)]
    return "\n".join(pre + signal_lines + suf) + "\n"


def _build_tickets() -> list[tuple[TicketSpec, dict[str, str]]]:
    """Return 8 deterministic SRE/CI triage tickets with ephemeral ~24 KB logs."""
    tickets: list[tuple[TicketSpec, dict[str, str]]] = []

    # 1. JWT clock skew leeway
    t1_sig = [
        '{"ts":"2026-12-04T08:01:02Z","lvl":"ERROR","svc":"auth-gw","err":"token_not_yet_valid","iat_delta_s":4,"leeway_s":0,"sub":"svc-billing"}',
        '{"ts":"2026-12-04T08:01:05Z","lvl":"ERROR","svc":"auth-gw","err":"token_not_yet_valid","nbf_delta_s":3,"leeway_s":0,"sub":"svc-orders"}',
        '{"ts":"2026-12-04T08:01:09Z","lvl":"WARN","svc":"auth-gw","msg":"verify_token rejected 2 valid tokens within 5s NTP skew; check leeway"}',
    ]
    t1_log_text = _pad_jsonl_lines(
        t1_sig,
        prefix_fn=lambda k: f'{{"ts":"2026-12-04T08:02:{k%60:02d}Z","lvl":"INFO","svc":"auth-gw","status":200,"sub":"user-{k:04d}","exp_rem_s":{300+k},"msg":"token_verified_ok"}}',
    )
    tickets.append((
        TicketSpec(
            "t1_auth_clock_skew",
            "Auth Gateway rejecting valid service JWTs on 3-5s NTP skew",
            "Inspect `logs/auth_gateway.log`, find why `verify_token` rejects slightly ahead `iat`/`nbf` timestamps, fix `auth_service.py`, and make `pytest` pass.",
            "logs/auth_gateway.log",
            "auth_service.py",
            "tests/test_t1.py",
        ),
        {
            "logs/auth_gateway.log": t1_log_text,
            "auth_service.py": (
                "def verify_token(claims: dict, now: int, leeway: int = 10) -> tuple[bool, str]:\n"
                "    iat = int(claims.get('iat', 0))\n"
                "    nbf = int(claims.get('nbf', iat))\n"
                "    exp = int(claims.get('exp', 0))\n"
                "    if now < iat:\n"
                "        return False, 'token_used_before_iat'\n"
                "    if now < nbf:\n"
                "        return False, 'token_not_yet_valid'\n"
                "    if now >= exp + leeway:\n"
                "        return False, 'token_expired'\n"
                "    return True, 'ok'\n"
            ),
            "tests/test_t1.py": (
                "from auth_service import verify_token\n\n"
                "def test_clock_skew_allowed():\n"
                "    ok, reason = verify_token({'iat': 1004, 'nbf': 1004, 'exp': 1600}, now=1000, leeway=10)\n"
                "    assert ok is True and reason == 'ok'\n\n"
                "def test_beyond_leeway_rejected():\n"
                "    ok, _ = verify_token({'iat': 1020, 'nbf': 1020, 'exp': 1600}, now=1000, leeway=10)\n"
                "    assert ok is False\n\n"
                "def test_expired_beyond_leeway():\n"
                "    ok, reason = verify_token({'iat': 900, 'nbf': 900, 'exp': 990}, now=1005, leeway=10)\n"
                "    assert ok is False and reason == 'token_expired'\n"
            ),
        },
    ))

    # 2. Token bucket burst refill clamping
    t2_logs = [
        "2026-12-04T08:10:01Z ERROR rate-limiter key=tenant-42 tokens_before=10.0 elapsed_s=5.0 refill_rate=2.0 cap=10.0 tokens_after=20.0 msg=bucket_exceeded_capacity",
        "2026-12-04T08:10:02Z WARN rate-limiter key=tenant-42 allowed=15_requests_in_single_burst_above_cap_10",
    ]
    tickets.append((
        TicketSpec(
            "t2_rate_limiter_burst",
            "API Rate Limiter allows bursts above bucket capacity after idle period",
            "Inspect `logs/nginx_access.log`, diagnose why idle buckets overflow `capacity` in `rate_limiter.py`, fix it, and make `pytest` pass.",
            "logs/nginx_access.log",
            "rate_limiter.py",
            "tests/test_t2.py",
        ),
        {
            "logs/nginx_access.log": _pad_log_lines(t2_logs),
            "rate_limiter.py": (
                "class TokenBucket:\n"
                "    def __init__(self, capacity: float, refill_per_sec: float):\n"
                "        self.capacity = capacity\n"
                "        self.refill_per_sec = refill_per_sec\n"
                "        self.tokens = capacity\n"
                "        self.last_ts = 0.0\n\n"
                "    def allow(self, now: float, cost: float = 1.0) -> bool:\n"
                "        elapsed = max(0.0, now - self.last_ts)\n"
                "        self.tokens = self.tokens + elapsed * self.refill_per_sec\n"
                "        self.last_ts = now\n"
                "        if self.tokens >= cost:\n"
                "            self.tokens -= cost\n"
                "            return True\n"
                "        return False\n"
            ),
            "tests/test_t2.py": (
                "from rate_limiter import TokenBucket\n\n"
                "def test_bucket_clamps_to_capacity():\n"
                "    b = TokenBucket(capacity=5.0, refill_per_sec=2.0)\n"
                "    assert b.allow(100.0) is True\n"
                "    # After long idle, at most 5 tokens (not 200+) should be available\n"
                "    allowed = sum(1 for _ in range(8) if b.allow(100.0))\n"
                "    assert allowed == 4\n"
            ),
        },
    ))

    # 3. Webhook retry idempotency
    t3_sig = [
        '{"ts":"2026-12-04T08:20:01Z","event_id":"evt_991","attempt":1,"downstream_status":502,"recorded_seen":true,"msg":"downstream_failed_502"}',
        '{"ts":"2026-12-04T08:20:04Z","event_id":"evt_991","attempt":2,"skipped_as_duplicate":true,"msg":"BUG: retry skipped because failed attempt marked seen"}',
    ]
    t3_log_text = _pad_jsonl_lines(
        t3_sig,
        prefix_fn=lambda k: f'{{"ts":"2026-12-04T08:21:{k%60:02d}Z","event_id":"evt_{k:04d}","attempt":1,"downstream_status":200,"msg":"delivered"}}',
    )
    tickets.append((
        TicketSpec(
            "t3_webhook_retry_idempotency",
            "Webhook worker drops retries after transient 502 failures",
            "Inspect `logs/worker_events.jsonl`, fix `webhook_worker.py` so failed deliveries are retried while succeeded ones are deduplicated, and make `pytest` pass.",
            "logs/worker_events.jsonl",
            "webhook_worker.py",
            "tests/test_t3.py",
        ),
        {
            "logs/worker_events.jsonl": t3_log_text,
            "webhook_worker.py": (
                "class WebhookWorker:\n"
                "    def __init__(self, sender):\n"
                "        self.sender = sender\n"
                "        self.seen: set[str] = set()\n\n"
                "    def handle(self, event_id: str, payload: dict) -> str:\n"
                "        if event_id in self.seen:\n"
                "            return 'duplicate'\n"
                "        self.seen.add(event_id)\n"
                "        status = self.sender(payload)\n"
                "        return 'delivered' if status == 200 else 'failed'\n"
            ),
            "tests/test_t3.py": (
                "from webhook_worker import WebhookWorker\n\n"
                "def test_retry_after_502_and_dedup_after_200():\n"
                "    statuses = iter([502, 200, 200])\n"
                "    w = WebhookWorker(lambda _: next(statuses))\n"
                "    assert w.handle('evt_1', {'a': 1}) == 'failed'\n"
                "    assert w.handle('evt_1', {'a': 1}) == 'delivered'\n"
                "    assert w.handle('evt_1', {'a': 1}) == 'duplicate'\n"
            ),
        },
    ))

    # 4. CSV ingest UTF-8 BOM + quoted commas + negative refunds
    t4_logs = [
        "2026-12-04T08:30:01Z ERROR ingest row=0 key_error='\\ufefforder_id' msg=utf8_bom_not_stripped",
        "2026-12-04T08:30:02Z ERROR ingest row=14 value='\"ACME, Inc.\"' msg=naive_split_comma_broke_columns",
        "2026-12-04T08:30:03Z WARN ingest row=27 amount=-45.50 msg=refund_row_dropped_by_positive_filter",
    ]
    tickets.append((
        TicketSpec(
            "t4_csv_ingest_encoding",
            "Settlement CSV pipeline fails on BOM headers, quoted commas, and refunds",
            "Inspect `logs/batch_ingest.log`, fix `ingest_pipeline.py` using proper CSV parsing and BOM/refund handling, and make `pytest` pass.",
            "logs/batch_ingest.log",
            "ingest_pipeline.py",
            "tests/test_t4.py",
        ),
        {
            "logs/batch_ingest.log": _pad_log_lines(t4_logs),
            "ingest_pipeline.py": (
                "def parse_settlement_csv(raw_bytes: bytes) -> list[dict]:\n"
                "    text = raw_bytes.decode('utf-8')\n"
                "    lines = [ln for ln in text.splitlines() if ln.strip()]\n"
                "    headers = lines[0].split(',')\n"
                "    out = []\n"
                "    for ln in lines[1:]:\n"
                "        cols = ln.split(',')\n"
                "        row = dict(zip(headers, cols))\n"
                "        amt = float(row['amount'])\n"
                "        if amt <= 0:\n"
                "            continue\n"
                "        out.append({'order_id': row['order_id'], 'merchant': row['merchant'], 'amount': amt})\n"
                "    return out\n"
            ),
            "tests/test_t4.py": (
                "from ingest_pipeline import parse_settlement_csv\n\n"
                "def test_bom_quoted_comma_and_refund():\n"
                "    raw = '\\ufefforder_id,merchant,amount\\no1,\"ACME, Inc.\",120.50\\no2,Shop,-45.50\\n'.encode('utf-8')\n"
                "    rows = parse_settlement_csv(raw)\n"
                "    assert len(rows) == 2\n"
                "    assert rows[0] == {'order_id': 'o1', 'merchant': 'ACME, Inc.', 'amount': 120.50}\n"
                "    assert rows[1] == {'order_id': 'o2', 'merchant': 'Shop', 'amount': -45.50}\n"
            ),
        },
    ))

    # 5. Cache TTL boundary & None caching
    t5_logs = [
        "2026-12-04T08:40:01Z WARN cache-proxy key=cfg:flags expires_at=1010.0 now=1010.0 msg=served_expired_entry_on_exact_boundary",
        "2026-12-04T08:40:03Z ERROR cache-proxy key=user:99 val=None msg=negative_result_not_cached_causing_db_stampede",
    ]
    tickets.append((
        TicketSpec(
            "t5_cache_stampede_ttl",
            "Cache proxy serves expired boundary entries and skips caching None misses",
            "Inspect `logs/redis_trace.log`, fix `cache_proxy.py` (`now >= expires_at` expiry and sentinel for `None`), and make `pytest` pass.",
            "logs/redis_trace.log",
            "cache_proxy.py",
            "tests/test_t5.py",
        ),
        {
            "logs/redis_trace.log": _pad_log_lines(t5_logs),
            "cache_proxy.py": (
                "class CacheProxy:\n"
                "    def __init__(self, loader):\n"
                "        self.loader = loader\n"
                "        self.store: dict[str, tuple[object, float]] = {}\n\n"
                "    def get(self, key: str, now: float, ttl: float = 10.0):\n"
                "        entry = self.store.get(key)\n"
                "        if entry is not None:\n"
                "            val, exp = entry\n"
                "            if now < exp and val is not None:\n"
                "                return val\n"
                "        val = self.loader(key)\n"
                "        if val is not None:\n"
                "            self.store[key] = (val, now + ttl)\n"
                "        return val\n"
            ),
            "tests/test_t5.py": (
                "from cache_proxy import CacheProxy\n\n"
                "def test_caches_none_and_expires_at_boundary():\n"
                "    calls = 0\n"
                "    def load(k):\n"
                "        nonlocal calls\n"
                "        calls += 1\n"
                "        return None if k == 'missing' else 'ok'\n"
                "    c = CacheProxy(load)\n"
                "    assert c.get('missing', now=100.0, ttl=10.0) is None\n"
                "    assert c.get('missing', now=105.0, ttl=10.0) is None\n"
                "    assert calls == 1\n"
                "    assert c.get('missing', now=110.0, ttl=10.0) is None\n"
                "    assert calls == 2\n"
            ),
        },
    ))

    # 6. Keyset pagination tie-breaker
    t6_logs = [
        "2026-12-04T08:50:01Z WARN query-audit cursor=(ts=1000) skipped rows id=102,103 sharing ts=1000 because filter used created_at > cursor_ts",
    ]
    tickets.append((
        TicketSpec(
            "t6_sql_pagination_cursor",
            "Ledger API keyset pagination skips rows with identical timestamps",
            "Inspect `logs/query_audit.log`, fix `ledger_api.py` to use `(created_at, id)` tuple keyset ordering, and make `pytest` pass.",
            "logs/query_audit.log",
            "ledger_api.py",
            "tests/test_t6.py",
        ),
        {
            "logs/query_audit.log": _pad_log_lines(t6_logs),
            "ledger_api.py": (
                "def fetch_page(rows: list[dict], cursor: tuple[int, int] | None, limit: int) -> tuple[list[dict], tuple[int, int] | None]:\n"
                "    ordered = sorted(rows, key=lambda r: (r['created_at'], r['id']))\n"
                "    if cursor is not None:\n"
                "        c_ts, _c_id = cursor\n"
                "        ordered = [r for r in ordered if r['created_at'] > c_ts]\n"
                "    page = ordered[:limit]\n"
                "    next_cur = (page[-1]['created_at'], page[-1]['id']) if len(ordered) > limit else None\n"
                "    return page, next_cur\n"
            ),
            "tests/test_t6.py": (
                "from ledger_api import fetch_page\n\n"
                "def test_tied_timestamps_not_skipped():\n"
                "    rows = [\n"
                "        {'id': 1, 'created_at': 100},\n"
                "        {'id': 2, 'created_at': 100},\n"
                "        {'id': 3, 'created_at': 100},\n"
                "        {'id': 4, 'created_at': 200},\n"
                "    ]\n"
                "    seen, cur = [], None\n"
                "    while True:\n"
                "        page, cur = fetch_page(rows, cur, limit=2)\n"
                "        seen.extend(r['id'] for r in page)\n"
                "        if cur is None:\n"
                "            break\n"
                "    assert seen == [1, 2, 3, 4]\n"
            ),
        },
    ))

    # 7. Circuit breaker HALF_OPEN -> CLOSED
    t7_logs = [
        "2026-12-04T09:00:01Z WARN circuit-breaker state=HALF_OPEN consecutive_ok=3 threshold=2 msg=stuck_in_half_open_never_transitions_to_closed",
    ]
    tickets.append((
        TicketSpec(
            "t7_circuit_breaker_halfopen",
            "Circuit breaker stays stuck in HALF_OPEN after recovery successes",
            "Inspect `logs/upstream_health.log`, fix `circuit_breaker.py` so `HALF_OPEN` transitions to `CLOSED` after `success_threshold` successes (and re-opens on failure), and make `pytest` pass.",
            "logs/upstream_health.log",
            "circuit_breaker.py",
            "tests/test_t7.py",
        ),
        {
            "logs/upstream_health.log": _pad_log_lines(t7_logs),
            "circuit_breaker.py": (
                "class CircuitBreaker:\n"
                "    def __init__(self, failure_threshold: int = 2, success_threshold: int = 2):\n"
                "        self.failure_threshold = failure_threshold\n"
                "        self.success_threshold = success_threshold\n"
                "        self.state = 'CLOSED'\n"
                "        self.failures = 0\n"
                "        self.successes = 0\n\n"
                "    def record_failure(self):\n"
                "        self.failures += 1\n"
                "        self.successes = 0\n"
                "        if self.failures >= self.failure_threshold:\n"
                "            self.state = 'OPEN'\n\n"
                "    def attempt_reset(self):\n"
                "        if self.state == 'OPEN':\n"
                "            self.state = 'HALF_OPEN'\n"
                "            self.successes = 0\n\n"
                "    def record_success(self):\n"
                "        self.failures = 0\n"
                "        if self.state == 'HALF_OPEN':\n"
                "            self.successes += 1\n"
            ),
            "tests/test_t7.py": (
                "from circuit_breaker import CircuitBreaker\n\n"
                "def test_half_open_closes_and_reopens():\n"
                "    cb = CircuitBreaker(failure_threshold=2, success_threshold=2)\n"
                "    cb.record_failure()\n"
                "    cb.record_failure()\n"
                "    assert cb.state == 'OPEN'\n"
                "    cb.attempt_reset()\n"
                "    assert cb.state == 'HALF_OPEN'\n"
                "    cb.record_success()\n"
                "    assert cb.state == 'HALF_OPEN'\n"
                "    cb.record_success()\n"
                "    assert cb.state == 'CLOSED'\n"
                "    cb.attempt_reset()\n"
                "    cb.record_failure()\n"
                "    assert cb.state == 'OPEN'\n"
            ),
        },
    ))

    # 8. Scheduler UTC / boundary inclusive check
    t8_logs = [
        "2026-12-04T09:10:01Z ERROR cron-dispatch job=nightly_rollup next_run=2026-12-04T09:10:00+00:00 now=2026-12-04T09:10:00Z msg=TypeError_cant_compare_offset_naive_and_offset_aware",
    ]
    tickets.append((
        TicketSpec(
            "t8_cron_utc_normalize",
            "Cron scheduler crashes comparing naive and UTC-aware datetimes",
            "Inspect `logs/cron_dispatch.log`, fix `scheduler.py` to normalize datetimes to UTC before comparison (`next_run <= now`), and make `pytest` pass.",
            "logs/cron_dispatch.log",
            "scheduler.py",
            "tests/test_t8.py",
        ),
        {
            "logs/cron_dispatch.log": _pad_log_lines(t8_logs),
            "scheduler.py": (
                "from datetime import datetime, timezone\n\n"
                "def next_due_jobs(jobs: list[dict], now: datetime) -> list[str]:\n"
                "    due = []\n"
                "    for job in jobs:\n"
                "        if job['next_run'] < now:\n"
                "            due.append(job['name'])\n"
                "    return due\n"
            ),
            "tests/test_t8.py": (
                "from datetime import datetime, timezone\n"
                "from scheduler import next_due_jobs\n\n"
                "def test_due_jobs_naive_and_aware():\n"
                "    now = datetime(2026, 12, 4, 9, 10, 0, tzinfo=timezone.utc)\n"
                "    jobs = [\n"
                "        {'name': 'a', 'next_run': datetime(2026, 12, 4, 9, 10, 0)},\n"
                "        {'name': 'b', 'next_run': datetime(2026, 12, 4, 9, 9, 0, tzinfo=timezone.utc)},\n"
                "        {'name': 'c', 'next_run': datetime(2026, 12, 4, 9, 11, 0, tzinfo=timezone.utc)},\n"
                "    ]\n"
                "    assert next_due_jobs(jobs, now) == ['a', 'b']\n"
            ),
        },
    ))

    # 9. Retry backoff cap
    t9_logs = [
        "2026-12-04T09:20:01Z WARN retry-client attempt=8 computed_delay_s=256.0 max_delay_s=30.0 msg=backoff_exceeded_max_delay_cap",
    ]
    tickets.append((
        TicketSpec(
            "t9_retry_backoff_cap",
            "HTTP retry client ignores max_delay_s ceiling on high attempt counts",
            "Inspect `logs/retry_client.log`, fix `retry_policy.py` so exponential backoff is clamped to `max_delay` (`min(max_delay, base * (2 ** attempt))`), and make `pytest` pass.",
            "logs/retry_client.log",
            "retry_policy.py",
            "tests/test_t9.py",
        ),
        {
            "logs/retry_client.log": _pad_log_lines(t9_logs),
            "retry_policy.py": (
                "def backoff_delay(attempt: int, base: float = 1.0, max_delay: float = 30.0) -> float:\n"
                "    if attempt < 0:\n"
                "        return 0.0\n"
                "    return base * (2 ** attempt)\n"
            ),
            "tests/test_t9.py": (
                "from retry_policy import backoff_delay\n\n"
                "def test_backoff_clamped():\n"
                "    assert backoff_delay(0, base=1.0, max_delay=30.0) == 1.0\n"
                "    assert backoff_delay(3, base=1.0, max_delay=30.0) == 8.0\n"
                "    assert backoff_delay(8, base=1.0, max_delay=30.0) == 30.0\n"
            ),
        },
    ))

    # 10. LRU cache eviction order on get()
    t10_logs = [
        "2026-12-04T09:30:01Z WARN lru-store evicted_key=hot_key after recent get() msg=get_did_not_refresh_recency_order",
    ]
    tickets.append((
        TicketSpec(
            "t10_lru_eviction_order",
            "In-memory LRU store evicts recently read hot keys",
            "Inspect `logs/lru_store.log`, fix `lru_store.py` so `get()` marks the key as most-recently-used via `move_to_end`, and make `pytest` pass.",
            "logs/lru_store.log",
            "lru_store.py",
            "tests/test_t10.py",
        ),
        {
            "logs/lru_store.log": _pad_log_lines(t10_logs),
            "lru_store.py": (
                "from collections import OrderedDict\n\n"
                "class LRUStore:\n"
                "    def __init__(self, capacity: int):\n"
                "        self.capacity = capacity\n"
                "        self.data: OrderedDict[str, object] = OrderedDict()\n\n"
                "    def get(self, key: str):\n"
                "        return self.data.get(key)\n\n"
                "    def put(self, key: str, value) -> None:\n"
                "        if key in self.data:\n"
                "            self.data.move_to_end(key)\n"
                "        self.data[key] = value\n"
                "        if len(self.data) > self.capacity:\n"
                "            self.data.popitem(last=False)\n"
            ),
            "tests/test_t10.py": (
                "from lru_store import LRUStore\n\n"
                "def test_get_refreshes_lru_order():\n"
                "    s = LRUStore(2)\n"
                "    s.put('a', 1)\n"
                "    s.put('b', 2)\n"
                "    assert s.get('a') == 1\n"
                "    s.put('c', 3)\n"
                "    assert s.get('a') == 1\n"
                "    assert s.get('b') is None\n"
            ),
        },
    ))

    # 11. CORS wildcard + credentials rejection
    t11_logs = [
        "2026-12-04T09:40:01Z ERROR cors-gw origin=https://evil.example allowed=True msg=substring_match_allowed_untrusted_origin",
    ]
    tickets.append((
        TicketSpec(
            "t11_cors_origin_check",
            "CORS gateway allows untrusted domains due to substring matching",
            "Inspect `logs/cors_gateway.log`, fix `cors_policy.py` to match exact origin or strict `*.domain` subdomain boundary (not substring `in`), and make `pytest` pass.",
            "logs/cors_gateway.log",
            "cors_policy.py",
            "tests/test_t11.py",
        ),
        {
            "logs/cors_gateway.log": _pad_log_lines(t11_logs),
            "cors_policy.py": (
                "def is_origin_allowed(origin: str, allowed_suffix: str = 'example.com') -> bool:\n"
                "    return allowed_suffix in origin\n"
            ),
            "tests/test_t11.py": (
                "from cors_policy import is_origin_allowed\n\n"
                "def test_strict_origin_boundary():\n"
                "    assert is_origin_allowed('https://app.example.com') is True\n"
                "    assert is_origin_allowed('https://example.com') is True\n"
                "    assert is_origin_allowed('https://badexample.com') is False\n"
                "    assert is_origin_allowed('https://example.com.evil.org') is False\n"
            ),
        },
    ))

    # 12. Sliding-window metrics percentile (p95 index)
    t12_logs = [
        "2026-12-04T09:50:01Z WARN metrics-agg samples=100 p95_returned=max_sample_99 msg=off_by_one_percentile_index_returned_p100",
    ]
    tickets.append((
        TicketSpec(
            "t12_metrics_percentile",
            "Metrics aggregator returns p100 instead of p95 on 100-sample windows",
            "Inspect `logs/metrics_agg.log`, fix `metrics_agg.py` so `percentile(values, q)` computes the nearest-rank/interpolated index accurately without off-by-one clamping to max, and make `pytest` pass.",
            "logs/metrics_agg.log",
            "metrics_agg.py",
            "tests/test_t12.py",
        ),
        {
            "logs/metrics_agg.log": _pad_log_lines(t12_logs),
            "metrics_agg.py": (
                "import math\n\n"
                "def percentile(values: list[float], q: float) -> float:\n"
                "    s = sorted(values)\n"
                "    idx = min(len(s) - 1, math.ceil((q / 100.0) * len(s)))\n"
                "    return float(s[idx])\n"
            ),
            "tests/test_t12.py": (
                "from metrics_agg import percentile\n\n"
                "def test_p95_on_100_samples():\n"
                "    vals = list(range(1, 101))\n"
                "    assert percentile(vals, 95) == 95.0\n"
                "    assert percentile(vals, 50) == 50.0\n"
            ),
        },
    ))

    # 13. Header case-insensitive lookup
    t13_logs = [
        "2026-12-04T10:00:01Z ERROR proxy-auth header='x-api-key' missing_in_dict_with='X-Api-Key' msg=case_sensitive_header_lookup_failed",
    ]
    tickets.append((
        TicketSpec(
            "t13_header_case_lookup",
            "Auth middleware fails when HTTP headers use lowercase names",
            "Inspect `logs/header_auth.log`, fix `header_auth.py` to match HTTP header names case-insensitively, and make `pytest` pass.",
            "logs/header_auth.log",
            "header_auth.py",
            "tests/test_t13.py",
        ),
        {
            "logs/header_auth.log": _pad_log_lines(t13_logs),
            "header_auth.py": (
                "def extract_api_key(headers: dict[str, str]) -> str | None:\n"
                "    return headers.get('X-Api-Key')\n"
            ),
            "tests/test_t13.py": (
                "from header_auth import extract_api_key\n\n"
                "def test_case_insensitive_header():\n"
                "    assert extract_api_key({'x-api-key': 'k1'}) == 'k1'\n"
                "    assert extract_api_key({'X-API-KEY': 'k2'}) == 'k2'\n"
                "    assert extract_api_key({'Content-Type': 'application/json'}) is None\n"
            ),
        },
    ))

    # 14. Sliding window rate counter off-by-one
    t14_logs = [
        "2026-12-04T10:10:01Z WARN sliding-win window_s=60 now=100 ts=40 excluded_boundary_event msg=strict_gt_dropped_exact_cutoff",
    ]
    tickets.append((
        TicketSpec(
            "t14_sliding_window_bounds",
            "Sliding window counter drops events at exact window boundary",
            "Inspect `logs/sliding_window.log`, fix `sliding_window.py` to keep events with `ts >= now - window_s` (inclusive), and make `pytest` pass.",
            "logs/sliding_window.log",
            "sliding_window.py",
            "tests/test_t14.py",
        ),
        {
            "logs/sliding_window.log": _pad_log_lines(t14_logs),
            "sliding_window.py": (
                "def count_recent(timestamps: list[float], now: float, window_s: float = 60.0) -> int:\n"
                "    cutoff = now - window_s\n"
                "    return sum(1 for ts in timestamps if ts > cutoff)\n"
            ),
            "tests/test_t14.py": (
                "from sliding_window import count_recent\n\n"
                "def test_inclusive_window_boundary():\n"
                "    assert count_recent([39.9, 40.0, 75.0, 100.0], now=100.0, window_s=60.0) == 3\n"
            ),
        },
    ))

    # 15. Path traversal sanitization
    t15_logs = [
        "2026-12-04T10:20:01Z ERROR file-gw rel='../etc/passwd' resolved='/etc/passwd' base='/srv/uploads' msg=naive_join_escaped_sandbox",
    ]
    tickets.append((
        TicketSpec(
            "t15_path_traversal_guard",
            "Upload service allows directory traversal via '..' segments",
            "Inspect `logs/file_gateway.log`, fix `file_gateway.py` using `Path.resolve()` + `is_relative_to(base.resolve())` (raising `ValueError` on escape), and make `pytest` pass.",
            "logs/file_gateway.log",
            "file_gateway.py",
            "tests/test_t15.py",
        ),
        {
            "logs/file_gateway.log": _pad_log_lines(t15_logs),
            "file_gateway.py": (
                "from pathlib import Path\n\n"
                "def safe_resolve(base_dir: Path, rel_path: str) -> Path:\n"
                "    return base_dir / rel_path\n"
            ),
            "tests/test_t15.py": (
                "import pytest\n"
                "from pathlib import Path\n"
                "from file_gateway import safe_resolve\n\n"
                "def test_blocks_traversal(tmp_path):\n"
                "    assert safe_resolve(tmp_path, 'a/b.txt') == (tmp_path / 'a/b.txt').resolve()\n"
                "    with pytest.raises(ValueError):\n"
                "        safe_resolve(tmp_path, '../secret.txt')\n"
            ),
        },
    ))

    # 16. Semver comparison bug (string vs tuple)
    t16_logs = [
        "2026-12-04T10:30:01Z WARN release-gate current='1.10.0' min_required='1.2.0' compared_ok=False msg=lexicographic_string_compare_failed_on_1_10",
    ]
    tickets.append((
        TicketSpec(
            "t16_semver_tuple_compare",
            "Release gate rejects v1.10.0 as older than v1.2.0",
            "Inspect `logs/release_gate.log`, fix `release_gate.py` to compare integer `(major, minor, patch)` tuples instead of strings, and make `pytest` pass.",
            "logs/release_gate.log",
            "release_gate.py",
            "tests/test_t16.py",
        ),
        {
            "logs/release_gate.log": _pad_log_lines(t16_logs),
            "release_gate.py": (
                "def is_version_at_least(current: str, minimum: str) -> bool:\n"
                "    return current >= minimum\n"
            ),
            "tests/test_t16.py": (
                "from release_gate import is_version_at_least\n\n"
                "def test_semver_numeric():\n"
                "    assert is_version_at_least('1.10.0', '1.2.0') is True\n"
                "    assert is_version_at_least('1.2.0', '1.10.0') is False\n"
                "    assert is_version_at_least('2.0.0', '1.99.9') is True\n"
            ),
        },
    ))

    # 17. Batch chunking tail drop
    t17_logs = [
        "2026-12-04T10:40:01Z WARN batcher total=10 chunk_size=4 emitted=8 dropped_tail=2 msg=integer_division_dropped_last_partial_chunk",
    ]
    tickets.append((
        TicketSpec(
            "t17_batch_chunk_tail",
            "Batch exporter drops trailing partial chunk when len % size != 0",
            "Inspect `logs/batch_exporter.log`, fix `batcher.py` so the final partial chunk is included, and make `pytest` pass.",
            "logs/batch_exporter.log",
            "batcher.py",
            "tests/test_t17.py",
        ),
        {
            "logs/batch_exporter.log": _pad_log_lines(t17_logs),
            "batcher.py": (
                "def chunk_items(items: list, size: int) -> list[list]:\n"
                "    n_full = len(items) // size\n"
                "    return [items[i * size:(i + 1) * size] for i in range(n_full)]\n"
            ),
            "tests/test_t17.py": (
                "from batcher import chunk_items\n\n"
                "def test_includes_partial_tail():\n"
                "    assert chunk_items([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]\n"
                "    assert chunk_items([], 3) == []\n"
            ),
        },
    ))

    # 18. Deep merge mutating default dict / shared reference
    t18_logs = [
        "2026-12-04T10:50:01Z ERROR cfg-loader tenant_b_inherited_tenant_a_nested_flags msg=shallow_copy_mutated_base_config_in_place",
    ]
    tickets.append((
        TicketSpec(
            "t18_config_merge_mutation",
            "Tenant config loader leaks nested overrides across tenants",
            "Inspect `logs/config_loader.log`, fix `cfg_merge.py` so `merge_config(base, override)` does not mutate `base` or nested dicts in place, and make `pytest` pass.",
            "logs/config_loader.log",
            "cfg_merge.py",
            "tests/test_t18.py",
        ),
        {
            "logs/config_loader.log": _pad_log_lines(t18_logs),
            "cfg_merge.py": (
                "def merge_config(base: dict, override: dict) -> dict:\n"
                "    out = base.copy()\n"
                "    for k, v in override.items():\n"
                "        if isinstance(v, dict) and isinstance(out.get(k), dict):\n"
                "            for nk, nv in v.items():\n"
                "                out[k][nk] = nv\n"
                "        else:\n"
                "            out[k] = v\n"
                "    return out\n"
            ),
            "tests/test_t18.py": (
                "from cfg_merge import merge_config\n\n"
                "def test_merge_does_not_mutate_base():\n"
                "    base = {'flags': {'a': True, 'b': False}}\n"
                "    r1 = merge_config(base, {'flags': {'b': True}})\n"
                "    assert r1 == {'flags': {'a': True, 'b': True}}\n"
                "    assert base == {'flags': {'a': True, 'b': False}}\n"
            ),
        },
    ))

    return tickets


def _stage_workspace(work_root: Path) -> list[TicketSpec]:
    if work_root.exists():
        shutil.rmtree(work_root)
    work_root.mkdir(parents=True, exist_ok=True)
    specs: list[TicketSpec] = []
    for spec, files in _build_tickets():
        tdir = work_root / spec.ticket_id
        tdir.mkdir(parents=True, exist_ok=True)
        for rel, content in files.items():
            p = tdir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        specs.append(spec)
    return specs


def _grade_workspace(work_root: Path, specs: Sequence[TicketSpec]) -> list[dict[str, Any]]:
    py = sys.executable
    results: list[dict[str, Any]] = []
    for spec in specs:
        tdir = work_root / spec.ticket_id
        proc = subprocess.run(
            [py, "-m", "pytest", "-q", spec.test_relpath],
            cwd=tdir,
            capture_output=True,
            text=True,
            timeout=30,
        )
        results.append({
            "ticket_id": spec.ticket_id,
            "passed": proc.returncode == 0,
            "returncode": proc.returncode,
            "output": (proc.stdout + proc.stderr).strip()[-300:],
        })
    return results


def _reprice_csv(proxy_csv: Path, model: str) -> dict[str, Any]:
    rates = MODEL_RATES.get(model, {"in": 0.15, "cr": 0.03, "cw": 0.15, "out": 0.50})
    pt = cr = cw = out = 0
    raw_cost = 0.0
    reqs = 0
    max_pt = 0
    if proxy_csv.is_file():
        with proxy_csv.open(newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                reqs += 1
                p = int(float(row.get("prompt_tokens") or 0))
                r = int(float(row.get("cache_read_tokens") or 0))
                w = int(float(row.get("cache_write_tokens") or 0))
                o = int(float(row.get("output_tokens") or 0))
                c = float(row.get("cost_usd") or 0.0)
                pt += p
                cr += r
                cw += w
                out += o
                raw_cost += c
                if p > max_pt:
                    max_pt = p
    uncached = max(0, pt - cr - cw)
    in_usd = (uncached * rates["in"] + cr * rates["cr"] + cw * rates["cw"]) / 1_000_000.0
    out_usd = (out * rates["out"]) / 1_000_000.0
    return {
        "requests": reqs,
        "prompt_tokens": pt,
        "cache_read_tokens": cr,
        "cache_write_tokens": cw,
        "uncached_input_tokens": uncached,
        "output_tokens": out,
        "max_prompt_tokens": max_pt,
        "cache_read_ratio": round(cr / pt, 4) if pt else 0.0,
        "billed_usd": round(raw_cost, 6),
        "repriced_input_usd": round(in_usd, 6),
        "repriced_total_usd": round(in_usd + out_usd, 6),
    }


def _ticket_prompt(spec: TicketSpec, tdir: Path, idx: int, total: int) -> str:
    return (
        f"Incident Ticket {idx + 1}/{total} ({spec.ticket_id}): {spec.title}\n"
        f"Working directory for this ticket: {tdir}\n"
        f"Task: {spec.summary}\n"
        f"Run `{sys.executable} -m pytest -q {spec.test_relpath}` in `{tdir}` to verify it passes, "
        f"then reply concisely with the root cause and fix."
    )


def _run_one_arm(
    model: str,
    arm: str,
    rep_idx: int,
    run_dir: Path,
    *,
    task_timeout: int,
    max_spend_usd: float,
    prior_spend_usd: float,
) -> dict[str, Any]:
    arm_dir = run_dir / arm
    work_root = arm_dir / "workspace"
    specs = _stage_workspace(work_root)

    arm_ctx = deepswe.prepare_deepswe_arm_env(
        "hermes",
        arm,
        arm_dir,
        mode="continuous",
        model=model,
    )
    hermes_bin = base_ab._find_hermes_bin()
    if not hermes_bin:
        raise RuntimeError("hermes CLI not found")
    api_key = os.environ.get("OPENROUTER_API_KEY") or os.environ.get("TOOLRECALL_AB_KEY_A")
    if not api_key:
        raise RuntimeError("Missing OPENROUTER_API_KEY")

    base_env = sprint._sanitize_hermes_env(os.environ, arm_ctx["env"], api_key)
    base_env["NO_PROXY"] = "127.0.0.1,localhost"
    base_env["no_proxy"] = "127.0.0.1,localhost"
    boot = subprocess.run(
        [hermes_bin, "pm", "repair"], env=base_env, capture_output=True, text=True, timeout=300
    )
    if boot.returncode != 0:
        raise RuntimeError(f"hermes pm repair failed: {(boot.stderr or boot.stdout)[-400:]}")

    logs_dir = arm_dir / "logs"
    per_ticket_wall: list[float] = []
    timeouts = 0
    aborted = ""

    with base_ab.HermeticToolRecallStack(arm_ctx):
        try:
            for idx, spec in enumerate(specs):
                cur_spend = prior_spend_usd + float(
                    base_ab.parse_proxy_usage_csv(Path(arm_ctx["proxy_usage_csv"])).get("cost_usd") or 0.0
                )
                if max_spend_usd > 0 and cur_spend >= max_spend_usd:
                    aborted = f"spend_cap (${cur_spend:.4f} >= ${max_spend_usd:.2f})"
                    print(f"[{model} rep{rep_idx} {arm}] stopping: {aborted}", flush=True)
                    break

                tdir = work_root / spec.ticket_id
                prompt = _ticket_prompt(spec, tdir, idx, len(specs))
                cmd = list(
                    sprint._build_hermes_issue_cmd(
                        hermes_bin,
                        prompt,
                        resolved_model=model,
                        continuous=True,
                        issue_idx=idx,
                        max_turns=25,
                    )
                )
                if idx == 0:
                    cmd[2:2] = ["-t", "terminal,file,todo"]

                print(f"[{model} rep{rep_idx} {arm}] {idx+1}/{len(specs)} {spec.ticket_id}", flush=True)
                t0 = time.monotonic()
                _, _, timed_out = sprint._run_logged_subprocess(
                    cmd,
                    cwd=work_root,
                    env=base_env,
                    timeout=task_timeout,
                    logs_dir=logs_dir,
                    idx=idx,
                    task_id=spec.ticket_id,
                )
                elapsed = round(time.monotonic() - t0, 2)
                per_ticket_wall.append(elapsed)
                if timed_out:
                    timeouts += 1
        finally:
            subprocess.run([hermes_bin, "gateway", "stop"], env=base_env, capture_output=True, timeout=30)

    metrics = _reprice_csv(Path(arm_ctx["proxy_usage_csv"]), model)
    grade = _grade_workspace(work_root, specs)
    ws_audit = deepswe._audit_ws_artifacts(arm_ctx, logs_dir)
    passed = sum(1 for g in grade if g["passed"])
    return {
        "model": model,
        "rep": rep_idx,
        "arm": arm,
        "passed_tickets": passed,
        "total_tickets": len(specs),
        "timeouts": timeouts,
        "aborted_reason": aborted,
        "solve_wall_s": round(sum(per_ticket_wall), 2),
        "per_ticket_wall_s": per_ticket_wall,
        "per_ticket": grade,
        **metrics,
        **ws_audit,
    }


def _pct(new: float, old: float) -> float:
    return round(((new - old) / old) * 100.0, 2) if old else 0.0


def main() -> int:
    ap = argparse.ArgumentParser(description="Hermes SRE/CI Log-Triage Working Set A/B Benchmark")
    ap.add_argument("--models", nargs="+", default=["z-ai/glm-5.3-flash"])
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--task-timeout", type=int, default=300)
    ap.add_argument("--max-spend-usd", type=float, default=4.00)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--confirm-spend", action="store_true")
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.dry_run:
        dry_ws = out_dir / "dryrun_workspace"
        specs = _stage_workspace(dry_ws)
        pre = _grade_workspace(dry_ws, specs)
        failed_pre = sum(1 for g in pre if not g["passed"])
        log_sizes = {s.ticket_id: (dry_ws / s.ticket_id / s.log_relpath).stat().st_size for s in specs}
        print(json.dumps({
            "dry_run": True,
            "tickets": len(specs),
            "failing_before_fix": f"{failed_pre}/{len(specs)}",
            "log_bytes": log_sizes,
            "total_log_bytes": sum(log_sizes.values()),
        }, indent=2))
        return 0 if failed_pre == len(specs) else 1

    if not (args.live and args.confirm_spend):
        print("Pass --dry-run OR (--live --confirm-spend)", file=sys.stderr)
        return 2

    all_runs: list[dict[str, Any]] = []
    cumulative_spend = 0.0
    for model in args.models:
        slug = model.replace("/", "_")
        for rep in range(1, args.reps + 1):
            order = ("baseline", "working_set") if rep % 2 == 1 else ("working_set", "baseline")
            rep_dir = out_dir / slug / f"rep{rep}"
            for arm in order:
                res = _run_one_arm(
                    model,
                    arm,
                    rep,
                    rep_dir,
                    task_timeout=args.task_timeout,
                    max_spend_usd=args.max_spend_usd,
                    prior_spend_usd=cumulative_spend,
                )
                cumulative_spend += float(res.get("billed_usd") or 0.0)
                all_runs.append(res)
                (out_dir / "runs_partial.json").write_text(json.dumps(all_runs, indent=2), encoding="utf-8")

    # Aggregate per model
    summary: dict[str, Any] = {"models": {}, "runs": all_runs, "total_billed_usd": round(cumulative_spend, 6)}
    for model in args.models:
        m_runs = [r for r in all_runs if r["model"] == model]
        base = [r for r in m_runs if r["arm"] == "baseline"]
        ws = [r for r in m_runs if r["arm"] == "working_set"]
        if not base or not ws:
            continue
        b_pt = sum(r["prompt_tokens"] for r in base)
        w_pt = sum(r["prompt_tokens"] for r in ws)
        b_in = sum(r["repriced_input_usd"] for r in base)
        w_in = sum(r["repriced_input_usd"] for r in ws)
        b_tot = sum(r["repriced_total_usd"] for r in base)
        w_tot = sum(r["repriced_total_usd"] for r in ws)
        b_bill = sum(r["billed_usd"] for r in base)
        w_bill = sum(r["billed_usd"] for r in ws)
        b_peak = statistics.mean(r["max_prompt_tokens"] for r in base)
        w_peak = statistics.mean(r["max_prompt_tokens"] for r in ws)
        summary["models"][model] = {
            "reps": len(base),
            "baseline_pass": f"{sum(r['passed_tickets'] for r in base)}/{sum(r['total_tickets'] for r in base)}",
            "ws_pass": f"{sum(r['passed_tickets'] for r in ws)}/{sum(r['total_tickets'] for r in ws)}",
            "prompt_tokens_delta_pct": _pct(w_pt, b_pt),
            "peak_prompt_delta_pct": _pct(w_peak, b_peak),
            "repriced_input_usd_delta_pct": _pct(w_in, b_in),
            "repriced_total_usd_delta_pct": _pct(w_tot, b_tot),
            "billed_usd_delta_pct": _pct(w_bill, b_bill),
            "ws_waves_total": sum(r.get("ws_eviction_waves", 0) for r in ws),
            "ws_page_ins_total": sum(r.get("ws_page_ins", 0) for r in ws),
            "baseline_cache_hit_mean": round(statistics.mean(r["cache_read_ratio"] for r in base), 4),
            "ws_cache_hit_mean": round(statistics.mean(r["cache_read_ratio"] for r in ws), 4),
        }

    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary["models"], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
