# Troubleshooting & FAQ

If you encounter issues while running ToolRecall, check this guide.

## 1. Daemon won't start or MCP calls hang
**Symptom:** `toolrecall mcp` hangs, or `toolrecall status` returns connection refused.
**Cause:** The daemon is not running, or the Unix Domain Socket file is stale/permissions are wrong.
**Fix:**
```bash
# 1. Kill the daemon and any hanging python processes
toolrecall daemon --stop
pkill -f "toolrecall daemon"

# 2. Start it in the foreground to see actual errors
toolrecall daemon --foreground
```

## 2. "Access Denied" when reading files
**Symptom:** Your agent tries to read a file but gets an error: `Access Denied: Path not in allowed_paths`.
**Cause:** ToolRecall's WAF (Security Sandbox) is blocking the read to prevent prompt injection.
**Fix:** Edit your `~/.config/toolrecall/toolrecall.toml` and add the required directory to `allowed_paths`.
```toml
[mcp]
allowed_paths = [
    "~/projects/my-new-app",
    "~/.hermes/skills"
]
```
*(Note: You must restart the daemon after changing the config)*

## 3. Terminal commands are not executing
**Symptom:** The agent tries to run `git status`, but it is blocked.
**Cause:** By default, shell execution is strictly disabled.
**Fix:** Set `allow_terminal = true` in `~/.config/toolrecall/toolrecall.toml`.

## 4. MCP Server is returning outdated data
**Symptom:** You merged a PR on GitHub, but the agent still sees it as "Open".
**Cause:** The MCP call was cached via the Multiplexer, and the TTL hasn't expired.
**Fix:** You can either wait for the TTL to expire, or force-clear the entire cache:
```bash
toolrecall invalidate
```

## 5. High RAM usage
**Symptom:** The daemon is consuming 500MB+ RAM.
**Cause:** You recently queried multiple heavy Node.js MCP servers. 
**Fix:** Do nothing. The MCP Multiplexer uses Lazy Loading. It keeps servers alive for 15 minutes to serve subsequent requests instantly. After 15 minutes of idle time, it will automatically kill the Node processes, and RAM usage will drop back to ~11MB.

## 6. Docker: "Access Denied" despite allowed path
**Symptom:** Agent receives `Access Denied: Path not allowed` when reading `/projects/my-code`, even though the path is listed in `allowed_paths`.
**Cause:** `allowed_paths` points to host paths (`~/.hermes/`, `/home/user/projects`) that **do not exist inside the container**. The container has its own filesystem.
**Fix:** Point config to container paths (see `docs/DOCKER.md`):
```toml
[mcp]
allowed_paths = ["/data", "/projects"]
```
**Best practice:** Always use `docker compose config` or `docker inspect` to verify actual mount paths.

## 7. Docker: Container won't start — "socket file not found"
**Symptom:** `docker compose logs daemon` shows: `OSError: [Errno 2] No such file or directory` for the UDS socket.
**Cause:** The daemon tries to create the socket in a path that isn't mounted as a volume. By default, ToolRecall expects `~/.toolrecall/` on the host.
**Fix:** Set `TOOLRECALL_UDS_PATH` to the data volume:
```yaml
environment:
  - TOOLRECALL_UDS_PATH=/data/tc.sock
volumes:
  - toolrecall_data:/data
```

## 8. Docker: allow_terminal=true hangs (no TTY)
**Symptom:** Terminal commands in Docker container hang or timeout.
**Cause:** `allow_terminal=true` spawns shell processes that expect a TTY. Inside a container there is no TTY — no STDIN or real shell environment.
**Fix:**
- `allow_terminal=false` — disable terminal caching in containers
- Or start container with `tty: true`:
```yaml
services:
  daemon:
    tty: true
    stdin_open: true
```
**⚠️ Security risk:** Terminal access inside container = potential container breakout. Only enable in dev environments.

## 9. Kubernetes: Pod restarts due to security context
**Symptom:** ToolRecall Pod crash-loops with `readOnlyRootFilesystem: true`.
**Cause:** ToolRecall writes cache + knowledge DB + UDS socket. With `readOnlyRootFilesystem: true`, only mounted volumes are writable.
**Fix:** Mount all write paths as volumes:
```yaml
env:
- name: TOOLRECALL_CACHE_DB
  value: /data/cache.db
- name: TOOLRECALL_KNOWLEDGE_DB
  value: /data/knowledge.db
- name: TOOLRECALL_UDS_PATH
  value: /data/tc.sock
volumeMounts:
- name: data
  mountPath: /data
```

