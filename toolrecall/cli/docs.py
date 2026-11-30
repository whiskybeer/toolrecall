"""CLI — knowledge-DB indexing (FTS5 search behind ``docs_search``).

These commands build a search index; they do not warm the file cache.

Commands defined here:

- ``toolrecall index`` — index skills and scanned directories (``--memory``,
  ``--antigravity``, ``--claude``, ``--all`` add sources)
- ``toolrecall index-antigravity`` — index Antigravity skills, plugins, and
  conversation artifacts into FTS5 knowledge base
- ``toolrecall index-claude`` — index Claude Code commands, skills, and
  instructions into FTS5 knowledge base
- ``toolrecall index-compact`` — rebuild the FTS index and VACUUM the knowledge
  DB (reclaim bloat)
- ``toolrecall index-remote`` — sync remote doc sources ([[sources.remote]])
  into the knowledge database
- ``toolrecall docs-rejects`` — which remote pages are skipped or flagged most,
  and for what reason
- ``toolrecall index-memory`` — index agent persistent memory stores
  (MEMORY.md, USER.md) into knowledge DB
- ``toolrecall index-dir`` — index a directory into the knowledge database

Flags and output: ``docs/CLI.md``.
"""

import logging
import os
import sys

logger = logging.getLogger("toolrecall.cli")


def cmd_index():
    """Index knowledge base. Use --memory for agent memory, --antigravity for AGY, --claude for Claude Code, --all for all agents."""
    from toolrecall.docs import (
        index_all,
        index_all_agents,
        index_agent_memory,
        index_antigravity,
        index_claude_code,
    )

    if "--all" in sys.argv:
        print("Indexing all detected agent frameworks (Antigravity, Claude Code, Hermes)...")
        counts = index_all_agents()
        print(f"Done. {counts.get('total', 0)} total agent pages indexed.")
        for k, v in counts.items():
            if k != "total":
                print(f"  • {k}: {v} page(s)")
        return

    print("Indexing knowledge database...")
    total = index_all()
    print(f"Done. {total} pages indexed.")

    if "--memory" in sys.argv:
        print("Indexing agent memory stores...")
        mem_total = index_agent_memory()
        print(f"Done. {mem_total} memory entries indexed.")

    if "--antigravity" in sys.argv:
        print("Indexing Antigravity skills, plugins, and artifacts...")
        counts = index_antigravity(include_artifacts="--no-artifacts" not in sys.argv)
        print(f"Done. {counts.get('total', 0)} Antigravity pages indexed.")

    if "--claude" in sys.argv:
        print("Indexing Claude Code commands and instructions...")
        counts = index_claude_code()
        print(f"Done. {counts.get('total', 0)} Claude Code pages indexed.")


def cmd_index_antigravity():
    """Index Antigravity skills, plugins, and conversation artifacts into FTS5 knowledge base.

    Usage:
        toolrecall index-antigravity [--no-artifacts] [--json]
    """
    import json as _json
    from toolrecall.docs import index_antigravity

    no_artifacts = "--no-artifacts" in sys.argv
    as_json = "--json" in sys.argv

    if not as_json:
        print("Indexing Antigravity skills, plugins, and brain artifacts into FTS5...")

    counts = index_antigravity(include_artifacts=not no_artifacts)

    if as_json:
        print(_json.dumps(counts, indent=2))
    else:
        print(f"Done. Total pages indexed: {counts.get('total', 0)}")
        for src, cnt in counts.items():
            if src != "total":
                print(f"  • {src}: {cnt} page(s)")
        print()
        print("Search via: docs_search('<query>', source='antigravity-skills')")
        print("Or across all sources in 0.6ms via docs_search('<query>').")


def cmd_index_claude():
    """Index Claude Code commands, skills, and instructions into FTS5 knowledge base.

    Usage:
        toolrecall index-claude [--json]
    """
    import json as _json
    from toolrecall.docs import index_claude_code

    as_json = "--json" in sys.argv

    if not as_json:
        print("Indexing Claude Code commands, skills, and instructions into FTS5...")

    counts = index_claude_code()

    if as_json:
        print(_json.dumps(counts, indent=2))
    else:
        print(f"Done. Total pages indexed: {counts.get('total', 0)}")
        for src, cnt in counts.items():
            if src != "total":
                print(f"  • {src}: {cnt} page(s)")
        print()
        print("Search via: docs_search('<query>', source='claude-commands')")
        print("Or across all sources in 0.6ms via docs_search('<query>').")


def cmd_index_compact():
    """Rebuild the FTS index and VACUUM the knowledge DB (reclaim bloat)."""
    from toolrecall.docs import compact_knowledge_db, get_index_bloat

    fts, content = get_index_bloat()
    print(
        f"FTS index: {fts / 1e6:.1f} MB for {content / 1e6:.1f} MB of content"
        + (" — bloated, compacting" if fts > 5 * content and fts > 50e6 else "")
    )
    result = compact_knowledge_db()
    print(
        f"Done. {result['before'] / 1e6:.1f} MB → {result['after'] / 1e6:.1f} MB "
        f"(reclaimed {result['reclaimed'] / 1e6:.1f} MB)."
    )


