"""File and skill caching — what ``read_file`` / ``cached_read`` and the shim use.

- ``cached_read(path)`` — lookup order RAM LRU → SQLite → disk. An entry is
  valid while the file's mtime and size match; ``[cache].file_ttls`` /
  ``file_ttl`` can instead trust an entry for N seconds without a stat
  (``> 0``) or never cache a path class (``0``). Sensitive paths (``.env``,
  ``~/.ssh``, …) and files over ``[cache].max_file_mb`` are never cached.
  ``source="agent_tool"`` marks reads that would otherwise reach a model,
  so hits count as context savings, not just disk I/O avoided.
- ``cached_write`` / ``cached_patch`` — skip a write whose content is already
  on disk, a patch already applied; both update the cache entry.
- ``invalidate_file`` / ``refresh_file`` — drop one entry; refresh also
  re-reads it (MCP ``cache_refresh_file``).
- ``cached_skill(name)`` — a skill directory (``SKILL.md`` and linked files)
  as one blob, valid until a file in it changes, is added or removed;
  ``[cache].skill_ttl`` adds a maximum age.

Callers pass paths as given; ``_resolve_cache_path`` makes them absolute so
the same file has one identity. Unchanged-file stubs for repeat reads are
built on top of this in ``shim_stub`` / ``stub_core``.
"""

import logging
import os
import time
import warnings
from typing import Any

from toolrecall.config import load_config
from toolrecall.engine.db import _hash, _is_sensitive_path
from toolrecall.engine import db as _engine_db
from toolrecall.engine.lru import (
    _bump_file_hits,
    _file_cache,
    _skill_cache,
    _skill_cache_lock,
)
from toolrecall.engine.ttl import _max_file_bytes
from toolrecall.telemetry.local_metrics import record_security_event
from toolrecall.telemetry.stats import (
    _estimate_tokens,
    _record,
    _record_tokens_read_from_disk,
)

log = logging.getLogger("toolrecall.cache")

# ─── FILE CACHE (hybrid: in-memory LRU + SQLite) ────────────


def _persist_file_to_sqlite(path: str, content: str, stat_result, ns: str = "", client: str = ""):
    """Write file to SQLite for cross-session persistence.

    Files larger than ~10 MB are excluded from SQLite to keep the DB small.
    They remain in the in-memory LRU only, so they're cached per-session
    but not persisted across daemon restarts.

    A6-7: ``ns`` is the scope-namespace ('' = global). A remote member's
    write lands under its scope hash so it can never shadow the global
    entry; ``client`` records write provenance.
    """
    if ns:
        path_hash = _hash(f"{ns}\x00{path}")
    else:
        path_hash = _hash(path)
    try:
        with _engine_db._db() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO file_cache (path_hash, path, content, mtime, size, cached_at, ns, client)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
                (
                    path_hash,
                    path,
                    content,
                    stat_result.st_mtime,
                    stat_result.st_size,
                    time.time(),
                    ns,
                    client,
                ),
            )
    except Exception as e:
        warnings.warn(f"ToolRecall: SQLite persist failed for {path}: {e}")


def _resolve_cache_path(path: str) -> str:
    """Absolutize and normalize a caller-supplied path for cache identity.

    Cache keys are derived from the path *string* (mem_key, ``_hash(path)``)
    while the file itself is opened against the process's working directory.
    A relative path therefore had two failure modes at once:

      - it resolved against the DAEMON's cwd, not the caller's, so the bytes
        served were whatever the daemon happened to have; and
      - every caller using the same relative name shared one cache entry and
        one file — reading ``NOTES.md`` in project B returned project A's
        content.

    ``normpath`` (not ``realpath``) keeps the lexical identity stable — two
    spellings of the same path share a key, symlinked paths stay distinct, and
    the security layer's own realpath containment check is unaffected.

    Raises:
        ValueError: the path is relative; the daemon cannot know the caller's
            working directory, so guessing would be wrong in both directions.
    """
    expanded = os.path.expanduser(path)
    if not os.path.isabs(expanded):
        raise ValueError(
            f"Path must be absolute (got {path!r}). Cache entries are keyed on the "
            "path string and the daemon resolves relative paths against its own "
            "working directory, not the caller's."
        )
    return os.path.normpath(expanded)


