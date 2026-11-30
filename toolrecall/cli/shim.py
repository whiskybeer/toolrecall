"""CLI — ``toolrecall shim``: install, reconcile, check and remove the
``.pth`` read cache in Python venvs.

Modes: ``--install [--venv PATH | --all]``, ``--reconcile`` (only
``[shim].required_venvs``), ``--status`` (import probe from a neutral cwd and
content-drift check), ``--uninstall``. ``--all`` touches every discovered venv
and refuses to run non-interactively without ``--yes``. Venv discovery and the
drift fingerprint live in ``toolrecall.extras.venvs``.

Flags and output: ``docs/CLI.md``.
"""

import logging
import os
import sys

from toolrecall.cli import setup as _cli_setup

logger = logging.getLogger("toolrecall.cli")


def cmd_shim():
    """Install/uninstall/inspect the transparent cache shim (.pth) agent-agnostically.

    Modes:
      toolrecall shim --install                current venv only (back-compat)
      toolrecall shim --install --venv <path>  target one venv (root or bin/python)
      toolrecall shim --install --all          ⚠️ machine-wide: every discovered venv
      toolrecall shim --reconcile [--yes]      only [shim].required_venvs (hook-safe)
      toolrecall shim --status [--venv <path> | --all]
      toolrecall shim --uninstall [--venv <path> | --all]
      toolrecall shim --disable             persistent disable (marker file)
      toolrecall shim --enable              clear the persistent disable marker
    Any unrecognized flag prints usage and exits non-zero (no silent swallowing).
    """
    from toolrecall import venvs as venv_mod

    args = sys.argv[2:]

    def usage(exit_code: int = 1):
        print(
            "Usage: toolrecall shim [--install|--uninstall|--status|--reconcile"
            "|--disable|--enable] [--venv <path>|--all]"
        )
        print()
        print("  --install            Install .pth shim into a Python env")
        print("  --uninstall          Remove the .pth shim (leaves the package)")
        print("  --status             Report shim state")
        print("  --reconcile          Install into [shim].required_venvs only")
        print("                       (dry run unless --yes; safe for update hooks)")
        print("  --disable            Persistently disable the shim (marker file)")
        print("  --enable             Re-enable the shim (clear the disable marker)")
        print("  --venv <path>        Target a specific venv (root dir or its bin/python)")
        print("  --all                ⚠️  MACHINE-WIDE: every discovered venv.")
        print("                       Installs the package and patches open() in each one,")
        print("                       and can contaminate benchmark/measurement venvs.")
        print("                       See the “Machine-wide installs” section in docs/CLI.md.")
        print("  --yes / -y           Skip the opt-in confirmation prompt (default is NO)")
        print()
        print("Python-vs-bridge model:")
        print("  Python agents w/ own venv (Hermes, Codex, OpenCode): .pth shim in that venv")
        print("  Non-Python agents (Claude Code, Cursor, Cline): MCP bridge `toolrecall mcp`")
        sys.exit(exit_code)

    action = None
    target = None
    all_flag = False
    yes_flag = False
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("--install", "install"):
            action = "install"
        elif a in ("--uninstall", "uninstall"):
            action = "uninstall"
        elif a in ("--status", "status"):
            action = "status"
        elif a in ("--reconcile", "reconcile"):
            action = "reconcile"
        elif a in ("--disable", "disable"):
            action = "disable"
        elif a in ("--enable", "enable"):
            action = "enable"
        elif a in ("--venv", "-v"):
            if i + 1 >= len(args):
                print("Error: --venv requires a path argument")
                usage(2)
            target = args[i + 1]
            i += 1
        elif a in ("--all", "-a"):
            all_flag = True
        elif a in ("--yes", "-y"):
            yes_flag = True
        elif a in ("-h", "--help"):
            usage(0)
        else:
            print(f"Error: unknown shim flag: {a}")
            usage(2)
        i += 1

    if action is None:
        action = "status"  # bare `toolrecall shim` → status (back-compat)

    if action in ("disable", "enable"):
        # Global marker operations — independent of any venv target.
        import toolrecall.shim as shim_mod

        if action == "disable":
            if shim_mod.disable():
                print("✅ Shim DISABLED (persistent).")
                print(
                    "   Existing processes keep running as-is; new Python processes skip the shim."
                )
                print("   Re-enable with: toolrecall shim --enable")
                print(f"   Marker: {shim_mod._marker_path()}")
            else:
                print(f"⚠️  Could not write disable marker: {shim_mod._marker_path()}")
        else:
            if shim_mod.enable():
                print("✅ Shim ENABLED.")
                print("   New Python processes will apply the shim again.")
            else:
                print("⚠️  Could not clear the disable marker.")
        return

    def make_venv(path: str):
        """Resolve `path` (venv root OR its bin/python) to a Venv, or None."""
        p = os.path.expanduser(path)
        if os.path.isdir(p) and os.path.isfile(os.path.join(p, "pyvenv.cfg")):
            # venv root
            launcher = None
            bindir = os.path.join(p, "bin")
            if os.path.isdir(bindir):
                for name in sorted(os.listdir(bindir)):
                    if name.startswith("python3"):
                        full = os.path.join(bindir, name)
                        if os.access(full, os.X_OK):
                            launcher = full
                            break
            if not launcher:
                print(f"Error: no python launcher found in {p}/bin")
                return None
            sp = venv_mod._site_packages_of(launcher)
            if not sp:
                print(f"Error: could not resolve site-packages for {launcher}")
                return None
            return venv_mod.Venv(root=p, python=launcher, site_packages=sp)
        if os.path.isfile(p) and os.path.basename(p).startswith("python"):
            # direct python path
            root = os.path.dirname(os.path.dirname(p))
            sp = venv_mod._site_packages_of(p)
            if not sp:
                print(f"Error: could not resolve site-packages for {p}")
                return None
            return venv_mod.Venv(root=root, python=p, site_packages=sp)
        print(f"Error: not a venv root or python path: {path}")
        return None

    if action == "reconcile":
        from toolrecall.config import load_config

        patterns = list(load_config().shim_required_venvs)
        if not patterns:
            print("No [shim].required_venvs configured — nothing to reconcile.")
            return
        targets = venv_mod.required_venv_targets(patterns)
        import glob as _glob

        unmatched = [p for p in patterns if not _glob.glob(os.path.expanduser(p))]
        if not targets:
            print("⚠️  required_venvs matched no venv:")
            for p in patterns:
                print(f"   - {p}")
            sys.exit(1)
        remaining = []
        for v in targets:
            st = venv_mod.shim_status(v)
            healthy = st["applied"] and st["probe_ok"] and not st["drift"]
            if healthy:
                print(f"✅ {v.root}")
                continue
            if not yes_flag:
                print(f"❌ {v.root} — would install")
                remaining.append(v.root)
                continue
            print(f"… installing into {v.root}")
            venv_mod.ensure_shim(v)
            st = venv_mod.shim_status(v)
            if st["applied"] and st["probe_ok"] and not st["drift"]:
                print(f"✅ {v.root} (installed)")
            else:
                print(f"⚠️  {v.root} — still unhealthy")
                remaining.append(v.root)
        if unmatched:
            print("⚠️  patterns matched nothing:")
            for p in unmatched:
                print(f"   - {p}")
        if remaining:
            if not yes_flag:
                print("Dry run: pass --yes to install.")
            sys.exit(1)
        if unmatched:
            sys.exit(1)
        return

    current_env = None
    for p in sys.path:
        if p.endswith("site-packages") and os.path.isdir(p):
            # current interpreter's own venv
            py = sys.executable
            current_env = venv_mod.Venv(
                root=os.path.dirname(os.path.dirname(p)),
                python=py,
                site_packages=p,
            )
            break

    if target:
        v = make_venv(target)
        if v is None:
            sys.exit(2)
        targets = [v]
    elif all_flag:
        found = venv_mod.discover_python_venvs()
        if not found:
            print("No Python venvs discovered (other than toolrecall's own).")
            return
        print(f"Discovered {len(found)} venv(s):")
        for v in found:
            print(f"  {v.python}")
        targets = found
    else:
        if current_env is None:
            print("Error: could not find the current environment's site-packages")
            sys.exit(2)
        targets = [current_env]

    if action == "status":
        import toolrecall.shim as shim_mod

        if shim_mod._marker_disabled():
            print(f"⚠️  Shim globally DISABLED via marker: {shim_mod._marker_path()}")
            print("    Run `toolrecall shim --enable` to re-enable.\n")
        for v in targets:
            st = venv_mod.shim_status(v)
            ok = st["probe_ok"]
            pth = "present" if st["pth_present"] else "missing"
            pkg = "ok" if st["package_importable"] else "MISSING"
            icon = "✅" if ok else "❌"
            print(f"{icon} {v.root}")
            print(f"     python: {v.python}")
            print(
                f"     package: {pkg} | shim: {pth} | "
                f"applied: {'yes' if st['applied'] else 'no'} | "
                f"probe: {'pass' if ok else 'FAIL'}"
            )
            meta = st.get("version_metadata")
            skew = f"; metadata {meta}" if meta and meta != st["version_source"] else ""
            print(
                f"     version: {st['version_venv'] or '-'} (venv) vs "
                f"{st['version_source'] or '-'} (this install{skew})"
            )
            if st["drift"]:
                print(
                    "     shim modules: ⚠️  DRIFT — differ from this install "
                    "(pre-fix shim behaviour)"
                )
                print(f"     fix: toolrecall shim --install --venv {v.root} --yes")
            elif st["manifest_venv"] is None:
                print("     shim modules: not installed (nothing to converge)")
            else:
                print("     shim modules: in sync")
        return

    if action == "install":
        if all_flag:
            _cli_setup._announce_all(targets, "install")
            if not yes_flag:
                if not sys.stdin.isatty():
                    print(
                        "Refusing machine-wide install without --yes "
                        "(non-interactive stdin). Nothing was changed."
                    )
                    sys.exit(2)
                if not _cli_setup._confirm_all(targets, "install"):
                    print("Aborted — nothing was changed.")
                    sys.exit(1)
            yes_flag = True
        for v in targets:
            if not yes_flag and not os.environ.get("TOOLRECALL_NONINTERACTIVE"):
                if not _cli_setup._confirm_install(v):
                    print(f"  skipped (opt-out): {v.root}")
                    continue
            if venv_mod.ensure_shim(v):
                print(f"✅ Shim active in {v.root} (verified: import toolrecall.shim OK)")
            else:
                print(f"⚠️  Shim install FAILED in {v.root} — see diagnosis below")
                st = venv_mod.shim_status(v)
                if not st["package_importable"]:
                    print(
                        f"     `toolrecall` not importable in {v.python}; "
                        "install it (pip/uv) or check the venv is writable"
                    )
                elif not st["pth_present"]:
                    print(f"     could not write {v.site_packages}/tr_shim.pth")
                elif st["drift"]:
                    print(
                        "     shim modules still differ from this install "
                        f"(venv version: {st['version_venv'] or 'unknown'}) — "
                        "the venv may be read-only, or its copy was installed "
                        "out of band; reinstall it from this tree: "
                        f"pip install -e {os.path.dirname(os.path.dirname(venv_mod.__file__))}"
                    )
                else:
                    print(f"     import probe failed in {v.python}")
        return

    if action == "uninstall":
        if all_flag:
            _cli_setup._announce_all(targets, "uninstall")
            if not yes_flag:
                if not sys.stdin.isatty():
                    print(
                        "Refusing machine-wide uninstall without --yes "
                        "(non-interactive stdin). Nothing was changed."
                    )
                    sys.exit(2)
                if not _cli_setup._confirm_all(targets, "uninstall"):
                    print("Aborted — nothing was changed.")
                    sys.exit(1)
        for v in targets:
            if venv_mod.uninstall_shim(v):
                print(f"✅ Shim removed from {v.root}")
            else:
                print(f"⚠️  Could not remove shim from {v.root}")
