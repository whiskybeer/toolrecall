"""Capture tests/golden_rewrite.json from the CURRENT implementations.

Run only when the rewrite behaviour is *intentionally* changed:

    python tests/capture_rewrite_goldens.py            # write goldens
    python tests/capture_rewrite_goldens.py --check    # diff against file only

The refactor protocol: capture BEFORE touching dedup/working_set, commit the
fixture, then refactor and let tests/test_rewrite_golden.py prove the bytes did
not move. Never regenerate to make a failing gate pass.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import rewrite_corpus as corpus  # noqa: E402

OUT = Path(__file__).with_name("golden_rewrite.json")


def main(argv: list[str]) -> int:
    records = corpus.all_records()
    payload = {
        "_meta": {
            "note": (
                "Provider-facing rewrite bodies for the working-set + dedup stages, "
                "in proxy order (WS then dedup). Captured from the pre-refactor "
                "implementations; see tests/test_rewrite_golden.py. Regenerate only "
                "for an intentional behaviour change."
            ),
            "stages": ["working_set", "dedup"],
            "variants": list(corpus.VARIANTS),
            "pinned": "sha256 of the final body + int/str stats (float stats excluded)",
        },
        "cases": records,
    }
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"

    if "--check" in argv:
        current = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
        if current == text:
            print(f"OK: {OUT.name} matches live behaviour ({len(records)} records)")
            return 0
        print(f"DIFF: {OUT.name} does not match live behaviour")
        return 1

    OUT.write_text(text, encoding="utf-8")
    evicting = sum(1 for r in records.values() if r["ws_stats"])
    stubbing = sum(1 for r in records.values() if r["dd_stats"])
    print(
        f"wrote {OUT} — {len(records)} records "
        f"({evicting} with WS eviction, {stubbing} with dedup stubs)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