def cmd_index_remote():
    r"""Sync remote doc sources ([[sources.remote]]) into the knowledge database.

    Opt-in and local-first: nothing is fetched unless a source is configured,
    and the local content (skills, memories, scanned dirs) is untouched. Every
    skipped or flagged page is recorded — see 'toolrecall docs-rejects'.

    Usage:
        toolrecall index-remote                  # all configured sources
        toolrecall index-remote --source NAME    # one source
        toolrecall index-remote --force          # ignore ETag/Last-Modified
    """
    from toolrecall.docs_sources import configured_sources, sync_all

    sources = configured_sources()
    if not sources and "--source" not in sys.argv:
        print("No remote sources configured — the knowledge base stays local.")
        print()
        print("Remote sources are opt-in. Add to your toolrecall.toml:")
        print()
        print("  [[sources.remote]]")
        print('  name = "hermes-docs"')
        print('  kind = "llms_full"                       # or "urls"')
        print('  url  = "https://example.com/docs/llms-full.txt"')
        print('  base_url = "https://example.com/docs/"')
        print()
        print("Then: toolrecall index-remote  ·  toolrecall docs-rejects")
        return

    only = None
    if "--source" in sys.argv:
        i = sys.argv.index("--source")
        if i + 1 < len(sys.argv):
            only = sys.argv[i + 1]
    force = "--force" in sys.argv

    print(f"Syncing remote sources{' (' + only + ')' if only else ''}...")
    reports = sync_all(only=only, force=force)
    if not reports:
        print(f"  no configured source named '{only}'")
        return

    total = sum(r["indexed"] for r in reports)
    flagged = sum(r["flagged"] for r in reports)
    skipped = sum(sum(r["rejected"].values()) for r in reports)
    print()
    print(f"Done. {total} pages indexed, {flagged} flagged, {skipped} skipped.")
    for r in reports:
        for e in r["errors"]:
            print(f"  ⚠ {r['source']}: {e}")
    if flagged or skipped:
        print()
        print("Why pages were skipped or flagged:  toolrecall docs-rejects")


def cmd_docs_rejects():
    r"""Which remote pages are skipped or flagged most, and for what reason.

    Usage:
        toolrecall docs-rejects                # all sources, top 20
        toolrecall docs-rejects --source NAME
        toolrecall docs-rejects --top 50
    """
    from toolrecall.docs_sources import format_rejection_stats, rejection_stats

    source, top = None, 20
    if "--source" in sys.argv:
        i = sys.argv.index("--source")
        if i + 1 < len(sys.argv):
            source = sys.argv[i + 1]
    if "--top" in sys.argv:
        i = sys.argv.index("--top")
        if i + 1 < len(sys.argv):
            try:
                top = int(sys.argv[i + 1])
            except ValueError:
                print(f"  ignoring non-numeric --top value: {sys.argv[i + 1]!r}")
    print(format_rejection_stats(rejection_stats(source=source, top=top), source=source))


def cmd_index_memory():
    """Index agent persistent memory stores (MEMORY.md, USER.md) into knowledge DB.

    Uses AGENT_HOME env var (or HERMES_HOME for backward compat) to locate
    the memories/ directory.
    """
    from toolrecall.docs import index_agent_memory

    # Optional: custom source label via --source
    source = "agent-memory"
    if "--source" in sys.argv:
        idx = sys.argv.index("--source")
        if idx + 1 < len(sys.argv):
            source = sys.argv[idx + 1]

    print(f"Indexing agent memory stores (source='{source}')...")
    total = index_agent_memory(source=source)
    print(f"Done. {total} memory entries indexed with FTS5 (source='{source}').")
    print()
    print("Query via: docs_search('<query>', source='<source>')")
    print("Or via MCP: toolrecall docs_search '<query>'")
    print()


def cmd_index_dir():
    r"""Index a directory into the knowledge database.

    Usage:
        toolrecall index-dir ~/Documents/Obsidian\ Vault
        toolrecall index-dir --source my-notes ~/notes
    """
    from toolrecall.docs import index_directory

    # Parse args
    args = [a for a in sys.argv[2:] if not a.startswith("--source")]
    source_override = None
    if "--source" in sys.argv:
        idx = sys.argv.index("--source")
        if idx + 1 < len(sys.argv):
            source_override = sys.argv[idx + 1]

    if not args:
        print("Usage: toolrecall index-dir [--source label] <directory> [directory2 ...]")
        print()
        print("Index all .md files from the given directory into the FTS5 knowledge DB.")
        print("Each file becomes a searchable page. Use --source to set a custom label")
        print("(default: basename of the directory).")
        print()
        print("Examples:")
        print("  toolrecall index-dir ~/Documents/Obsidian\\\\ Vault")
        print("  toolrecall index-dir --source my-wiki ~/wiki")
        print("  toolrecall index-dir ~/notes ~/Documents/Obsidian\\\\ Vault")
        return

    total_all = 0
    for dir_arg in args:
        dir_path = os.path.expanduser(dir_arg)
        if not os.path.isdir(dir_path):
            print(f"⚠️  Not a directory: {dir_path}")
            continue

        source = source_override or os.path.basename(dir_path)
        print(f"Indexing '{dir_path}' as source='{source}'...")
        count = index_directory(dir_path, source=source)
        print(f"  → {count} pages indexed")
        total_all += count

    print(f"\nDone. {total_all} total pages indexed.")
    print("Query via: docs_search('<query>', source='<source>')")