def cached_read(
    path: str,
    source: str = "",
    ns: str = "",
    client: str = "",
    agent_id: str | None = None,
) -> dict:
    """Read file with hybrid cache.

    Lookup order: in-memory LRU (fast) → SQLite (persistent) → disk.

    Args:
        path: File path to read.
        source: Optional source identifier. When "agent_tool", cache hits
            count toward tokens_saved_to_llm (actual LLM context savings)
            in addition to the general io_tokens_saved (disk-read avoidance).
            Empty string or "internal" = only counts disk-read avoidance.
    """
    try:
        path = _resolve_cache_path(path)
    except ValueError as e:
        return {"error": str(e)}

    # Reject null bytes — prevents path traversal tricks on some systems
    if "\x00" in path:
        return {"error": "Path not allowed: contains null byte"}

    # Security: reject sensitive paths BEFORE any cache access
    if _is_sensitive_path(path):
        record_security_event(
            rule="sensitive_file",
            action="block",
            agent_id=str(agent_id or client or ""),
            surface="cached_read",
            target=path,
        )
        return {"error": "Security: path matches sensitive file pattern, refusing to read."}

    if not os.path.exists(path):
        hint = ""
        basename = os.path.basename(path)
        # Common toolrecall config locations
        if basename in ("toolrecall.toml", "_engine_db.config.toml"):
            for candidate in [
                os.path.expanduser("~/.config/toolrecall/toolrecall.toml"),
                os.path.expanduser("~/.toolrecall/_engine_db.config.toml"),
            ]:
                if os.path.exists(candidate):
                    hint = f" Did you mean: {candidate}?"
                    break
            if not hint:
                hint = ' Run "toolrecall init" to create a default _engine_db.config.'
        return {"error": f"File not found: {path}.{hint}"}

    stat = os.stat(path)

    # ── 0. Trust-window TTL resolution ([cache].file_ttls) ──
    # resolve_file_ttl() precedence: exact path → glob (folders/filetypes)
    # → [cache].file_ttl global → -1. Semantics:
    #   -1  always mtime-validate (default; unchanged behavior)
    #    0  never cache this file (serve-through, no persistence)
    #   >0  within N seconds of caching, serve WITHOUT mtime validation
    #       (trust window — skips os.stat comparison; trades freshness
    #       guarantees for latency. Opt-in only.)
    from toolrecall.ttl_policy import resolve_file_ttl

    file_ttl = resolve_file_ttl(path, _engine_db.config.get("cache", default={}))
    trust_window = file_ttl > 0
    never_cache = file_ttl == 0
    now_ts = time.time()

    # ── 1. In-memory cache (fast path) ──
    # A6-7: memory is keyed by ns+path for namespaced (remote) callers so a
    # scope-namespace entry never shadows the global one in the LRU.
    mem_key = f"{ns}\x00{path}" if ns else path
    entry = _file_cache.get(mem_key)
    if (
        entry
        and not never_cache
        and (
            trust_window
            and now_ts - entry["cached_at"] <= file_ttl
            or (
                not trust_window
                and entry["mtime"] == stat.st_mtime
                and entry["size"] == stat.st_size
            )
        )
    ):
        tokens = _estimate_tokens(entry["content"])
        context_tokens = tokens if source == "agent_tool" else 0
        _record(
            "file_cache",
            hit=True,
            path=path,
            io_tokens_saved=tokens,
            context_tokens=context_tokens,
            client=client,
            agent_id=agent_id,
            source=source or None,
        )
        # LRU key == DB row key for the common local caller (ns == ""); a
        # namespaced caller's own-ns row hashes the same way (A6-7). The rare
        # remote edge (ns entry served from the global row) is accepted: the
        # bump lands on the caller's own row, never on a foreign one.
        _bump_file_hits(_hash(mem_key))
        # lossless: decoded text re-encodes to exactly the raw byte size →
        # an rb-mode serve of this entry is byte-identical to disk. Entries
        # predating the newline="" read (CRLF-stripped) derive False.
        return {
            "cached": True,
            "content": entry["content"],
            "path": path,
            "lossless": len(entry["content"].encode("utf-8")) == entry["size"],
        }

    # ttl=0 for this path: serve-through — skip BOTH cache layers entirely.
    # (The disk-read section below honors never_cache by not persisting.)

    # ── 2. SQLite cache (warm from previous session) ──
    # A6-7: two-step lookup for namespaced callers — own scope-ns first,
    # then the global namespace. Global entries are warmed by local
    # (operator) traffic and remain visible to everyone; a remote member's
    # own writes are found first but can never shadow the global entry.
    if ns:
        path_hash_own = _hash(f"{ns}\x00{path}")
        path_hash_global = _hash(path)
    else:
        path_hash_own = _hash(path)
        path_hash_global = None
    row = None
    matched_hash = None  # which row a cache serve below must credit
    try:
        with _engine_db._db() as conn:
            row = conn.execute(
                "SELECT content, mtime, size, cached_at FROM file_cache WHERE path_hash = ?",
                (path_hash_own,),
            ).fetchone()
            if row is not None:
                matched_hash = path_hash_own
            elif path_hash_global is not None:
                row = conn.execute(
                    "SELECT content, mtime, size, cached_at FROM file_cache WHERE path_hash = ?",
                    (path_hash_global,),
                ).fetchone()
                if row is not None:
                    matched_hash = path_hash_global
    except Exception as e:
        warnings.warn(f"ToolRecall: SQLite read failed for {path}: {e}")
        row = None

    if (
        row
        and not never_cache
        and (
            trust_window
            and now_ts - row["cached_at"] <= file_ttl
            or (not trust_window and row["mtime"] == stat.st_mtime and row["size"] == stat.st_size)
        )
    ):
        _file_cache.put(
            mem_key,
            {
                "content": row["content"],
                "mtime": row["mtime"],
                "size": stat.st_size,
                "cached_at": row["cached_at"],
            },
        )
        tokens = _estimate_tokens(row["content"])
        context_tokens = tokens if source == "agent_tool" else 0
        _record(
            "file_cache",
            hit=True,
            path=path,
            io_tokens_saved=tokens,
            context_tokens=context_tokens,
            client=client,
            agent_id=agent_id,
            source=source or None,
        )
        _bump_file_hits(matched_hash)
        # lossless derivation mirrors the memory-hit path: row["size"] holds
        # the raw on-disk byte size recorded at miss time.
        return {
            "cached": True,
            "content": row["content"],
            "path": path,  # ── 2. SQLite hit ──
            "lossless": len(row["content"].encode("utf-8")) == row["size"],
        }
    # Miss accounting only applies to cacheable paths. A ttl=0 (never_cache)
    # file is not cache traffic: it can never produce a hit, so counting its
    # reads as misses would permanently depress the hit rate (the Sep 2026
    # stagnation: ~28% of all reads were never-cacheable session transcripts
    # recorded as misses, capping the global rate at ~71%).
    if not never_cache:
        _record(
            "file_cache",
            hit=False,
            path=path,
            client=client,
            agent_id=agent_id,
            source=source or None,
        )
    # Count tokens_read_from_disk only for truly new content:
    # - brand new file (never in SQLite) → row is None
    # - file was modified (mtime changed) → row exists but stale
    # - trust-window hit already returned above; reaching here under a
    #   trust window means the window EXPIRED → re-read is authoritative
    # If row exists with SAME mtime → SQLite hit should have caught it above
    _row_exists = row is not None
    _mtime_changed = row is not None and row["mtime"] != stat.st_mtime
    _window_expired = (
        row is not None and bool(trust_window) and now_ts - row["cached_at"] > file_ttl
    )
    _is_new_file = row is None or _mtime_changed or _window_expired

    # ── 3. Cache miss — read from disk ──

    # Security: Hard limit to prevent OOM on huge files (e.g. logs/binaries).
    # Default 5MB ~ 1.2M tokens (exceeds most context windows anyway) —
    # configurable via [cache].max_file_mb for deliberate large-file use.
    if stat.st_size > _max_file_bytes():
        return {
            "error": f"File exceeds {_engine_db.config.get('cache', 'max_file_mb', default=5)}MB limit ({stat.st_size / 1024 / 1024:.1f} MB). Refusing to cache or read."
        }

    try:
        # Use the real open() to bypass the shim (if installed).
        # The shim intercepts open() and routes back to cached_read,
        # causing double-counting of stats and unnecessary re-entry.
        # toolrecall.shim saves _original_open = builtins.open before
        # patching; if the shim isn't installed, fall back to builtins.open.
        try:
            from toolrecall.shim import _original_open as _real_open
        except ImportError:
            _real_open = open
        # Newline-preserving text read: newline="" disables universal-newline
        # translation, so "\r\n" survives into the cached string byte-for-byte
        # (decoded as UTF-8 with errors="ignore"). A universal-newlines read
        # here SILENTLY stripped \r — an rb-mode serve of that text returned
        # byte-different content for CRLF files (caught by the 2026-09-15
        # checksum sweep: raw acb24a12… vs shim 1e19d262…).
        # Source of truth for the lossless flag: raw byte size. Decoded text
        # re-encoded is byte-identical iff len == raw byte count (any dropped
        # \r, replacement char, or BOM-as-space shrinks/changes the count).
        with _real_open(path, "r", encoding="utf-8", errors="ignore", newline="") as f:
            content = f.read()
        lossless = len(content.encode("utf-8")) == stat.st_size
    except Exception as e:
        return {"error": str(e)}

    if never_cache:
        # ttl=0: serve-through — no memory LRU entry, no SQLite persistence.
        # content was just read fresh from disk above (authoritative).
        # Bucket: uncacheable — the cache was never allowed to serve this,
        # so it must NOT sit in the cacheable miss denominator (the 2026-09
        # "2% savings" artifact came from exactly this inflation).
        _record_tokens_read_from_disk(
            "file_cache" if source == "agent_tool" else "file_cache_internal",
            _estimate_tokens(content),
            is_new_file=True,
            uncacheable=True,
            agent_id=agent_id,
        )
        return {"cached": False, "content": content, "path": path}

    _file_cache.put(
        mem_key,
        {
            "content": content,
            "mtime": stat.st_mtime,
            "size": stat.st_size,
            "cached_at": now_ts,
            "lossless": lossless,
        },
    )
    _record_tokens_read_from_disk(
        "file_cache",
        _estimate_tokens(content),
        is_new_file=_is_new_file,
        agent_id=agent_id,
    )

    # Large files go to SQLite only if they're "static data"
    # Small files always persist for cross-session reuse
    # ttl=0 paths: serve-through only — nothing enters memory or SQLite.
    if not never_cache and stat.st_size <= _max_file_bytes():
        _persist_file_to_sqlite(path, content, stat, ns=ns, client=client)

    return {"cached": False, "content": content, "path": path}