## 10. Security Gate: How to verify it's active
**Symptom:** Unsure whether the WAF is active inside the Docker container.
**Check:**
```bash
# 1. Check logs
docker compose logs daemon | grep -i 'security\\|waf\\|gate\\|sandbox\\|allowed'

# 2. Daemon status (shows config)
toolrecall daemon --status

# 3. Test: Directory traversal blocked?
curl -s 'http://localhost:8569/read?path=../../etc/shadow'
# → Should return "Access Denied", not host content
```
**Explanation:** Security Gate runs **inside the daemon process**, independent of the host OS. As long as the daemon runs in the container, the WAF is active. The host's `/etc/shadow` is invisible anyway — container isolation + WAF = defense in depth.

## 11. systemd: Daemon active but socket not found
**Symptom:** `systemctl --user status` shows `active (running)`, but the UDS socket file doesn't appear in `/run/user/$UID/`.
**Cause:** `PrivateTmp=true` in the systemd service file isolates `/tmp` and `/run/user/$UID/` — the socket is created inside the private namespace, invisible to other processes.
**Fix:** Set `PrivateTmp=false` in the service file:
```ini
[Service]
PrivateTmp=false
```
Then reload + restart:
```bash
systemctl --user daemon-reload
systemctl --user restart toolrecall-daemon
```

## 12. systemd: Daemon fails on stop with exit code 1
**Symptom:** `systemctl --user stop` takes >90s, then times out. Journal shows `SystemExit: 0` but systemd reports `FAILURE`.
**Cause:** The signal handler calls `sys.exit(0)`, which is caught by a bare `except BaseException` and re-raised as `sys.exit(1)`.
**Fix:** Update to v0.7.3+ or apply this patch in `toolrecall/daemon.py`:
```python
try:
    _server_instance.start()
except SystemExit:
    raise  # Let clean exits propagate
except BaseException:
    traceback.print_exc()
    sys.exit(1)
```

## 13. Stale socket blocking restart
**Symptom:** After a crash, the daemon won't start — "Address already in use" or socket file exists but is stale.
**Cause:** A previous daemon process was killed (SIGKILL) without cleaning up the socket.
**Fix:**
```bash
rm -f /run/user/$UID/toolrecall.sock
pkill -f "toolrecall daemon"
systemctl --user start toolrecall-daemon
```

**Stale `daemon.pid` / orphaned `daemon-*.lck` files.** A crash or SIGKILL also
leaves the PID file and per-socket lock files behind; `healthcheck` then reports
`stale daemon.pid (pid … not alive)`. Do not blind-delete them while a daemon
may be starting — use the guarded cleanup:
```bash
toolrecall healthcheck --clean-stale
```
It removes the PID file only when the recorded PID is provably dead (no `/proc`
entry, a zombie, or a recycled PID whose command line is another program), and
removes a lock file only when its `flock` can be taken (a live holder's lock is
never touched). Removal runs under the daemon's instance lock, so it cannot
race a daemon start.

## 14. "database is locked" warnings in daemon logs
**Symptom:** Journal repeatedly shows `UserWarning: ToolRecall: failed to record stats: database is locked`.
**Cause (v0.7.0–v0.7.2):** `_record()` used a separate persistent connection (`_get_stats_conn`) that competed
with `_get_db()` connections for SQLite's WAL lock. Each function opening a fresh connection + transaction
caused lock contention.
**Fix:** Upgrade to v0.7.3+. The cache now uses a **singleton SQLite connection protected by a
`threading.RLock()`**. All DB access goes through `_get_db()` which returns a `_DBConnection` wrapper.
`.close()` commits and releases the lock. `__del__` releases on GC for exception-path safety.

If you can't upgrade, restart the daemon — it clears temporary lock states:
```bash
systemctl --user restart toolrecall-daemon
```

## 15. `cached_read()` hangs from Python CLI while daemon is running
**Symptom:** Calling `cached_read()` in a Python script hangs or times out if the daemon is active.
**Cause:** Both processes use the same SQLite DB. The daemon holds the singleton connection;
the CLI process opens its own connection. SQLite's WAL lock contention causes the CLI to block.
**Fix:** Use the daemon's interfaces instead of direct Python calls:
- Via MCP: `toolrecall mcp`
- Via HTTP: `curl http://localhost:8569/read?path=/my/file`
- Only use direct `cached_read()` imports when the daemon is stopped.

