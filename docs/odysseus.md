# ToolRecall + Odysseus Integration

Tool caching for the [Odysseus AI workspace](https://github.com/pewdiepie-archdaemon/odysseus).

## Setup

```bash
pip install toolrecall
```

## Tool Cache (decorators)

**What works:** the decorators below, and registering `toolrecall mcp` as an
MCP server in Odysseus (its agents then get ToolRecall's cached tools).
`install_agent_cache()` and `install_mcp_cache()` are placeholders: they patch
nothing and emit a `RuntimeWarning`.

```python
from toolrecall.adapters.odysseus import cached_tool, cached_async_tool

@cached_tool(ttl=300)
def search_web(query: str) -> str:
    return external_api_call(query)  # runs only on a cache miss

@cached_async_tool(ttl=600)
async def fetch_data(url: str) -> dict:
    return await http_get(url)
```

Results are cached per function name + arguments. Decorate read-only tools
only: within the TTL a cached call is not executed again.

## Via the MCP bridge

Register `toolrecall mcp` as an MCP server in Odysseus. Its agents can then use
ToolRecall's cached `read_file`, `terminal` and `docs_search` tools, and any
servers you pool through the [MCP multiplexer](MCP_MULTIPLEXER.md).

## Not implemented

`install_agent_cache()` (wrap `execute_tool_block`) and
`install_mcp_cache(mgr)` (wrap `McpManager`) exist but patch nothing; they emit
a `RuntimeWarning`. Use the decorators or the MCP bridge.

## Key Properties

- **Graceful bypass:** Daemon not running → all calls pass through, no crash
- **Namespace isolation:** `odysseus` — keys never collide with other adapters
- **Async-safe:** Matching async/sync decorators
- **No new deps:** Uses `toolrecall.cache` — already installed with the package
