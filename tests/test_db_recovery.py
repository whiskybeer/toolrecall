"""DB self-recovery must actually recover, and must not leave the daemon on the dead file.

Review 2026-11-18: ``_ensure_db_integrity`` became live for default installs
(it now falls back to ``config.cache_db``), which made ``_recover_database`` a
reachable path for the first time. Reading it showed four defects, each pinned here:

1. the ``.dump`` file was unlinked *before* step 4 re-imported it;
2. the dump was replayed into a DB that already had ``SCHEMA`` applied, so its
   own ``CREATE TABLE`` statements failed on the first line;
3. ``sqlite3 .dump`` of a damaged file ends in ``ROLLBACK; -- due to errors``,
   which discards every recovered row;
4. the daemon's shared connection kept pointing at the renamed (corrupt) file.
"""

import os
import shutil
import sqlite3

import pytest

from toolrecall import _db, cache

pytestmark = pytest.mark.skipif(
    shutil.which("sqlite3") is None, reason="recovery shells out to the sqlite3 CLI"
)

ROWS = 4000


def _make_corrupt_db(path: str) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(cache.SCHEMA)
    conn.executemany(
        "INSERT INTO file_cache (path_hash, path, content, mtime, size, cached_at) "
        "VALUES (?, ?, ?, 1.0, 10, 1.0)",
        [(f"h{i}", f"/p/{i}", "x" * 200 + str(i)) for i in range(ROWS)],
    )
    conn.commit()
    conn.close()
    size = os.path.getsize(path)
    with open(path, "r+b") as f:  # trash a page in the middle of the file_cache b-tree
        f.seek(4096 * (size // 4096 // 2))
        f.write(os.urandom(4096))


def _count(path: str) -> int:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT COUNT(*) FROM file_cache").fetchone()[0]
    finally:
        conn.close()


def test_recovery_keeps_readable_rows_and_a_usable_schema(tmp_path):
    db = str(tmp_path / "c.db")
    _make_corrupt_db(db)

    with pytest.warns(UserWarning):
        cache._recover_database(db)

    # a corrupt original is kept for forensics, never silently destroyed
    assert any(p.name.startswith("c.db.corrupt-") for p in tmp_path.iterdir())
    # the readable rows survived (the damaged page costs only a slice of them)
    recovered = _count(db)
    assert 0 < recovered < ROWS, f"expected partial recovery, got {recovered}/{ROWS}"
    # every table of the current schema exists, not just the ones the dump carried
    conn = sqlite3.connect(db)
    try:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert {"file_cache", "terminal_cache", "api_cache"} <= names
    # the working files are cleaned up once re-import has run
    assert not os.path.exists(db + ".dump")


def test_recovery_drops_the_shared_connection(tmp_path, monkeypatch):
    """The singleton must reopen on the recovered file, not keep writing to the renamed one."""
    db = str(tmp_path / "c.db")
    _make_corrupt_db(db)
    held = sqlite3.connect(":memory:")
    monkeypatch.setattr(_db, "_db_real", held)
    monkeypatch.setattr(_db, "_db_path_cached", db)

    with pytest.warns(UserWarning):
        cache._recover_database(db)

    assert _db._db_real is None, "shared connection still points at the corrupt file"
    with pytest.raises(sqlite3.ProgrammingError):
        held.execute("SELECT 1")  # it was closed, not just dropped


def test_recovery_without_a_dump_still_yields_a_fresh_schema(tmp_path, monkeypatch):
    """No sqlite3 binary / dump failure: start clean rather than leave nothing."""
    db = str(tmp_path / "c.db")
    _make_corrupt_db(db)

    def boom(*a, **kw):
        raise FileNotFoundError("sqlite3")

    monkeypatch.setattr("subprocess.run", boom)
    with pytest.warns(UserWarning):
        cache._recover_database(db)

    assert _count(db) == 0


def test_a_connection_that_refuses_to_close_does_not_break_recovery():
    """The close failure is logged (debug), not swallowed silently, and the singleton is dropped."""
    import logging

    class Stubborn:
        def close(self):
            raise sqlite3.DatabaseError("database disk image is malformed")

    class Collect(logging.Handler):
        def __init__(self):
            super().__init__(logging.DEBUG)
            self.messages = []

        def emit(self, record):
            self.messages.append(record.getMessage())

    # Handler on the logger itself: other tests leave `toolrecall` with
    # propagate=False, which hides it from caplog's root handler.
    real = logging.getLogger("toolrecall.db")
    sink = Collect()
    real.addHandler(sink)
    old_level = real.level
    real.setLevel(logging.DEBUG)
    _db._db_real = Stubborn()
    try:
        _db.db_reset_connection()
        assert _db._db_real is None
        assert any("closing the shared connection failed" in m for m in sink.messages)
    finally:
        real.removeHandler(sink)
        real.setLevel(old_level)
        _db._db_real = None