This is by design — the daemon is the cache owner, not a shared library.

## 16. Healthcheck shows `mcp_hits=0` / `mcp_cache=0` — is caching broken?

**Symptom:** `toolrecall stats` / healthcheck shows `mcp_hits=0, mcp_missed=0`
(and often `term_hits=0, term_missed=0`) while `file_cache` shows thousands of
hits. It looks like the MCP layer is broken.

**Cause: this is expected, not a bug.** The healthcheck's always-visible
`shim=active|inactive` field disambiguates the two cases:

- **`shim=active`** → the agent is a Python process using the **shim**, so all
  file reads go to the daemon *directly via the shim*, **bypassing the MCP
  bridge**. `mcp_cache` correctly stays at 0 because no file-read traffic ever
  routes through the bridge. `file_cache` shows the real activity. Everything
  is working as designed.
- **`shim=inactive`** → the `.pth` shim is not installed in any venv, so the
  transparent caching code paths never run for a Python agent. Fix with:
  ```bash
  toolrecall shim --status --all              # see which venvs lack a verified shim
  toolrecall shim --install --venv <path>     # opt-in; probe-verified after install
  ```
- **`shim=unknown`** → the status probe did not finish (timeout) or could not
  run. This is *not* evidence that the shim is missing: one probe spawns an
  interpreter per venv and costs 3–17 s, so a loaded host can exceed the budget.
  Re-run `toolrecall shim --status --all` before changing anything; do not
  reinstall on an `unknown`.

**Rule of thumb:** with file reads happening, *nonzero `file_cache`* is the
proof caching works. `mcp_cache=0` alongside `shim=active` means the bridge is
intentionally idle, not broken. See `docs/HERMES_TRANSPARENT_CACHE.md`.

## 17. Knowledge DB (`knowledge.db`) is huge / full of junk sources

**Symptom:** `~/.toolrecall/knowledge.db` is multi-GB, or `docs_search`
returns pages from irrelevant sources (dotfiles, unrelated projects) that
came from a home-directory scan.

**Cause:** before the curated default existed, an unconfigured install
indexed the **entire home directory** (`scan_dirs = ["~"]`). Years of
re-indexing also bloats the FTS shadow tables (see next section).

**Check what's in it:**
```bash
sqlite3 ~/.toolrecall/knowledge.db \
  "SELECT source, COUNT(*) FROM pages GROUP BY source ORDER BY 2 DESC LIMIT 10;"
```

**Fix — delete and rebuild from the curated default sources**
(`<agent_home>/memories` + `<agent_home>/skills` — from `AGENT_HOME` or
`[paths].agent_home`; your explicit `scan_dirs` config, if any, also applies):

```bash
# 1. Stop the daemon so it releases the DB file
toolrecall stop

# 2. Remove the DB (WAL/SHM sidecars included, if present)
rm ~/.toolrecall/knowledge.db ~/.toolrecall/knowledge.db-wal \
   ~/.toolrecall/knowledge.db-shm

# 3. Rebuild
toolrecall index

# 4. Restart the daemon
toolrecall restart   # or: toolrecall daemon --foreground
```

**Verify:** the DB should now be small (tens of KB to a few MB) and
`docs_search('<term>')` should return only memory/skills pages:

```bash
sqlite3 ~/.toolrecall/knowledge.db \
  "SELECT source, COUNT(*) FROM pages GROUP BY source;"
```

**Prevention:** don't set `scan_dirs` to `$HOME` (or leave an old config
that does). The v0.8.20 default is the curated memory/skills pair; see
`docs/KNOWLEDGE_DB.md#index-freshness`.

## 18. Knowledge DB searches slowly / file grows over time (FTS bloat)

**Symptom:** `knowledge.db` is far larger than its page content — e.g.
gigabytes of `pages_fts_data` for a few MB of text.

**Cause:** the FTS table is external-content (`content='pages'`). Every
re-index does `INSERT OR REPLACE`, and FTS5 keeps the deleted term data in
its shadow tables until an explicit rebuild. Long-lived installs accumulate
orphaned index generations (observed: 3.24 GB of `pages_fts_data` for 7 MB
of content).

**Fix:**
```bash
toolrecall index-compact    # FTS rebuild + VACUUM; lossless
```