def cached_skill(
    skill_name: str,
    skill_dirs: list | None = None,
    agent_id: str | None = None,
) -> dict:
    """Load a skill directory (SKILL.md + linked files) as one cached blob.

    Validity: the cached copy is served only while it is newer than every
    file in the skill and the skill still has the same number of files (a
    deleted or added file — even one with an old mtime — invalidates it).
    ``[cache].skill_ttl`` adds an age limit on top: ``-1`` (default) = valid
    until the skill changes, ``0`` = never cache, ``N`` > 0 = also expire
    after N seconds.
    """
    cfg = load_config()
    if skill_dirs is None:
        skill_dirs = cfg.skill_dirs
    try:
        skill_ttl = int(cfg.get("cache", "skill_ttl", default=-1))
    except (TypeError, ValueError):
        skill_ttl = -1

    skill_path = None
    for base in skill_dirs:
        base = os.path.expanduser(base)
        if not os.path.exists(base):
            continue
        for cat in os.listdir(base):
            cat_path = os.path.join(base, cat, skill_name)
            if os.path.exists(os.path.join(cat_path, "SKILL.md")):
                skill_path = cat_path
                break
        if skill_path:
            break

    if not skill_path:
        return {"error": f"Skill not found: {skill_name}"}

    skill_files: list[dict[str, Any]] = []
    for root, dirs, files in os.walk(skill_path):
        for f in files:
            full = os.path.join(root, f)
            st = os.stat(full)
            skill_files.append(
                {
                    "path": full,
                    "rel": os.path.relpath(full, skill_path),
                    "mtime": st.st_mtime,
                    "size": st.st_size,
                }
            )

    if not skill_files:
        return {"error": f"No files found in skill: {skill_name}"}

    max_mtime = max(f["mtime"] for f in skill_files) if skill_files else 0
    n_files = len(skill_files)
    now = time.time()

    def _fresh(cached_at, file_count) -> bool:
        cached_at = cached_at or 0
        if skill_ttl == 0 or cached_at < max_mtime or file_count != n_files:
            return False
        return skill_ttl < 0 or now - cached_at < skill_ttl

    with _skill_cache_lock:
        mem = _skill_cache.get(skill_name)
        if mem and _fresh(mem.get("cached_at"), mem.get("file_count")):
            _record(
                "skill_cache",
                hit=True,
                io_tokens_saved=_estimate_tokens(mem.get("content", "")),
                agent_id=agent_id,
            )
            return {
                "cached": True,
                "content": mem["content"],
                "skill": skill_name,
                "files": len(skill_files),
            }

    try:
        with _engine_db._db() as conn:
            row = conn.execute(
                "SELECT content, cached_at, file_count FROM skill_cache WHERE skill_name = ?",
                (skill_name,),
            ).fetchone()
    except Exception as e:
        warnings.warn(f"ToolRecall: SQLite skill read failed: {e}")
        row = None

    if row and _fresh(row["cached_at"], row["file_count"]):
        with _skill_cache_lock:
            _skill_cache[skill_name] = {
                "content": row["content"],
                "cached_at": row["cached_at"],
                "file_count": row["file_count"],
            }
        _record(
            "skill_cache",
            hit=True,
            io_tokens_saved=_estimate_tokens(row["content"]),
            agent_id=agent_id,
        )
        return {
            "cached": True,
            "content": row["content"],
            "skill": skill_name,
            "files": len(skill_files),
        }

    _record("skill_cache", hit=False, agent_id=agent_id)
    parts = []
    for sf in skill_files:
        try:
            with open(sf["path"], "r", encoding="utf-8", errors="ignore") as fh:
                parts.append(f"--- {sf['rel']} ---\n{fh.read()}")
        except Exception:
            continue

    content = "\n\n".join(parts)
    if skill_ttl == 0:  # never cache: serve fresh, store nothing
        return {"cached": False, "content": content, "skill": skill_name, "files": n_files}
    now = time.time()

    with _skill_cache_lock:
        _skill_cache[skill_name] = {"content": content, "cached_at": now, "file_count": n_files}
    _record_tokens_read_from_disk("skill_cache", _estimate_tokens(content))

    try:
        with _engine_db._db() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO skill_cache (skill_name, content, file_count, cached_at)
                VALUES (?, ?, ?, ?)
            """,
                (skill_name, content, len(skill_files), now),
            )
    except Exception as e:
        warnings.warn(f"ToolRecall: SQLite skill persist failed: {e}")

    return {"cached": False, "content": content, "skill": skill_name, "files": len(skill_files)}


# ─── WRITE CACHE (content-hash dedup, skip identical writes) ──
#
# cached_write: write a file only if content differs from disk.
#   Returns {"unchanged": True, "path": ...} when content matches.
#   Returns {"cached": False, "path": ...} when write actually happened.
#
# cached_patch: apply a find-and-replace only if not already applied.
#   Returns {"unchanged": True, "reason": "already_applied"|"not_found", ...}
#   Returns {"cached": False, ...} when patch actually happened.
#
# Both are idempotency checks — they save output tokens by skipping
# redundant work, and reduce agent loop-waste.
#
# ⚠️  TOCTOU: content comparison is at read-time only. External
#    mutations between the check and the write are not detected.
# ⚠️  Metadata-agnostic: chmod/chown-only changes are not detected.
# ⚠️  Read overhead: adds a read+hash before every write.
#    For large files (>5MB) both operations auto-fall through.
# ⚠️  Not persisted to SQLite — stateless per-call decision.
# ─────────────────────────────────────────────────────────────

WRITE_CACHE_MAX_BYTES = 5 * 1024 * 1024  # 5MB — same as file cache limit


def cached_write(path: str, content: str, ns: str = "", client: str = "") -> dict:
    """Write a file, skipping if content is identical to disk.

    Args:
        path: File path to write.
        content: Content to write.
        ns: A6-7 scope-namespace ('' = global). A namespaced write
            invalidates only that namespace's cache entry.
        client: A6-7 write provenance (token-id or ''). Recorded in
            access_log.

    Returns:
        On content-match:  {"unchanged": True, "path": path}
        On new write:      {"cached": False, "path": path, "size": N}
        On error:          {"error": "...", "path": path}
    """
    try:
        path = _resolve_cache_path(path)
    except ValueError as e:
        return {"error": str(e), "path": path}
    mem_key = f"{ns}\x00{path}" if ns else path

    # Create parent directories if needed
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)

    # File doesn't exist yet — always write
    if not os.path.exists(path):
        try:
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(content)
            invalidate_file(path, ns=ns)
            _record("write_cache", hit=False, path=path, client=client)
            return {"cached": False, "path": path, "size": len(content)}
        except Exception as e:
            return {"error": str(e), "path": path}

    # File exists — check size threshold
    try:
        stat = os.stat(path)
    except OSError as e:
        return {"error": str(e), "path": path}

    if stat.st_size > WRITE_CACHE_MAX_BYTES:
        # Skip dedup for large files — read would cost more than write
        try:
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(content)
            invalidate_file(path, ns=ns)
            _record("write_cache", hit=False, path=path, client=client)
            return {"cached": False, "path": path, "size": len(content)}
        except Exception as e:
            return {"error": str(e), "path": path}

    # Read current content and compare.
    # Use the real open() to bypass the OS shim (if installed): a shimmed
    # read here would re-enter cached_read transparently, which can refresh
    # AND persist the disk bytes under the reader's (global) namespace —
    # poisoning cross-namespace isolation (A6-7). Same rationale as the
    # _original_open fallback in cached_read.
    try:
        from toolrecall.shim import _original_open as _real_open
    except ImportError:
        _real_open = open
    # Compare BYTES, not decoded text. A text read applies universal-newline
    # translation, so a CRLF file compared equal to the caller's LF string and
    # the write was silently skipped — the file kept endings nobody wrote. A
    # byte compare also never decodes the file, so a non-UTF-8 file cannot be
    # mis-compared (decoding it with errors="ignore" would hide the difference).
    try:
        with _real_open(path, "rb") as f:
            current_bytes = f.read()
        content_bytes = content.encode("utf-8")
    except Exception as e:
        return {"error": str(e), "path": path}

    if current_bytes == content_bytes:
        _record(
            "write_cache",
            hit=True,
            path=path,
            io_tokens_saved=_estimate_tokens(content),
            client=client,
        )
        return {"unchanged": True, "path": path}

    # Content differs — write
    try:
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(content)
        _file_cache.remove(
            mem_key
        )  # Invalidate stale cache entry (mtime may not change on fast writes)
        invalidate_file(path, ns=ns)  # Also invalidate SQLite layer (this ns only)
        _record("write_cache", hit=False, path=path, client=client)
        return {"cached": False, "path": path, "size": len(content)}
    except Exception as e:
        return {"error": str(e), "path": path}


def cached_patch(
    path: str, old_string: str, new_string: str, ns: str = "", client: str = ""
) -> dict:
    """Apply a find-and-replace patch, skipping if already applied or missing.

    Three outcomes:
      - old_string gone, new_string present → {"unchanged": True, "reason": "already_applied"}
      - old_string not found                → {"unchanged": True, "reason": "not_found"}
      - patch applied                       → {"cached": False, "path": path, "changes": N}

    "Already applied" requires the target text to be ABSENT and the replacement
    PRESENT — never mere substring containment (a deletion has an empty
    new_string, which is contained in every string).

    ⚠️  Same TOCTOU caveat as cached_write — comparison is read-time only.
    ⚠️  If old_string appears multiple times, only the first is checked.
    A6-7: ns/client — see cached_write.
    """
    try:
        path = _resolve_cache_path(path)
    except ValueError as e:
        return {"error": str(e), "path": path}

    if not os.path.exists(path):
        return {"error": f"File not found: {path}", "path": path}
    # Read current content.
    # Use the real open() to bypass the OS shim (if installed): a shimmed
    # read here would re-enter cached_read transparently and can persist
    # the disk bytes under the global namespace (see cached_write comment;
    # A6-7 namespace-isolation hazard).
    try:
        from toolrecall.shim import _original_open as _real_open
    except ImportError:
        _real_open = open
    # Strict UTF-8 with newline="" — both are required for a lossless patch:
    #   - errors="ignore" silently dropped undecodable bytes, and the UTF-8
    #     rewrite then deleted them from disk (latin-1 "café" came back "caf");
    #   - universal-newline translation turned every \r\n into \n, so the
    #     whole-file rewrite converted a CRLF file to LF.
    # A file we cannot decode exactly is REFUSED, never rewritten.
    try:
        with _real_open(path, "r", encoding="utf-8", errors="strict", newline="") as f:
            content = f.read()
    except UnicodeDecodeError:
        return {
            "error": (
                "File is not valid UTF-8; refusing to patch — rewriting it would "
                "silently drop or corrupt bytes. path=" + path
            ),
            "path": path,
        }
    except Exception as e:
        return {"error": str(e), "path": path}

    # "Already applied" is only provable when the target text is GONE and the
    # replacement is present. Substring/position checks are unsound:
    #   - a deletion (new_string == "") makes ``new_string in content`` always
    #     true, so every deletion reported already_applied and silently left the
    #     file untouched;
    #   - new_string may legitimately occur EARLIER in the file (boilerplate, a
    #     sibling function), which suppressed a real patch.
    if new_string and old_string not in content and new_string in content:
        _record(
            "patch_cache",
            hit=True,
            path=path,
            io_tokens_saved=_estimate_tokens(new_string),
            client=client,
        )
        return {"unchanged": True, "reason": "already_applied", "path": path}

    # Check: is old_string present at all?
    if old_string not in content:
        _record("patch_cache", hit=False, path=path, client=client)
        return {"unchanged": True, "reason": "not_found", "path": path}

    # Apply the patch
    change_count = content.count(old_string)
    new_content = content.replace(old_string, new_string, 1)  # match Hermes' single-replace

    try:
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(new_content)
        _file_cache.remove(
            f"{ns}\x00{path}" if ns else path
        )  # Invalidate stale cache entry (mtime may not change on fast writes)
        invalidate_file(path, ns=ns)  # Also invalidate SQLite layer (this ns only)
        _record("patch_cache", hit=False, client=client)
        return {"cached": False, "path": path, "changes": change_count}
    except Exception as e:
        return {"error": str(e), "path": path}


def invalidate_file(path: str, ns: str = ""):
    """Invalidate a specific file from cache (memory + SQLite).

    A6-7: with a namespace, ONLY that scope's entry is removed — global
    and other scopes' entries for the same path survive.

    Also clears the shim's unchanged-file stub state for the path
    (Lever 1): after a write/patch, the next read must deliver FULL
    content (the agent's held copy is stale).
    """
    path = os.path.normpath(os.path.expanduser(path))
    if ns:
        _file_cache.remove(f"{ns}\x00{path}")
        h = _hash(f"{ns}\x00{path}")
    else:
        _file_cache.remove(path)
        h = _hash(path)

    try:
        from toolrecall.shim_stub import reset_path as _stub_reset

        _stub_reset(path)
    except Exception:
        # stub-state reset must never block invalidation (daemon-side call:
        # the shim's in-process state is unreachable from here — mtime-gate
        # covers correctness; the swallow is logged for diagnosis).
        log.debug("stub-state reset failed for %s", path, exc_info=True)

    try:
        with _engine_db._db() as conn:
            conn.execute("DELETE FROM file_cache WHERE path_hash = ?", (h,))
    except Exception as e:
        warnings.warn(f"ToolRecall: SQLite file invalidate failed: {e}")


def refresh_file(path: str) -> dict:
    """Invalidate cache for a file and re-read it from disk in one call.

    Combines invalidate_file() + cached_read() so the caller always
    gets a fresh result.  Useful for manual refresh during a session
    or after an external edit.

    Returns the same dict as cached_read() — {"content": ..., "cached": False}
    (always "cached": False since we force a fresh read).
    """
    invalidate_file(path)
    return cached_read(path)
