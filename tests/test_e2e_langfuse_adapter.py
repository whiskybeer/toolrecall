"""E2E test: Langfuse adapter against the REAL langfuse SDK (no network).

Runs only where langfuse is installed (repo venv: skipped). The SDK client is
initialized with fake keys and a dead export host — the exporter thread fails
harmlessly in the background; assertions read the in-process OTel span
attributes, which is exactly the payload the exporter would ship.

What this file exists for: the unit suite (test_langfuse_adapter.py) runs with
the SDK absent and monkeypatches _report_verdict away, so it can only test the
verdict shape. The SDK contract — metadata flattening, merge semantics, the
OTel attribute-count cap — can only be verified against the real thing
(langfuse 4.18.0 and 5.2.0 verified; see the adapter's module docstring).
"""

import json

import pytest

pytest.importorskip("langfuse", reason="langfuse not installed")

from toolrecall.cache import SCHEMA  # noqa: E402

LANGFUSE_ENV = {
    "LANGFUSE_PUBLIC_KEY": "pk-lf-e2e",
    "LANGFUSE_SECRET_KEY": "sk-lf-e2e",
    # Dead port on loopback — the exporter thread fails fast, nothing leaves
    # the process, no production surface is touched. LANGFUSE_BASE_URL is the
    # v5 SDK's live knob (LANGFUSE_HOST is deprecated and ignored by 5.2.0);
    # both are set so 4.x and 5.x route to the dead port.
    "LANGFUSE_BASE_URL": "http://127.0.0.1:9",
    "LANGFUSE_HOST": "http://127.0.0.1:9",
}


@pytest.fixture(autouse=True)
def _hermetic_env(monkeypatch):
    for key, value in LANGFUSE_ENV.items():
        monkeypatch.setenv(key, value)


@pytest.fixture(autouse=True)
def _reset_db_singleton(_isolated_toolrecall_env):
    """Same singleton reset as test_langfuse_adapter.py — per-test cache DB."""
    import toolrecall._db as dbmod

    dbmod._cached_config = None
    if getattr(dbmod, "_db_real", None) is not None:
        try:
            dbmod._db_real.close()
        except Exception:
            pass
        dbmod._db_real = None
    dbmod._init(SCHEMA)
    yield


@pytest.fixture()
def daemon_up(monkeypatch):
    import toolrecall.client as tr_client

    monkeypatch.setattr(tr_client, "daemon_running", lambda: True)


def _metadata_attrs(span) -> dict:
    """The `langfuse.observation.metadata.*` attributes on an active span."""
    return {
        key: value
        for key, value in span._otel_span.attributes.items()
        if key.startswith("langfuse.observation.metadata")
    }


def _attr_str(value) -> str:
    """SDK 4.18 stores attribute values raw; 5.x JSON-encodes them."""
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return value
    return parsed if isinstance(parsed, str) else value


def _verdict_json(attrs: dict) -> dict:
    raw = attrs.get("langfuse.observation.metadata.toolrecall")
    assert raw is not None, f"no toolrecall verdict in {attrs}"
    return json.loads(raw)


class TestRealSdkReporting:
    def test_cached_tool_miss_hit_hit_runs_once(self, daemon_up):
        from langfuse import get_client

        from toolrecall.adapters.langfuse import cached_tool

        client = get_client()
        calls = []

        @cached_tool(ttl=300)
        def search_web(query: str) -> dict:
            calls.append(query)
            return {"q": query, "hits": [1, 2, 3]}

        with client.start_as_current_observation(name="tool-call", as_type="tool") as span:
            search_web("billing docs")  # miss
            assert _verdict_json(_metadata_attrs(span))["hit"] is False

        with client.start_as_current_observation(name="tool-call-2", as_type="tool") as span2:
            search_web("billing docs")  # hit
            search_web("billing docs")  # hit again
            verdict = _verdict_json(_metadata_attrs(span2))
        assert verdict["hit"] is True
        assert calls == ["billing docs"]  # one real execution, two served

    def test_verdict_merges_with_user_metadata(self, daemon_up):
        from langfuse import get_client

        client = get_client()
        with client.start_as_current_observation(
            name="agent-turn",
            as_type="span",
            metadata={"user_key": "KEEP_ME", "step": "retrieval"},
        ) as span:
            from toolrecall.adapters.langfuse import _report_verdict

            _report_verdict({"hit": True, "key": "3f9c2ab1e7d0"})
            attrs = _metadata_attrs(span)

        assert _attr_str(attrs["langfuse.observation.metadata.user_key"]) == "KEEP_ME"
        assert _attr_str(attrs["langfuse.observation.metadata.step"]) == "retrieval"
        assert _verdict_json(attrs)["hit"] is True

    def test_no_active_span_is_silent(self, daemon_up):
        """No active observation → no exception, tool result unchanged."""
        from toolrecall.adapters.langfuse import cached_tool

        @cached_tool(ttl=300)
        def add(a: int, b: int) -> int:
            return a + b

        assert add(1, 2) == 3
        assert add(1, 2) == 3  # cache still works without a span

    def test_slot_cap_skips_verdict(self, daemon_up):
        """A span at the OTel attribute limit: the adapter must skip its own
        write (logged) instead of writing a verdict that silently disappears.

        Overflow semantics differ by SDK and both are fine for the invariant:
        4.18 — plain OTel evicts the OLDEST attribute on overflow; 5.x — the
        langfuse SDK pre-drops NEW metadata keys from the tail (start here
        survives). Either way the verdict must not land at a full span.
        """
        from langfuse import get_client

        client = get_client()
        with client.start_as_current_observation(
            name="full", as_type="span", metadata={"start": "S"}
        ) as span:
            # Overfill: the SDK starts dropping metadata keys once the span is
            # at its attribute limit (default 128).
            client.update_current_span(metadata={f"k{i}": i for i in range(200)})
            from toolrecall.adapters.langfuse import _report_verdict

            _report_verdict({"hit": True, "key": "slotprobe"})
            attrs = _metadata_attrs(span)

        assert "langfuse.observation.metadata.toolrecall" not in attrs
