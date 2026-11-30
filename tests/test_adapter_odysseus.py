"""Odysseus adapter: the install_* hooks must not claim to cache anything.

``install_agent_cache()`` and ``install_mcp_cache()`` used to log
"cache installed" while patching nothing, and the docs presented them as the
way to enable caching. They now warn; the decorators are what works.
"""

from __future__ import annotations

import pytest

from toolrecall.adapters import odysseus


@pytest.mark.parametrize(
    "call",
    [lambda: odysseus.install_agent_cache(), lambda: odysseus.install_mcp_cache(object())],
)
def test_install_hooks_warn_that_nothing_is_patched(call):
    with pytest.warns(RuntimeWarning, match="does not patch Odysseus"):
        call()


def test_decorators_are_the_documented_path():
    assert callable(odysseus.cached_tool)
    assert callable(odysseus.cached_async_tool)
