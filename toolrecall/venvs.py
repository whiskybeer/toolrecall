"""Backwards-compatible alias for ``toolrecall.extras.venvs``.

The implementation moved to ``toolrecall/extras/`` (optional parts the core
never imports). This module keeps the old import path working:
``toolrecall shim`` and ``toolrecall setup`` still import it under this name.

How: on import it replaces itself in ``sys.modules`` with the real module, so
attribute access and monkeypatching hit the implementation (it is a library,
not runnable). The ``TYPE_CHECKING``
block only re-declares names for type checkers. Add new code to
``toolrecall.extras.venvs``, never here.
"""

import sys
from typing import TYPE_CHECKING

from toolrecall.extras import venvs as _impl

if TYPE_CHECKING:
    from toolrecall.extras.venvs import (  # noqa: F401
        Venv as Venv,
        _AGENT_ROOT_HINTS as _AGENT_ROOT_HINTS,
        _LEGACY_OVERLAY_PTH as _LEGACY_OVERLAY_PTH,
        _OVERLAY_PTH as _OVERLAY_PTH,
        _SHIM_MANIFEST_FILES as _SHIM_MANIFEST_FILES,
        _SKIP_DIRNAMES as _SKIP_DIRNAMES,
        _candidate_pythons_from_home as _candidate_pythons_from_home,
        _importable as _importable,
        _install_toolrecall as _install_toolrecall,
        _installed_version as _installed_version,
        _is_toolrecall_own as _is_toolrecall_own,
        _manifest_of as _manifest_of,
        _metadata_version as _metadata_version,
        _migrate_overlay_pth as _migrate_overlay_pth,
        _overlay_into as _overlay_into,
        _probe_env as _probe_env,
        _pth_source as _pth_source,
        _python_from_running_procs as _python_from_running_procs,
        _read_bytes as _read_bytes,
        _real as _real,
        _running_manifest as _running_manifest,
        _running_version as _running_version,
        _shim_applied as _shim_applied,
        _site_packages_of as _site_packages_of,
        _source_root as _source_root,
        _venv_manifest as _venv_manifest,
        _venv_root_of as _venv_root_of,
        discover_python_venvs as discover_python_venvs,
        ensure_shim as ensure_shim,
        required_venv_targets as required_venv_targets,
        shim_status as shim_status,
        uninstall_shim as uninstall_shim,
    )

# Populate module globals for callers using importlib.util.spec.loader.exec_module()
globals().update({k: v for k, v in vars(_impl).items() if not k.startswith("__")})

if __name__ in sys.modules:
    sys.modules[__name__] = _impl
