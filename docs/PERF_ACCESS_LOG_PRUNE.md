# Hot-path DB work: access-log prune + off-path integrity check

Branch: `perf/access-log-prune`. Two changes, both about work the daemon did on
**every cache read**. Measured on the live daemon (1.12 GB `cache.db`), not in a
microbenchmark.

## 1. The access-log prune ran on every read (root cause of a 43 ms hit)

`_record()` — called on every cache read that has a path — ended with:

```sql
DELETE FROM access_log WHERE id NOT IN (
    SELECT id FROM access_log ORDER BY cached_at DESC LIMIT 50000)
```

`access_log` sits at its 50,000-row cap, so that subquery **sorted 50,000 rows
per read**:

| measurement | value |
|---|---|
| the subquery alone (`ORDER BY cached_at DESC LIMIT 50000`, live DB) | 45.3 ms |
| the full statement per read (copy of the live DB) | 86.4 ms |
| live daemon `cached_read` p50 over 32k samples | 43.30 ms |

Consequence: **a cache hit cost the same as a cold read** (~43 ms vs ~44 ms),
and `cached_read` was ≥30 ms on 87 % of calls. It was not Python, fsync, lock
contention or the pragmas — all four were measured and ruled out (see
`workspace/mcp-replay-bench/LOCAL_FLOOR_ANALYSIS.md`).

**Change:** prune at most once per `_ACCESS_PRUNE_INTERVAL` (60 s) and prune by
primary key:

```sql
DELETE FROM access_log WHERE id <=
    (SELECT coalesce(max(id), 0) FROM access_log) - ?
```

No sort, and off the hot path. `id` order == insertion order == `cached_at`
order, so the newest N rows are kept exactly as before.

| form | cost per read |
|---|---|
| before (per-read, `NOT IN` + `ORDER BY`) | 86.37 ms |
| after (PK form, gated to 1/60 s) | 0.09 ms |

Config: `[cache] access_log_keep` (default 50000),
`[cache] access_log_prune_interval` (default 60 s),
`[cache] access_log_money_keep_days` (default 30 days, see §3).

## 2. The integrity check froze the request loop (15–20 s every 10 min)

`_ensure_db_integrity()` ran `PRAGMA integrity_check` **inline**, on the caller's
thread and on the shared `_db()` connection, gated to once per 600 s:

- `PRAGMA integrity_check` on this DB: **15.6 s / 20.0 s** (two runs)
- the live log's `cached_read` max: **30,485 ms** — consistent with such a stall

**Change:** when due, start a daemon thread that runs the check on its **own
read-only connection** (`file:…?mode=ro`), guarded so only one check runs at a
time and skipped for non-sqlite backends. Consequences: the caller is never
blocked, the shared connection lock is never held for the check's duration (WAL
readers do not block writers), and recovery still triggers on corruption.

## Tests

`tests/test_access_log_prune.py` — the gate, the key-based form (asserts the
executed SQL contains `max(id)` and neither `ORDER BY` nor `NOT IN`), that the
newest rows survive, and a latency guard on a full 50k-row log (old behaviour
would blow the bound).

`tests/test_db_integrity_offpath.py` — caller is not blocked, `_db()` stays
available while a check is running, checks never stack, remote backends are
skipped, the check opens its own read-only connection, and a malformed DB still
triggers recovery.

## Not in this branch

Pragma changes (`synchronous`, `wal_autocheckpoint`). The daemon already runs
`synchronous=NORMAL` (`toolrecall/storage/sqlite.py:16`); an earlier
investigation blamed `synchronous=FULL` and was corrected — see
`LOCAL_FLOOR_ANALYSIS.md` §"Correction to my earlier attribution" (a workspace
note outside this repository).

## Verification after merge

```bash
toolrecall status                           # sanity
tail -50 ~/.toolrecall/logs/toolrecall.log | grep cached_read
```

Expect `cached_read` to drop from ~43 ms to sub-millisecond levels, with the
10-minute multi-second stall gone.

## 3. The prune banks what it drops — and never caps the money tier (2026-11-29)

The key-based prune above was cheap but destructive: it dropped rows without
recording them. `access_log` is the only per-request source `toolrecall trend`
(query-time aggregation), the TUI's today replay and every savings report read,
so a short window silently turned "saved $0.1156" into "saved $0.0000" for
days that had already been measured.

Live evidence (before this change): 51,340 rows spanning **08:00:58 → 08:26:57**
— 26 minutes — with **51,259 of them coming from one benchmark's reads**
(`/tmp/tr-swe10*`). The row cap is a *volume* guard sized for file reads, and at
that volume it is also a per-day history shredder. `access_log_banked` existed
for exactly this (day/category/path counts, `ON CONFLICT` additive) but only
`reset_stats()` ever wrote it.

**Change:** the prune now calls `_prune_access_log()`, which

1. **banks before it deletes** — the rows below the cap cutoff are aggregated
   into `access_log_banked` (a MOVE, never a discard), so a banked day survives
   in the trend after it leaves the live window;
2. **excludes the money tier from the row cap** — `mcp_dedup`, `mcp_delta`,
   `incremental_reads` are ~10-200 events/day and are dropped only past
   `[cache] access_log_money_keep_days` (default 30). A cap sized for file reads
   must not evict savings evidence;
3. **bounds its own work** — at most `_ACCESS_PRUNE_MAX_ROWS` (2,000) rows are
   banked+dropped per call. Measured: 7 ms/1k bank + 2.2 ms/1k delete on a 50k
   window (~25-30 ms per chunk on an idle box, spikes to ~150 ms when the disk is
   busy). Under sustained extreme read volume the live window can therefore sit
   *above* `access_log_keep`; that is logged (`access_log prune is behind: …`,
   throttled to one line per 10 min) and reported, never hidden.

`toolrecall stats` gains `access_log` coverage so a consumer can refuse a false
zero:

```json
"access_log": {"rows": 51340, "window_start_ts": 1795934058.1,
               "window_end_ts": 1795935617.9, "money_rows": 8,
               "money_window_start_ts": 1795891200.0, "keep": 50000,
               "money_keep_days": 30, "banked_days": 3}
```

A `window_start_ts` (or `money_window_start_ts`) later than the start of the day
being reported means that day's rows were pruned: report **unmeasurable**, never
0. `toolrecall trend`'s coverage block reports the effective cap
(`[cache] access_log_keep`) instead of a hardcoded 50k.

**Tests:** `tests/test_access_log_prune_banks.py` (banking, idempotency, money
survival, horizon, ordering, coverage) and the updated
`tests/test_access_log_prune.py` (no sort, no subquery inside the DELETE,
cutoff computed once, bounded chunk).
