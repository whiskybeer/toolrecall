"""Golden gate for the request-rewrite stages (working set + dedup).

Two layers, per the project's golden-vector convention:

1. **Fixture replay** (``tests/golden_rewrite.json``) — bodies captured from the
   pre-refactor implementations, pinned by sha256. Any change to the bytes the
   provider would receive fails here loudly. Regenerate only with
   ``python tests/capture_rewrite_goldens.py`` and a stated reason.
2. **Independently derived invariants** — computed live, never from the fixture,
   so a corrupted or over-permissively regenerated fixture cannot self-confirm a
   broken implementation:

   * a disabled stage is a byte-exact no-op;
   * dedup stubs exactly ``dd_stats["blocks"]`` blocks;
   * dedup never stubs a working-set pointer (no double-rewrite of one block);
   * working-set eviction is idempotent on its own output.

Float stats are deliberately excluded from the fixture; the gate pins behaviour
(model-visible bytes, eviction/stub counts), not estimator floats.
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import rewrite_corpus as corpus  # noqa: E402

_GOLDEN = Path(__file__).with_name("golden_rewrite.json")
_POINTER = None  # resolved in setUpModule to keep import order explicit


_ENV_BEFORE: dict[str, str] = {}


def setUpModule():
    global _POINTER
    from toolrecall import working_set as ws

    _POINTER = ws.POINTER_MARKER
    # Snapshot here, not in a second xunit hook: pytest runs only the FIRST module
    # setup it finds (setUpModule before setup_module), so a separate
    # setup_module never ran and an empty snapshot made teardown wipe conftest's
    # TOOLRECALL_HERMETIC / NO_AUTOSTART / TRANSPORT.
    _ENV_BEFORE.clear()
    _ENV_BEFORE.update({k: v for k, v in os.environ.items() if k.startswith("TOOLRECALL_")})


def tearDownModule():
    """Undo ``corpus.configure``: it pins ~11 TOOLRECALL_* variables in os.environ.

    Left in place they leaked into every later test module: the shim's default
    exclude list read the golden workdir as TOOLRECALL_DATA_DIR, and two
    test_shim_exclude_agent_home tests failed only in the full suite. Only
    TOOLRECALL_* is restored; touching the rest would drop pytest's own
    PYTEST_CURRENT_TEST mid-teardown.
    """
    for key in [k for k in os.environ if k.startswith("TOOLRECALL_") and k not in _ENV_BEFORE]:
        del os.environ[key]
    os.environ.update(_ENV_BEFORE)


def _load_golden() -> dict:
    with _GOLDEN.open(encoding="utf-8") as fh:
        return json.load(fh)


class TestRewriteGolden(unittest.TestCase):
    """Layer 1: byte-identical provider-facing bodies."""

    def test_bodies_match_captured_goldens(self):
        golden = _load_golden()["cases"]
        live = corpus.all_records()
        self.assertEqual(
            sorted(live),
            sorted(golden),
            "corpus/variant set changed — regenerate goldens deliberately",
        )
        mismatches = []
        for key in sorted(golden):
            exp, got = golden[key], live[key]
            for field in ("sha256", "len", "len_after_ws", "len_raw"):
                if exp[field] != got[field]:
                    mismatches.append(f"{key}.{field}: {exp[field]} != {got[field]}")
            for field in ("ws_stats", "dd_stats"):
                if exp[field] != got[field]:
                    mismatches.append(f"{key}.{field}: {exp[field]} != {got[field]}")
        self.assertFalse(
            mismatches,
            "provider-facing rewrite bytes changed:\n  " + "\n  ".join(mismatches),
        )

    def test_fixture_covers_both_stages(self):
        golden = _load_golden()["cases"]
        self.assertTrue(any(r["ws_stats"] for r in golden.values()), "no WS eviction captured")
        self.assertTrue(any(r["dd_stats"] for r in golden.values()), "no dedup stubbed captured")
        self.assertTrue(any(r["ws_stats"] is None for r in golden.values()), "no WS no-op captured")
        self.assertTrue(
            any(r["dd_stats"] is None for r in golden.values()), "no dedup no-op captured"
        )


class TestRewriteInvariants(unittest.TestCase):
    """Layer 2: properties derived live, independent of the fixture."""

    def test_disabled_stage_is_byte_exact_noop(self):
        for name, path, body in corpus.CORPUS:
            r = corpus.run_case(name, path, body, "ws_only")
            if r["ws_stats"] is None:
                self.assertEqual(r["after_ws"], r["raw"], f"{name}: WS no-op changed bytes")
            r = corpus.run_case(name, path, body, "dedup_only")
            if r["dd_stats"] is None:
                self.assertEqual(r["final"], r["after_ws"], f"{name}: dedup no-op changed bytes")

    def test_dedup_stub_count_matches_its_own_stats(self):
        for name, path, body in corpus.CORPUS:
            r = corpus.run_case(name, path, body, "dedup_only")
            stubs = r["final"].decode("utf-8").count("[toolrecall-dedup]")
            expected = (r["dd_stats"] or {}).get("blocks", 0)
            self.assertEqual(stubs, expected, f"{name}: stub markers != stats blocks")

    def test_dedup_never_restubs_a_pointer(self):
        """A working-set pointer must survive dedup untouched (one rewrite/block)."""
        for name, path, body in corpus.CORPUS:
            r = corpus.run_case(name, path, body, "both")
            before = r["after_ws"].decode("utf-8").count(_POINTER)
            after = r["final"].decode("utf-8").count(_POINTER)
            self.assertEqual(before, after, f"{name}: dedup removed a WS pointer")

    def test_ws_eviction_is_idempotent(self):
        from toolrecall.proxy.working_set_policy import _maybe_working_set_body

        for name, path, body in corpus.CORPUS:
            r = corpus.run_case(name, path, body, "ws_only")
            again, stats2 = _maybe_working_set_body(r["after_ws"], path)
            self.assertEqual(again, r["after_ws"], f"{name}: second WS pass changed bytes")
            self.assertIsNone(stats2, f"{name}: second WS pass evicted again")


if __name__ == "__main__":
    unittest.main()
