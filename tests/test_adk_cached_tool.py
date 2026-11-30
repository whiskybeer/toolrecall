"""Correctness tests for the Google ADK ``@cached_tool`` adapter.

Regression tests for five defects found by an ADK agent benchmark:

1. write tools were cached (the write was skipped, later reads went stale)
2. ``ToolContext`` was stringified into the key (address → never a hit)
3. tools with the same name in different modules shared cache entries
4. a hit returned a different type than the miss (tuple→list, dataclass→str)
5. positional vs keyword calls produced different keys

A dict-backed fake replaces the SQLite cache and the daemon ping, so these
run in the plain unit gate with no daemon and no google-adk.
"""

import dataclasses

import pytest

from toolrecall.adapters import google_adk


class FakeCache:
    def __init__(self):
        self.rows: dict[str, str] = {}
        self.invalidations = 0

    def check(self, server, tool, arguments=None, ttl=None, scope="local"):
        import json

        key = f"{server}|{tool}|{json.dumps(arguments, sort_keys=True)}"
        if key in self.rows:
            return {"cached": True, "data": self.rows[key], "key": key}
        return {"cached": False, "key": key}

    def store(self, key, server, tool, arguments, data, ttl=None, etag=None):
        self.rows[key] = data

    def invalidate(self, server):
        self.invalidations += 1
        self.rows = {k: v for k, v in self.rows.items() if not k.startswith(f"{server}|")}


@pytest.fixture
def cache(monkeypatch):
    fake = FakeCache()
    monkeypatch.setattr(google_adk, "cached_mcp_check", fake.check)
    monkeypatch.setattr(google_adk, "cached_mcp_store", fake.store)
    monkeypatch.setattr(google_adk, "invalidate_mcp_server", fake.invalidate)
    monkeypatch.setattr(google_adk, "_daemon_up", lambda: True)
    return fake


class FakeState:
    """Minimal stand-in for ADK's State (to_dict + item assignment)."""

    def __init__(self):
        self.d = {}

    def to_dict(self):
        return dict(self.d)

    def __setitem__(self, k, v):
        self.d[k] = v


class ToolContext:  # name matters: the adapter detects the context by annotation
    def __init__(self):
        self.state = FakeState()


# ---- 1. writes are never cached; they invalidate cached reads ----------


def test_write_tool_always_runs_and_invalidates_reads(cache):
    store = {"v": "old"}
    reads = [0]

    @google_adk.cached_tool
    def read_value() -> str:
        reads[0] += 1
        return store["v"]

    writes = [0]

    @google_adk.cached_tool
    def apply_fix(new: str) -> str:
        writes[0] += 1
        store["v"] = new
        return "patched"

    assert read_value() == "old"
    assert read_value() == "old" and reads[0] == 1  # cached
    assert apply_fix("new") == "patched"
    assert apply_fix("new") == "patched"
    assert writes[0] == 2, "an identical write must still execute"
    assert read_value() == "new", "read after a write must not be stale"
    assert cache.invalidations == 2


def test_read_only_override(cache):
    calls = [0]

    @google_adk.cached_tool(read_only=True)
    def apply_template(x: int) -> int:  # write-looking name, but pure
        calls[0] += 1
        return x

    apply_template(1)
    apply_template(1)
    assert calls[0] == 1

    @google_adk.cached_tool(read_only=False)
    def get_counter() -> int:  # read-looking name, but not cacheable
        calls[0] += 1
        return calls[0]

    a, b = get_counter(), get_counter()
    assert a != b


def test_write_only_invalidates_its_own_scope(cache):
    calls = {"issue": 0, "file": 0}

    @google_adk.cached_tool(scope="tracker")
    def get_issue(i: int) -> int:
        calls["issue"] += 1
        return i

    @google_adk.cached_tool
    def read_file(p: str) -> str:
        calls["file"] += 1
        return p

    @google_adk.cached_tool
    def apply_fix(p: str) -> str:
        return "ok"

    get_issue(1), read_file("a")
    apply_fix("a")
    get_issue(1), read_file("a")
    assert calls == {"issue": 1, "file": 2}, "tracker survives, default scope is dropped"

    @google_adk.cached_tool(scope="tracker")
    def close_issue(i: int) -> str:
        return "closed"

    close_issue(1)
    get_issue(1)
    assert calls["issue"] == 2, "a write in the same scope drops it"


# ---- 2. ToolContext is not part of the key; state writes replay --------


def test_tool_context_not_in_key_and_state_replayed(cache):
    calls = [0]

    @google_adk.cached_tool
    def get_issue(issue_id: int, tool_context: ToolContext) -> dict:
        calls[0] += 1
        tool_context.state["last_issue"] = issue_id
        return {"id": issue_id}

    c1, c2 = ToolContext(), ToolContext()  # different objects → different repr
    assert get_issue(42, tool_context=c1) == {"id": 42}
    assert get_issue(42, tool_context=c2) == {"id": 42}
    assert calls[0] == 1, "second call must be a hit despite a new context object"
    assert c1.state.d == {"last_issue": 42}
    assert c2.state.d == {"last_issue": 42}, "hit must replay the state write"
    assert all("object at 0x" not in k for k in cache.rows)


