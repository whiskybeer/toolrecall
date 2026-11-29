"""Backwards-compatible alias for ``toolrecall.extras.updater``."""

import sys
from typing import TYPE_CHECKING

from toolrecall.extras import updater as _impl

if TYPE_CHECKING:
    from toolrecall.extras.updater import (  # noqa: F401
        _CHECK_TIMEOUT_S as _CHECK_TIMEOUT_S,
        _DEFAULT_INTERVAL_H as _DEFAULT_INTERVAL_H,
        _PIP_TIMEOUT_S as _PIP_TIMEOUT_S,
        _PYPI_URL as _PYPI_URL,
        _interval_seconds as _interval_seconds,
        _is_editable_install as _is_editable_install,
        _load_state as _load_state,
        _pip_cmd as _pip_cmd,
        _pip_index_args as _pip_index_args,
        _pipx_venv_root as _pipx_venv_root,
        _pypi_latest as _pypi_latest,
        _save_state as _save_state,
        _state_path as _state_path,
        _update_enabled as _update_enabled,
        _version_key as _version_key,
        apply_update as apply_update,
        check_for_update as check_for_update,
        mark_update_notified as mark_update_notified,
        pending_update_hint as pending_update_hint,
        run_status_cli as run_status_cli,
        run_update_cli as run_update_cli,
        update_status_line as update_status_line,
    )

# Populate module globals for callers using importlib.util.spec.loader.exec_module()
globals().update({k: v for k, v in vars(_impl).items() if not k.startswith("__")})

if __name__ in sys.modules:
    sys.modules[__name__] = _impl
