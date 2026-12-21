"""Config TOML parse memo (``config._parse_toml_cached``).

``load_config()`` is not a once-per-process call: ``_db()`` reloads it whenever
``TOOLRECALL_CACHE_DB`` changes, which in a test suite is once per test. Parsing
the same unchanged files dominated that reload, so the parse is memoised on
``(mtime_ns, size, inode)``.

Caching a *config* is only safe if every failure mode is pinned, which is what
this module does:

  1. warm and cold loads return the same values;
  2. mutating the returned Config does not poison the memo (the merge and the
     path expansion both mutate in place — a shared object would corrupt every
     later load);
  3. an edited file is re-parsed (mtime/size invalidation, not a TTL);
  4. env overrides are still applied *per load* (the memo holds the raw TOML,
     never the post-override dict);
  5. a malformed file still fails open **loudly**, exactly as before caching.
"""

import os
import unittest
import warnings
from pathlib import Path

from toolrecall.config import _TOML_CACHE, load_config


class TestTomlParseCache(unittest.TestCase):
    def setUp(self):
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "toolrecall.toml"
        self.path.write_text('[paths]\ncache_db = "/tmp/from-file.db"\n')
        _TOML_CACHE.clear()
        # conftest pins TOOLRECALL_CACHE_DB per test and env wins over TOML;
        # the file-based assertions below need the file to be the only source.
        self._env_db = os.environ.pop("TOOLRECALL_CACHE_DB", None)

    def tearDown(self):
        _TOML_CACHE.clear()
        if self._env_db is not None:
            os.environ["TOOLRECALL_CACHE_DB"] = self._env_db
        self._tmp.cleanup()

    def test_warm_and_cold_loads_agree(self):
        cold = load_config(path=str(self.path))
        warm = load_config(path=str(self.path))
        self.assertEqual(cold.get("paths", "cache_db"), warm.get("paths", "cache_db"))
        self.assertEqual(warm.get("paths", "cache_db"), "/tmp/from-file.db")

    def test_mutating_a_loaded_config_does_not_poison_the_memo(self):
        cfg = load_config(path=str(self.path))
        cfg._data.setdefault("paths", {})["cache_db"] = "/tmp/poisoned.db"

        again = load_config(path=str(self.path))
        self.assertEqual(again.get("paths", "cache_db"), "/tmp/from-file.db")

    def test_edited_file_is_reparsed(self):
        load_config(path=str(self.path))
        self.path.write_text('[paths]\ncache_db = "/tmp/edited.db"\n')
        self.assertEqual(
            load_config(path=str(self.path)).get("paths", "cache_db"), "/tmp/edited.db"
        )

    def test_env_override_is_applied_per_load(self):
        # The memo must hold the raw TOML: an env override from one load may
        # not leak into the next (the suite flips this var per test).
        from toolrecall import _db as db_mod

        first = os.environ.get("TOOLRECALL_CACHE_DB")
        try:
            os.environ["TOOLRECALL_CACHE_DB"] = "/tmp/env-a.db"
            self.assertEqual(
                db_mod._active_db_path(load_config(path=str(self.path))), "/tmp/env-a.db"
            )
            os.environ["TOOLRECALL_CACHE_DB"] = "/tmp/env-b.db"
            self.assertEqual(
                db_mod._active_db_path(load_config(path=str(self.path))), "/tmp/env-b.db"
            )
        finally:
            if first is None:
                os.environ.pop("TOOLRECALL_CACHE_DB", None)
            else:
                os.environ["TOOLRECALL_CACHE_DB"] = first

    def test_malformed_file_still_warns_loudly(self):
        self.path.write_text("this is [not toml\n")
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            load_config(path=str(self.path))
        self.assertTrue(
            any("CONFIG IGNORED" in str(w.message) for w in caught),
            "a malformed config must still degrade to defaults *visibly*",
        )


if __name__ == "__main__":
    unittest.main()