def test_context_detected_by_annotation_not_name(cache):
    calls = [0]

    @google_adk.cached_tool
    def get_thing(x: int, ctx: ToolContext) -> int:
        calls[0] += 1
        return x

    get_thing(1, ToolContext())
    get_thing(1, ToolContext())
    assert calls[0] == 1


# ---- 3. same name in different modules must not collide ----------------


def test_same_name_different_function_no_collision(cache):
    def make(tag):
        def search(q: str) -> str:
            return f"{tag}:{q}"

        search.__module__ = f"pkg_{tag}"
        return google_adk.cached_tool(search)

    a, b = make("a"), make("b")
    assert a(q="x") == "a:x"
    assert b(q="x") == "b:x"


# ---- 4. a hit has the same type as a miss ------------------------------


@dataclasses.dataclass
class Point:
    x: int


@pytest.mark.parametrize(
    "value",
    [(1, 2), Point(1), b"hi", {1: "a"}, {"k": (1, 2)}, {1, 2}],
    ids=["tuple", "dataclass", "bytes", "int-keys", "nested-tuple", "set"],
)
def test_non_roundtrippable_result_not_cached(cache, value):
    calls = [0]

    @google_adk.cached_tool
    def get_value() -> object:
        calls[0] += 1
        return value

    first, second = get_value(), get_value()
    assert first == value and second == value
    assert type(second) is type(first)
    assert calls[0] == 2 and not cache.rows


@pytest.mark.parametrize("value", ["s", 1, 1.5, True, None, [1, "a"], {"a": {"b": [1]}}])
def test_roundtrippable_result_cached(cache, value):
    calls = [0]

    @google_adk.cached_tool
    def get_value() -> object:
        calls[0] += 1
        return value

    assert get_value() == value and get_value() == value
    assert calls[0] == 1


def test_non_json_state_delta_not_cached(cache):
    calls = [0]

    @google_adk.cached_tool
    def get_x(tool_context: ToolContext) -> int:
        calls[0] += 1
        tool_context.state["t"] = (1, 2)
        return 1

    get_x(ToolContext())
    get_x(ToolContext())
    assert calls[0] == 2


# ---- 5. positional / keyword / default calls share one key -------------


def test_positional_keyword_and_default_share_key(cache):
    calls = [0]

    @google_adk.cached_tool
    def search_docs(q: str, limit: int = 10) -> str:
        calls[0] += 1
        return q

    search_docs("z")
    search_docs(q="z")
    search_docs("z", 10)
    search_docs(q="z", limit=10)
    assert calls[0] == 1
    search_docs("z", 11)
    assert calls[0] == 2


def test_unserializable_argument_bypasses_cache(cache):
    calls = [0]

    @google_adk.cached_tool
    def get_len(obj: object) -> int:
        calls[0] += 1
        return 1

    get_len(object())
    get_len(object())
    assert calls[0] == 2 and not cache.rows


def test_bad_call_raises_real_error(cache):
    @google_adk.cached_tool
    def get_one(a: int) -> int:
        return a

    with pytest.raises(TypeError):
        get_one()


# ---- async + daemon down -------------------------------------------------


def test_async_tool_cached_and_write_invalidates(cache):
    import asyncio

    calls = [0]

    @google_adk.cached_tool
    async def get_n(i: int) -> int:
        calls[0] += 1
        return i

    @google_adk.cached_tool
    async def delete_item(i: int) -> str:
        return "gone"

    async def run():
        await get_n(1)
        await get_n(1)
        assert calls[0] == 1
        await delete_item(1)
        await get_n(1)
        assert calls[0] == 2

    asyncio.run(run())


def test_daemon_down_runs_live_and_never_touches_cache(monkeypatch, cache):
    monkeypatch.setattr(google_adk, "_daemon_up", lambda: False)
    calls = [0]

    @google_adk.cached_tool
    def get_a() -> int:
        calls[0] += 1
        return 1

    @google_adk.cached_tool
    def drop_b() -> int:
        return 1

    get_a()
    get_a()
    drop_b()
    assert calls[0] == 2 and not cache.rows and cache.invalidations == 0


def test_metadata_preserved_and_signature_visible_to_adk(cache):
    import inspect

    @google_adk.cached_tool
    def get_issue(issue_id: int, tool_context: ToolContext) -> dict:
        """Fetch an issue."""
        return {}

    assert get_issue.__name__ == "get_issue" and get_issue.__doc__ == "Fetch an issue."
    assert list(inspect.signature(get_issue).parameters) == ["issue_id", "tool_context"]
