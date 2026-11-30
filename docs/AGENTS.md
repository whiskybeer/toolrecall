# AGENTS.md — ToolRecall Context Tracker Integration

Your session has ToolRecall's daemon running with the context tracker. The daemon
tracks which files are **dirty** (written/edited by you) vs **clean** (only read).
Dropping clean file content from the context every turn keeps it bounded.

**Who can use this.** Only a *harness that owns its message loop* — Hermes, Google
ADK, LangChain/LangGraph, a custom Python loop. A model cannot edit its own history:
step 5 below is performed by the harness code that built the conversation. Agents that
manage their own context (Claude Code, OpenCode, Cursor) gain nothing from it.

**How much.** The best case (a few files re-read in a loop, no writes) is ~7×. In real
mixed sessions clean file content is ~10–15 % of per-turn input — it delays compaction,
it is not an endurance multiplier ([Results](RESULTS.md#context-tracker)).

## The Pattern

After every turn (user message → your response cycle):

1. **Before reading files for the next turn**, call the MCP tool
   `context_set_checkpoint` to mark your current state.

2. **Read files as normal** via `read_file` / `cached_read` MCP tools. The daemon
   tracks which files you read.

3. **When you edit/write files**, use `write_file` or `patch` MCP tools. The daemon
   marks them dirty.

4. **After completing work (after your response)**, call MCP tool `context_get_dirty`.
   It returns:
   ```json
   {"clean": ["path/to/file.py", ...], "dirty": ["path/to/edited.py", ...]}
   ```

5. **For every file in `clean`, remove its content from the conversation you send.**
   ToolRecall returns only the *list* of clean paths; it does not insert content
   markers. Which block to remove is defined by how your harness embedded the file —
   for example, wrapped as `=== <path> === ... === end <path> ===`. These are contents
   the model has already seen; re-sending them wastes context window.

6. Call `context_set_checkpoint` again to start the next turn fresh.

## Example

```
After each response:
   1. Call context_get_dirty via MCP
   2. For each path in result.clean:
      - Find the matching === <path> === block in your conversation history
      - Remove the entire block (or replace with "// cached: <path>")
   3. Call context_set_checkpoint
```

## Why This Works

- **File cache** handles repeat reads (99% hit rate, ~0.6ms) — dropping and
  re-reading costs nothing
- **Context tracker** tells you exactly which files are safe to drop — never
  drop a dirty file you're actively editing
- **No quality loss**: clean files are unchanged since you read them
- **Bounded context**: only dirty files + instructions + your reasoning accumulate

## Stale Files

If a file changed on disk **after** you read it, the copy in your context is
out of date. Call `context_get_stale` to find them — these are correctness-critical
to evict or re-read, not just a token optimization.

For available MCP tools, call `tools/list` to see the full ToolRecall toolset.