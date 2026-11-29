"""Archived working-set blobs and spill files are owner-only; pointers name no agent tool."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from toolrecall import spill
from toolrecall import working_set as ws

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")


def _mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


def test_archived_blob_and_new_dir_are_owner_only(tmp_path: Path):
    old = os.umask(0o022)
    try:
        root = tmp_path / "ws_evicted"
        saved = ws._archive_evicted_text(root, "SECRET=abc\n" * 50)
    finally:
        os.umask(old)
    assert saved is not None
    assert _mode(root) == 0o700
    assert _mode(Path(saved)) == 0o600
    assert Path(saved).read_text(encoding="utf-8") == "SECRET=abc\n" * 50
    assert [p.name for p in root.iterdir()] == [Path(saved).name]  # no temp file left


def test_existing_dir_mode_is_left_alone(tmp_path: Path):
    root = tmp_path / "shared"
    root.mkdir(mode=0o755)
    os.chmod(root, 0o755)
    saved = ws._archive_evicted_text(root, "x" * 100)
    assert _mode(root) == 0o755
    assert saved is not None and _mode(Path(saved)) == 0o600


def test_spill_file_is_owner_only(tmp_path: Path):
    out = spill._write_spill_file(
        tmp_path / "spilled", tool_name="terminal", node_id="abc123", content="TOKEN=1\n"
    )
    assert out is not None
    assert _mode(out) == 0o600
    assert _mode(tmp_path / "spilled") == 0o700


def test_pointers_do_not_name_an_agent_specific_tool():
    texts = [
        ws.pointer_for_superseded_file("/repo/a.py", 100),
        ws.pointer_for_ephemeral("terminal", "ls", 100, saved_path="/x/blob.txt"),
    ]
    for t in texts:
        assert "read_file" not in t
        assert ws.POINTER_MARKER in t


def test_shim_non_context_dirs_match_root_prefixes_only():
    from toolrecall import shim

    assert shim._is_non_context_path("/etc/hosts")
    assert shim._is_non_context_path("/opt/tool/lib/x.py")
    assert shim._is_non_context_path("/home/u/.cargo/bin/rg")
    assert not shim._is_non_context_path("/home/u/app/etc/settings.py")
    assert not shim._is_non_context_path("/srv/project/opt/module.py")