Since v0.8.20 this also runs automatically after a background re-index when
the FTS shadow exceeds the configured thresholds (default 50 MB **and** 5×
the indexed content size; see `[docs]` in CONFIG_REFERENCE — `compact`,
`compact_ratio`, `compact_min_fts_mb`, `compact_vacuum`). The one-off
rebuild of a multi-GB DB can take several minutes; queries briefly block
during the rebuild phase.

## 19. A shimmed venv runs stale shim code (`shim --status` says DRIFT)

**Symptom:** `toolrecall shim --status --all` reports `probe: pass` but
`shim modules: DRIFT`, and the venv behaves like an older release — e.g. reads
under the agent's own TMPDIR are not tagged `agent_tool`, so they never count
toward the CONTEXT tier. The printed versions may even be identical.

**Cause:** the shim is a `.pth` in that venv, but the shim *modules* live in
the venv's own copy of the package, and that copy no longer matches the install
you are running. Versions cannot see this: an editable install's dist-info
keeps whatever version it was first installed with, a checkout runs ahead of
`__version__` between releases, and a hand-synced copy can carry metadata for a
version it is not. `probe: pass` proves only that the module imports — not that
it is the same code, which is how a venv can sit tens of commits behind while
reporting ✅.

The fingerprint itself is read from disk: the target interpreter only reports
which copy it imports, then the six modules are hashed with `io.FileIO`. It
never reads through an active file-cache hook, so a warm cache can neither fake
drift nor hide it.

**Fix:**
```bash
toolrecall shim --status --all                  # which venvs drifted
toolrecall shim --install --venv <path> --yes   # converge it
```
When the running install is a source checkout, `shim --install` overlays the
venv directly onto the live tree (`00_toolrecall_repo.pth` — sorting before
`tr_shim.pth`, analogous to `scripts/repo_overlay.py` for the pipx venv),
replacing any frozen `site-packages/toolrecall` snapshot so it imports this
tree and cannot drift again. On a read-only venv the install reports failure instead of
a false ✅; reinstall the package there with `pip install -e /path/to/repo`.

**The pipx venv overlay can be shadowed.** `overlay_state()` used to call any
`.pth` "overlay", but an installed `site-packages/toolrecall` directory still
precedes the `.pth` on `sys.path`, so the stale snapshot won every import while
`--check` reported the repo tree as live — and the `post-commit` hook exited
early on that report, so the overlay was never repaired. `--check` now
distinguishes `shadowed` (`.pth` **and** snapshot present) from `overlay`,
`apply()` verifies which copy the venv actually imports, and it refuses to
deploy a non-`main` checkout — the hook runs after every commit, on whatever
branch is checked out — unless `--force` is passed.

**Scope:** the fingerprint covers the modules that decide shim behaviour
(`shim.py`, `shim_stub.py`, `stub_core.py`, `client.py`, `keys.py` and every
module of the `config/` package). Daemon-only changes do not flag drift.
Up to 0.8.28 the list named `config.py`, which had become the `config/`
package, so config changes never flagged a venv as drifted. Run
`toolrecall shim --status` once after upgrading.

---

## 20. Trend or per-day savings show `0` for past days

**Symptom:** `toolrecall trend` (or a savings report built on the same data)
shows a real saved amount one day and `0` for that same day a few days later.

**Cause:** the per-day number is computed from `access_log`, a rolling window
(`[cache] access_log_keep`, default 50,000 rows). Before 2026-11-29 the prune
deleted the rows it dropped, so on a busy DB the window could cover minutes —
every older day then read as "0 saved" even though it had been measured. That
is fixed: the prune now banks what it drops into `access_log_banked`, and the
money tier (`mcp_dedup`/`mcp_delta`/`incremental_reads`) is capped by time
(`access_log_money_keep_days`, default 30) instead of by the row count.

**Check which case you have:**

```bash
toolrecall stats | jq '.access_log'
# window_start_ts      — oldest row still in the live window
# money_window_start_ts— oldest money-tier row (this is what per-day savings need)
# banked_days          — days already moved into the durable rollup
```

- `money_window_start_ts` older than the day you are asking about → the number
  is real; recompute from the rows.
- `money_window_start_ts` **newer** than that day → the rows are gone. Report
  the day as *unmeasurable*; never print `0`, which reads as "ToolRecall saved
  nothing".
- `banked_days: 0` on a daemon that has been running for days ⇒ you are on a
  build older than the banking prune (or the money tier was pruned by a
  `reset-stats` before 2026-09).
