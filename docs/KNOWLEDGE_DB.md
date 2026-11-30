# ToolRecall Knowledge DB — FTS5 Knowledge Base

ToolRecall ships with an embedded **SQLite FTS5 knowledge base** — a zero-dependency,
no-embedding, no-GPU alternative to vector databases for agent knowledge retrieval.

- 🔍 **Full-text search** via FTS5 + BM25 ranking
- 🌍 **Porter stemming** (English + unicode61 for German/CJK)
- 🏷️ **Multi-source** with `source` field for filtered search
- 🔗 **MCP-native** — query via `docs_search()` from any MCP client
- 💾 **Zero external deps** — stdlib only (sqlite3, hashlib)

---

## Quick Start

```bash
# Index Hermes memory stores (MEMORY.md + USER.md)
toolrecall index-memory

# Index an Obsidian vault
toolrecall index-dir ~/Documents/Obsidian\\ Vault

# Index with custom source label
toolrecall index-dir --source my-notes ~/wiki

# Full re-index (skills + scripts + configured sources)
toolrecall index
```

---

## Query Syntax

### Via Python

```python
from toolrecall.docs import docs_search, docs_get_page

# Simple search
print(docs_search("WAF", source="hermes-memory"))

# Across all sources
print(docs_search("deployment"))

# Get a specific page by path
page = docs_get_page("MEMORY.md#fea181d198f6", source="hermes-memory")
```

### Via MCP (from any agent)
```python
mcp_toolrecall_docs_search(query="WAF", source="hermes-memory")
mcp_toolrecall_docs_get_page(path="MEMORY.md#fea181d198f6", source="hermes-memory")
```

There is no HTTP endpoint for the knowledge DB; use the MCP tools or the
Python functions.

---

## Sources

Every page is tagged with a `source` field. This lets you scope searches
and keep different knowledge bases cleanly separated.

| Source | Description | CLI Command |
|--------|-------------|-------------|
| `hermes-memory` | MEMORY.md + USER.md (§-delimited) | `toolrecall index-memory` |
| `obsidian` | Obsidian vault (all .md files) | `toolrecall index-dir ~/vault` |
| `my-wiki` | Custom wiki directory | `toolrecall index-dir --source my-wiki ~/wiki` |
| *dir basename* | Default source for `index-dir` | auto |

---

## Configuring Knowledge Sources

In `~/.config/toolrecall/toolrecall.toml`, add your knowledge sources:

```toml
# Indexed on every `toolrecall index`:
[[sources.knowledge]]
path = "~/Documents/Obsidian Vault"
source = "obsidian"
extensions = [".md"]

[[sources.knowledge]]
path = "~/projects/my-wiki"
source = "my-wiki"
extensions = [".md", ".txt"]

# Hermes memory auto-indexing:
[sources.memory]
enabled = true
```

---

## Index Freshness

The FTS index is a projection of your sources and can go stale as files
change. Since v0.8.20 the index is **self-healing**:

- Every indexing run (`toolrecall index`, `index-dir`, `index-memory`) stamps
  a `last_index` timestamp into the database (`index_meta` table).
- When `docs_search()` runs against an index older than `[docs].index_ttl`
  (default: 86400 s = daily), a background thread re-indexes automatically.
  The current query is **never blocked** — it answers from the existing
  index; the refresh improves the next one.
- Concurrent searches never spawn parallel re-index runs (single-flight lock).

```toml
[docs]
index_ttl = 86400   # seconds; 0 disables auto-refresh entirely
```

Env override: `TOOLRECALL_DOCS_INDEX_TTL`.

**Safety guard:** with no sources configured, the default scan set is a
**curated, bounded** pair: `<agent_home>/memories` and `<agent_home>/skills`
(resolved from the agent home: `AGENT_HOME` → `TOOLRECALL_AGENT_HOME` →
`[paths].agent_home` → `~/.hermes`) — never the entire home directory. (Historically the
default *was* `$HOME`, which produced a multi-GB junk-filled DB; that default
was removed.) An explicitly *empty* `scan_dirs = []` disables auto-refresh
entirely.

---

## Architecture

```mermaid
flowchart TB
    subgraph DB["ToolRecall Knowledge DB — SQLite FTS5, WAL mode"]
        PAGES[("pages")]
        FTS[("pages_fts")]
        PAGES -- "triggers" --> FTS
    end

    PAGES["source | path | title | content | url"]
    FTS["MATCH | BM25 | Porter | unicode61"]

    PY["Python import\ndocs_search()"]
    MCP["MCP tools\ndocs_search / docs_get_page"]

    PY --> DB
    MCP --> DB
```

**FTS5 Triggers:** `AFTER INSERT`/`UPDATE`/`DELETE` on `pages` auto-sync `pages_fts`,
so the search index is always consistent with the base table.

---

## CLI Reference

```bash
toolrecall index              # configured scan_dirs + knowledge sources (+ --memory, --claude, --antigravity, --all)
toolrecall index-memory       # Hermes MEMORY.md + USER.md (§-delimited)
toolrecall index-dir [--source label] <dir>   # one directory (default source: dir basename)
toolrecall index-claude       # Claude Code commands, skills and instructions
toolrecall index-antigravity  # Antigravity skills, plugins and conversation artifacts
toolrecall index-remote       # opt-in web docs from [[sources.remote]] — see REMOTE_SOURCES.md
toolrecall index-compact      # rebuild the FTS index and VACUUM
```

## Size and Compaction

FTS5 indexes grow with every re-index. The index compacts itself when the FTS
data exceeds both `[docs].compact_ratio` × the content size and
`[docs].compact_min_fts_mb`; `[docs].compact = false` turns that off and
`compact_vacuum` controls the `VACUUM` afterwards. `toolrecall index-compact`
does it on demand ([Configuration Reference](CONFIG_REFERENCE.md)).

## Remote Documentation

Web documentation (an `llms-full.txt` or a list of pages) can be indexed into
the same database. It is opt-in, fetches only `http(s)` URLs you configure,
honours `robots.txt`, and indexes pages that look like prompt injection with a flag instead of trusting them silently:
[Remote Doc Sources](REMOTE_SOURCES.md).

---

## Comparison

| Feature | ToolRecall Knowledge DB | Vector DB (Chroma, Qdrant) | Mem0 / Supermemory |
|---------|------------------------|----------------------------|-------------------|
| Embeddings | ❌ None needed | ✅ Required | ✅ Required |
| GPU | ❌ No | ✅ Usually | ❌ No |
| External API | ❌ No | ❌ Optional | ✅ Yes |
| Latency | ~1.5ms (FTS5) | ~50-200ms | ~200-500ms |
| Deterministic | ✅ Always | ❌ Probabilistic | ❌ Probabilistic |
| Multi-source | ✅ `source` field | ❌ Collection per source | ✅ User/project |
| MCP access | ✅ Native | ❌ Custom adapter | ❌ REST-only |
| Storage | ~8MB (SQLite) | ~200MB+ | Cloud |
