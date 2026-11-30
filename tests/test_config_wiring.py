"""Config keys that used to be accepted but never read are now applied.

`[log]` (file/level/max_days), `[nginx]` (site_name/domain/ssl/ssl_cert/
ssl_key) and `[cache].skill_ttl` were in the loader schema and the shipped
config, but no code read them. These tests pin the wiring.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from toolrecall.cli.daemon import _render_nginx_config

_ROOT = Path(__file__).resolve().parent.parent


# ── [log] ───────────────────────────────────────────────────────────────────


def test_log_section_is_known_to_the_loader():
    from toolrecall.config import Config

    assert Config._KNOWN["log"] == frozenset({"file", "level", "max_days"})


def test_setup_from_config_applies_log_table(tmp_path, monkeypatch):
    from toolrecall import logging_setup

    for var in ("TOOLRECALL_LOG_FILE", "TOOLRECALL_LOG_LEVEL", "TOOLRECALL_LOG_MAX_DAYS"):
        monkeypatch.delenv(var, raising=False)
    target = tmp_path / "custom" / "tr.log"

    class _Cfg:
        def get(self, section, key, default=None):
            return {"file": str(target), "level": "warning", "max_days": 3}.get(key, default)

    logging_setup.reset_logging()
    try:
        handler = logging_setup.setup_from_config(_Cfg())
        assert handler is not None
        assert Path(handler.baseFilename) == target
        assert handler.backupCount == 3
        import logging

        assert logging.getLogger("toolrecall").level == logging.WARNING
    finally:
        logging_setup.reset_logging()


def test_env_still_wins_over_log_table(tmp_path, monkeypatch):
    from toolrecall.logging_setup import resolve_log_file

    monkeypatch.setenv("TOOLRECALL_LOG_FILE", str(tmp_path / "env.log"))
    assert resolve_log_file(str(tmp_path / "cfg.log")) == str(tmp_path / "env.log")
    monkeypatch.delenv("TOOLRECALL_LOG_FILE")
    assert resolve_log_file(str(tmp_path / "cfg.log")) == str(tmp_path / "cfg.log")


def test_logs_command_reads_the_configured_file(tmp_path):
    """`toolrecall logs` used to hard-code ~/.toolrecall/logs/toolrecall.log."""
    log = tmp_path / "elsewhere.log"
    log.write_text("2026-11-30 10:00:00 INFO toolrecall.x marker-line\n")
    env = dict(os.environ, TOOLRECALL_LOG_FILE=str(log), PYTHONPATH=str(_ROOT))
    out = subprocess.run(
        [sys.executable, "-m", "toolrecall", "logs", "-n", "5"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert "marker-line" in out.stdout, out.stdout + out.stderr


# ── [nginx] ─────────────────────────────────────────────────────────────────


def test_nginx_plain_http_uses_domain_site_and_port():
    out = _render_nginx_config(
        site_name="tr", domain="cache.example.org", port=9000, ssl=False, ssl_cert="", ssl_key=""
    )
    assert "server_name cache.example.org;" in out
    assert "location /tr/ {" in out
    assert "proxy_pass http://127.0.0.1:9000/;" in out
    assert "listen 443" not in out


def test_nginx_ssl_adds_https_server_and_redirect():
    out = _render_nginx_config(
        site_name="toolrecall",
        domain="cache.example.org",
        port=8569,
        ssl=True,
        ssl_cert="/c/full.pem",
        ssl_key="/c/key.pem",
    )
    assert "listen 443 ssl;" in out
    assert "ssl_certificate /c/full.pem;" in out
    assert "ssl_certificate_key /c/key.pem;" in out
    assert "return 301 https://$host$request_uri;" in out


@pytest.mark.parametrize(
    "toml",
    [
        '[nginx]\nsite_name = "../etc"\n',
        '[nginx]\ndomain = "x; include /etc/passwd"\n',
    ],
)
def test_nginx_rejects_injection(tmp_path, toml):
    cfg = tmp_path / "toolrecall.toml"
    cfg.write_text(toml)
    env = dict(os.environ, TOOLRECALL_CONFIG=str(cfg), HOME=str(tmp_path), PYTHONPATH=str(_ROOT))
    out = subprocess.run(
        [sys.executable, "-m", "toolrecall", "nginx"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert out.returncode == 1, out.stdout + out.stderr
    assert not list((tmp_path / ".toolrecall").glob("nginx-*.conf"))


# ── [cache].skill_ttl ───────────────────────────────────────────────────────


@pytest.fixture
def skill(tmp_path, monkeypatch):
    from toolrecall.caching import files as files_mod

    base = tmp_path / "skills"
    sdir = base / "cat" / "demo"
    sdir.mkdir(parents=True)
    (sdir / "SKILL.md").write_text("# demo\n")
    (sdir / "extra.md").write_text("linked\n")
    old = time.time() - 3600
    for f in sdir.iterdir():
        os.utime(f, (old, old))
    files_mod._skill_cache.pop("demo", None)
    yield files_mod, str(base), sdir
    files_mod._skill_cache.pop("demo", None)


def _with_skill_ttl(monkeypatch, files_mod, ttl):
    real = files_mod.load_config

    def fake():
        cfg = real()
        orig_get = cfg.get

        def get(*keys, default=None):
            if keys == ("cache", "skill_ttl"):
                return ttl
            return orig_get(*keys, default=default)

        cfg.get = get
        return cfg

    monkeypatch.setattr(files_mod, "load_config", fake)


def test_skill_cached_until_changed_by_default(skill, monkeypatch):
    files_mod, base, _ = skill
    _with_skill_ttl(monkeypatch, files_mod, -1)
    assert files_mod.cached_skill("demo", [base])["cached"] is False
    assert files_mod.cached_skill("demo", [base])["cached"] is True


def test_deleting_a_skill_file_invalidates(skill, monkeypatch):
    """An old-mtime removal never moved max(mtime); file_count catches it."""
    files_mod, base, sdir = skill
    _with_skill_ttl(monkeypatch, files_mod, -1)
    files_mod.cached_skill("demo", [base])
    (sdir / "extra.md").unlink()
    res = files_mod.cached_skill("demo", [base])
    assert res["cached"] is False
    assert "linked" not in res["content"]


def test_skill_ttl_zero_never_caches(skill, monkeypatch):
    files_mod, base, _ = skill
    _with_skill_ttl(monkeypatch, files_mod, 0)
    files_mod.cached_skill("demo", [base])
    assert files_mod.cached_skill("demo", [base])["cached"] is False


def test_positive_skill_ttl_expires(skill, monkeypatch):
    files_mod, base, _ = skill
    _with_skill_ttl(monkeypatch, files_mod, 60)
    files_mod.cached_skill("demo", [base])
    assert files_mod.cached_skill("demo", [base])["cached"] is True
    real_time = time.time
    monkeypatch.setattr(files_mod.time, "time", lambda: real_time() + 120)
    assert files_mod.cached_skill("demo", [base])["cached"] is False


# ── ports ───────────────────────────────────────────────────────────────────


def test_nginx_exits_cleanly_on_non_numeric_forward_port(tmp_path):
    env = dict(
        os.environ,
        TOOLRECALL_FORWARD_PORT="eighty",
        HOME=str(tmp_path),
        PYTHONPATH=str(_ROOT),
    )
    out = subprocess.run(
        [sys.executable, "-m", "toolrecall", "nginx"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert out.returncode == 1
    assert "not a port number" in out.stdout
    assert "Traceback" not in out.stderr


def test_default_ports_do_not_collide():
    """Debug server, network daemon and the Warp bench rig share one machine."""
    import re

    debug = int(
        re.search(r"port: int = (\d+)", (_ROOT / "toolrecall/proxy/debug.py").read_text())[1]
    )
    network = int(
        re.search(
            r'"network", "port", default=(\d+)',
            (_ROOT / "toolrecall/config/network.py").read_text(),
        )[1]
    )
    bench = (_ROOT / "bench/setup_warp_bench.sh").read_text()
    rig = {int(m) for m in re.findall(r"BENCH_(?:PROXY|EDGE)_PORT:-(\d+)", bench)}
    taken = {8568, 8569, 8571} | rig  # IPC, forward proxy, Warp edge + bench rig
    assert debug not in taken | {network}, (debug, network, rig)
    assert network not in taken, (network, rig)
