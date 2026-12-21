"""``_db._init`` — the non-durable schema/migration window.

The test suite pins a fresh cache DB per test and conftest calls ``_init()``
eagerly, so this function runs ~2,800 times per gate. What it may and may not
do is the whole point of this module:

  1. **No fast path.** A "this DB is already initialised, skip the ladder"
     stamp looks like an obvious win (a repeat init is 0.2 ms instead of
     ~27 ms) and is unsound: the ladder is what heals a database whose tables
     were replaced or last written by an older build, and no stamp can tell
     that apart from a database that is still current. A legacy bank table
     re-created inside an otherwise-initialised DB must still gain its column
     on the next init — pinned below, because skipping the ladder for a stamped
     DB broke exactly that in tests/test_gc_counter_wipe.py.
  2. **Durability window.** ``synchronous`` is lowered while the derived
     schema/migrations are written and restored afterwards, including when the
     script raises: a durability setting left off would be a production bug,
     not just a test annoyance.
"""

import os
import sqlite3
import tempfile
import unittest

import toolrecall._db as db_mod
from toolrecall.engine.db import SCHEMA


def _point_db(path) -> None:
    """Point the _db() singleton at ``path`` (same helper other tests use)."""
    os.environ["TOOLRECALL_CACHE_DB"] = str(path)
    cfg = db_mod._get_cached_config()
    cfg._data.setdefault("paths", {})["cache_db"] = str(path)
    if db_mod._db_real is not None:
        db_mod._db_real.close()
    db_mod._db_real = None
    db_mod._db_path_cached = None


def _table_names(path) -> set[str]:
    conn = sqlite3.connect(str(path))
    try:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()


class TestInitDurabilityWindow(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "cache.db")
        _point_db(self.db_path)

    def tearDown(self):
        db_mod._db_real = None
        db_mod._db_path_cached = None
        self._tmp.cleanup()

    def _sync_of_shared_conn(self) -> int:
        with db_mod._db() as conn:
            return int(conn.execute("PRAGMA synchronous").fetchone()[0])

    def test_fresh_init_builds_schema_and_restores_durability(self):
        db_mod._init(schema=SCHEMA)

        self.assertIn("file_cache", _table_names(self.db_path))
        # synchronous is per-connection: the singleton must be back at its WAL
        # default (2 = FULL), not left at the init-time 0.
        self.assertNotEqual(self._sync_of_shared_conn(), 0, "init must not leave durability off")

    def test_failed_init_restores_durability(self):
        with self.assertRaises(sqlite3.Error):
            db_mod._init(schema="CREATE TABLE broken (id INTEGER PRIMARY KEY, ;")
        self.assertNotEqual(
            self._sync_of_shared_conn(),
            0,
            "a failed init must not leave synchronous=OFF behind",
        )

    def test_every_call_still_runs_the_migration_ladder(self):
        """The regression this module exists for: no 'already initialised' skip.

        A legacy table re-created inside an initialised DB must be repaired by
        the *next* ``_init`` call, so a repeated init may never short-circuit.
        """
        db_mod._init(schema=SCHEMA)
        with db_mod._db() as conn:
            conn.execute("DROP TABLE IF EXISTS cache_stats_banked")
            conn.execute(
                "CREATE TABLE cache_stats_banked ("
                " category TEXT PRIMARY KEY,"
                " hits INTEGER NOT NULL DEFAULT 0,"
                " misses INTEGER NOT NULL DEFAULT 0,"
                " tokens_read_from_disk INTEGER NOT NULL DEFAULT 0,"
                " io_tokens_saved INTEGER NOT NULL DEFAULT 0,"
                " banked_at REAL,"
                " bank_count INTEGER NOT NULL DEFAULT 0)"
            )

        db_mod._init(schema=SCHEMA)

        with db_mod._db() as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(cache_stats_banked)")}
        self.assertIn(
            "tokens_saved_to_llm",
            cols,
            "a repeat init must still repair a legacy table",
        )

    def test_init_keeps_the_connection_usable(self):
        db_mod._init(schema=SCHEMA)
        with db_mod._db() as conn:
            conn.execute(
                "INSERT INTO access_log (category, path, hit, tokens, cached_at) "
                "VALUES ('after-init','/x',1,7,1.0)"
            )
        with db_mod._db() as conn:
            n = conn.execute(
                "SELECT COUNT(*) FROM access_log WHERE category='after-init'"
            ).fetchone()[0]
        self.assertEqual(n, 1)


if __name__ == "__main__":
    unittest.main()
