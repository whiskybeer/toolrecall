"""``Config`` properties for the normalizer, the OS shim, the Context Tracker and
the auto-updater.

- ``[norm]`` — ``sort_lists``, ``strip_strings`` (cache-key normalisation,
  ``toolrecall.normalizer``).
- ``[shim]`` — ``exclude_prefixes``, ``stub_ttl``, ``stub_max_consecutive``,
  ``required_venvs`` (also ``TOOLRECALL_SHIM_REQUIRED_VENVS``).
- ``[tracker]`` — ``persist_ttl``, ``ignore_read_prefixes``.
- ``[update]`` — ``enabled`` (``TOOLRECALL_UPDATE_CHECK``), ``index_url``,
  ``auto_apply`` (``TOOLRECALL_UPDATE_AUTO_APPLY``), ``check_interval_hours``.
"""

import os
from typing import TYPE_CHECKING, Any


class RuntimeConfigMixin:
    """Normalizer, OS shim, context tracker, and auto-updater properties for ``Config``."""

    if TYPE_CHECKING:

        @property
        def agent_home(self) -> str: ...

        @property
        def data_dir(self) -> str: ...

        def get(self, *keys: Any, default: Any = None) -> Any: ...

    # ─── Norm Properties ───────────────────────────────

    @property
    def norm_sort_lists(self) -> bool:
        """Sort lists of primitive types during normalization (default: True).
        Set False to preserve argument order (e.g. for positional args).
        Configured via [norm].sort_lists in toolrecall.toml.
        """
        return bool(self.get("norm", "sort_lists", default=True))

    @property
    def norm_strip_strings(self) -> bool:
        """Strip leading/trailing whitespace during normalization (default: True).
        Set False to preserve significant whitespace in string values.
        Configured via [norm].strip_strings in toolrecall.toml.
        """
        return bool(self.get("norm", "strip_strings", default=True))

    # ─── Shim Properties ────────────────────────────────

    @property
    def shim_exclude_prefixes(self) -> list:
        """Path prefixes to skip when the shim intercepts open() calls.

        Files matching these prefixes are read directly (bypassing the cache).
        Useful for internal infrastructure files that are rewritten constantly
        and never benefit from caching (e.g. Hermes /tmp/hermes-cwd-* files).

        Configured via [shim].exclude_prefixes in toolrecall.toml,
        or TOOLRECALL_SHIM_EXCLUDE_PREFIXES env var (comma-separated).

        Default: /proc, /sys, /dev (kernel virtual filesystems — generated
        live, so they can never produce a cache hit) plus the resolved agent
        home (control-plane files such as config.yaml, cron/jobs.json and plugin
        manifests, which never enter an LLM context). The security gate still
        applies to anything a *tool* reads via the daemon's cached_read — this
        list only governs the in-process shim.

        Empty list = bypass NOTHING (all open() calls go through the shim).
        """
        raw = self.get(
            "shim",
            "exclude_prefixes",
            default=None,
        )
        if raw is None:
            return self._default_shim_exclude_prefixes()
        if isinstance(raw, list):
            return raw
        return []

    def _default_shim_exclude_prefixes(self) -> list:
        """Kernel virtual filesystems plus the agent home.

        Agent-home reads are control plane: the shim already tags them
        ``source="shim"`` via ``shim._LIBRARY_DIR_MARKERS``, so they never count
        toward ``tokens_saved_to_llm`` — yet they still paid a daemon
        round-trip and an ``access_log`` row. On 2026-11-09 that was 25,952 of
        26,076 reads (99.5 %), driven by cron workers reloading their own
        manifests.

        Resolved through :attr:`agent_home` (AGENT_HOME →
        TOOLRECALL_AGENT_HOME → ``[paths].agent_home`` → ``~/.hermes``) and the
        product's own :attr:`data_dir` (TOOLRECALL_DATA_DIR →
        ``[paths].data_dir`` → ``~/.toolrecall``), so neither layout is
        hardcoded in the decision. A bare ``/`` is never added: it would skip
        every path and disable the shim. The trailing separator is the
        platform's (``os.sep``), because prefix matching is a plain
        ``str.startswith`` and a Windows path never starts with ``/``.

        Why the data dir is here too: ToolRecall's cron scripts rewrite their own
        state (feedback cursor, trend CSV, healthcheck state) every couple of
        minutes. Those reads can never cache-hit and were the dominant remaining
        IO noise once the agent home was excluded (measured 2026-11-13).
        """
        prefixes = ["/proc/", "/sys/", "/dev/"]
        for path in (self.agent_home, self.data_dir):
            clean = (path or "").rstrip("/\\")
            if clean and clean + os.sep not in prefixes:
                prefixes.append(clean + os.sep)
        return prefixes

    @property
    def shim_stub_ttl(self) -> float:
        """TTL (seconds) for the shim's unchanged-file stub, Lever 1.

        WHAT THIS TTL IS — and what it is NOT:

        It does NOT guard against stale disk content. Every shim cache hit
        is already re-validated against the file's mtime+size before it is
        served, so a stub can never reference different bytes than the disk
        holds. The TTL guards the AGENT-memory axis: a stub works by
        claiming "the agent already holds this content from an earlier
        read". Agent harnesses compact old tool results out of the context
        window; after compaction the stub references content the agent no
        longer has, which strands it for a recovery turn. The TTL bounds
        how old a "you already hold this" claim may be before ToolRecall
        stops trusting it and re-sends the full content.

        In short: mtime+size proves the DISK is current; the TTL bounds how
        much we trust the AGENT's memory. They are independent validators
        and both are required (disabling the TTL re-opens the
        read-then-compact-then-re-read stranding case).

        Tuning: higher = more measured savings, higher stranding risk after
        harness compactions; lower = more duplicate re-sends. The optimal
        value tracks the harness's compaction cadence — start at the 300s
        default and adjust from observed behavior. ``0`` disables stubbing
        entirely (cache still serves, just without the stub).

        Configured via [shim].stub_ttl in toolrecall.toml, or
        TOOLRECALL_SHIM_STUB_TTL env var (seconds). The MCP bridge stub
        deliberately keeps its own shorter TTL (60s) — append-only harnesses
        like Claude Code compact aggressively.
        """
        val = self.get("shim", "stub_ttl", default=300)
        try:
            v = float(val)
            return v if v >= 0 else 300.0
        except (TypeError, ValueError):
            return 300.0

    @property
    def shim_stub_max_consecutive(self) -> int:
        """Max consecutive stubs per path before forcing a full send (compaction armor). Default: 5.

        Configured via [shim].stub_max_consecutive in toolrecall.toml, or
        TOOLRECALL_SHIM_STUB_MAX_CONSECUTIVE env var.
        """
        val = self.get("shim", "stub_max_consecutive", default=5)
        try:
            v = int(val)
            return max(0, v)
        except (TypeError, ValueError):
            return 5

    # ─── Shim verification ──────────────────────────────

    @property
    def shim_required_venvs(self) -> list[str]:
        """Venv-root globs the shim MUST be applied to, or the shim counts as inactive.

        Verification only — this never installs anything. Without it a
        multi-venv host can only report "the shim works *somewhere*": the one
        interpreter that runs the agent may be bare while another venv is
        shimmed, and the aggregate probe reports ``active``. Observed
        2026-11-11 on the live box: 3 venvs discovered, the agent's toolchain
        venv shimmed, its runtime venv missing the package entirely, and
        ``toolrecall healthcheck`` green.

        Configured via ``[shim].required_venvs`` in toolrecall.toml (list of
        glob patterns matched against the venv ROOT via fnmatch), or
        ``TOOLRECALL_SHIM_REQUIRED_VENVS`` (os.pathsep-separated). Empty =
        aggregate behaviour (any working shim ⇒ active).
        """
        val = self.get("shim", "required_venvs", default=None)
        items: list[str] = []
        if isinstance(val, str):
            items = [p.strip() for p in val.replace(",", os.pathsep).split(os.pathsep)]
        elif isinstance(val, (list, tuple)):
            items = [str(p).strip() for p in val]
        env = (os.environ.get("TOOLRECALL_SHIM_REQUIRED_VENVS") or "").strip()
        if env:
            items.extend(p.strip() for p in env.split(os.pathsep))
        return [p for p in items if p]

    # ─── Context Tracker Properties ─────────────────────

    @property
    def tracker_persist_ttl(self) -> float:
        """How long a persisted tracker snapshot stays restorable, in seconds.

        Configured via [tracker].persist_ttl in toolrecall.toml, or
        TOOLRECALL_TRACKER_PERSIST_TTL env var (seconds). Default 21600
        (6 hours): long enough to survive a daemon restart / crash loop
        within one working day, short enough that a read set never
        describes a previous DAY's session — restoring yesterday's
        read set would report files as "clean in the agent's context"
        that the agent has not seen today (wrong drops).
        0 disables restore entirely (snapshot still written, state simply
        not read back — old behavior).

        Read-set mtimes are re-validated on restore regardless of TTL:
        a file modified after the snapshot is dropped from the read set.
        """
        val = self.get("tracker", "persist_ttl", default=21600)
        try:
            return float(val)
        except (TypeError, ValueError):
            return 21600.0

    @property
    def tracker_ignore_read_prefixes(self) -> list:
        """Path prefixes NEVER tracked as agent reads by the context tracker.

        Files matching these prefixes are counted by the file cache but are
        NOT added to the tracker's clean set. Daemon-side serve-through reads
        (agent session transcripts like ~/.hermes/webui/sessions/*.json, agent
        config/cache files) are never present in any agent context — tracking
        them poisoned the clean set and inflated potential-savings figures
        (~380MB of session JSONs observed on 2026-09-10).

        Configured via [tracker].ignore_read_prefixes in toolrecall.toml,
        or TOOLRECALL_TRACKER_IGNORE_PREFIXES env var (comma-separated).

        Default: agent session transcript dirs + the agent home data dirs
        (~/.hermes/webui, ~/.hermes/sessions, ~/.hermes/cache, plus any
        */webui/sessions path) + ToolRecall's own state dir (~/.toolrecall —
        the daemon/TUI/healthcheck read its own CSVs/DBs serve-through; that
        data is never in an agent context). Empty list = track everything
        (old behavior).
        """
        default = [
            "~/.hermes/webui/sessions/",
            "~/.hermes/webui/sessions.json",
            "~/.hermes/sessions/",
            "~/.hermes/cache/",
            "~/.toolrecall/",
            "*/webui/sessions/",
        ]
        raw = self.get(
            "tracker",
            "ignore_read_prefixes",
            default=default,
        )
        if isinstance(raw, list):
            prefixes = [str(p) for p in raw]
        else:
            # Config loader guarantees list (ENV_MAP _LIST_KEYS); a raw str
            # from a hand-edited TOML would otherwise silently disable the
            # entire ignore list.
            prefixes = [str(raw)] if str(raw).strip() else default
        # The tempdir is ephemeral working space (pytest tmp_path, e2e fixture
        # trees), never agent-session infra. When TMPDIR nests inside an
        # ignored prefix (Hermes scratch: TMPDIR=~/.hermes/cache/scratch under
        # ~/.hermes/cache/), every test/e2e read is silently untracked and
        # context_get_stats reads 0 — drop prefixes that contain gettempdir().
        try:
            import tempfile as _tempfile

            tmp = os.path.realpath(_tempfile.gettempdir())
            prefixes = [
                p for p in prefixes if not tmp.startswith(os.path.realpath(os.path.expanduser(p)))
            ]
        except (OSError, ValueError):
            pass
        return prefixes

    # ─── Update (auto-updater) Properties ───────────────

    @property
    def update_enabled(self) -> bool:
        """Auto-update check at CLI entry (default: True — opt OUT to disable).

        Configured via [update].enabled in toolrecall.toml.
        TOOLRECALL_UPDATE_CHECK env var overrides (0/false/no/off = disabled),
        matching the global env > TOML priority. Single source of truth:
        updater._update_enabled() delegates here.
        """
        env = os.environ.get("TOOLRECALL_UPDATE_CHECK")
        if env is not None:
            return env.strip().lower() not in ("0", "false", "no", "off")
        return bool(self.get("update", "enabled", default=True))

    @property
    def update_index_url(self) -> str | None:
        """Explicit package index for the auto-updater (F2 supply-chain pin).

        When set, upgrades are pinned to this URL; otherwise the env var
        TOOLRECALL_UPDATE_INDEX_URL applies; otherwise the official PyPI.
        Configured via [update].index_url in toolrecall.toml.
        """
        val = self.get("update", "index_url", default=None)
        return str(val).strip() if val else None

    @property
    def update_auto_apply(self) -> bool:
        """Install a newer release automatically when the CLI hook detects it.

        Default FALSE (review 2026-09): a compromised PyPI account must not
        mean silent code execution on every user's next CLI run. When False,
        the CLI hook prints the available version and the agent-facing hint
        channel announces it (updater.pending_update_hint) — installing is an
        explicit `toolrecall update`.
        TOOLRECALL_UPDATE_AUTO_APPLY env wins (matching env > TOML priority).
        """
        env = os.environ.get("TOOLRECALL_UPDATE_AUTO_APPLY")
        if env is not None:
            return env.strip().lower() in ("1", "true", "yes", "on")
        return bool(self.get("update", "auto_apply", default=False))

    @property
    def update_check_interval_hours(self) -> float:
        """Minimum hours between PyPI version checks (default: 24).

        A failed check still counts as checked — no hot-loop retries offline.
        Configured via [update].check_interval_hours in toolrecall.toml.
        """
        raw = self.get("update", "check_interval_hours", default=24)
        try:
            return max(float(raw), 0.0)
        except (TypeError, ValueError):
            return 24.0
