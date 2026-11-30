"""Payload corpus + runner for the rewrite golden gate.

Covers both request-rewriting stages in the order the proxy applies them
(working set first, then dedup — ``toolrecall/proxy/server.py:428`` → ``:452``):

  * chat-completions: duplicate tool content, streaming, sub-min-chars,
    normalizer-equal output, intra-block chunks, images, tool-call arguments
  * anthropic messages: tool_result blocks, cache_control, duplicate text parts
  * working-set shapes: superseded file reads, ephemeral tool output, below
    trigger, tail-protected, Hermes-style mixed body

Byte-stability rules (both capture and gate use these verbatim):
  * every case runs in a FRESH workdir under a FIXED base (``_BASE``) so
    pointer/archive paths embedded in bodies are deterministic;
  * WS config is fixed here, never read from the user's ``~/.toolrecall``;
  * float stats are excluded from goldens (platform float noise); ints/strs are
    kept, and the rewritten BODY is pinned by sha256.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import tempfile
from pathlib import Path

_BASE = Path("/tmp/tr_golden_ws")

WS_CONFIG = {
    "enabled": True,
    "anthropic_enabled": True,
    "trigger_tokens": 1_200,
    "target_tokens": 300,
    "min_batch_tokens": 400,
    "cache_ratio": 0.10,
    "protect_last": 2,
    "expected_turns": 20,
    "evict_ephemeral": True,
    "evict_superseded_files": True,
    "evict_tool_inputs": True,
    "min_ephemeral_chars": 384,
    "min_tool_input_chars": 384,
}

FILE_28K = "def cache_lookup(key):\n    ...\n" * 1000  # ~2.9K chars
TERM_OUT = "PASSED test_case\n" * 300  # ~5.1K chars
BIG_CMD = "python3 - << 'EOF'\n" + ("print('x')\n" * 60) + "EOF"

# 30 lines / ~1.2K chars, shared verbatim between two different blocks so the
# intra-block chunk path (TOOLRECALL_DEDUP_CHUNKS) has something to match.
_SEGMENT = "\n".join(
    f"2026-11-30T12:00:{i:02d}Z  INFO  worker[{i}]  step={i}  elapsed=0.{i:02d}s" for i in range(30)
)

# Unique 25-line prefixes: exactly one chunk window, so the shared segment lands
# on window 1 in BOTH blocks and the normalised windows can match.
_PREFIX_A = "\n".join(f"ALPHA-{i:03d} payload line for log A" for i in range(25))
_PREFIX_B = "\n".join(f"BRAVO-{i:03d} payload line for log B" for i in range(25))

# Valid base64 of 1200 decoded bytes (armored data URL, as screenshots arrive).
_DATA_URL = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"A" * 1200).decode()


def _chat(msgs, **extra):
    body = {"model": "test-model", "messages": msgs}
    body.update(extra)
    return body


def _cases():
    """(name, path, body) — deterministic payloads, no randomness."""
    out = []

    out.append(
        (
            "chat_dup_tool",
            "/v1/chat/completions",
            _chat(
                [
                    {"role": "system", "content": "You are a reviewer."},
                    {"role": "user", "content": "Review cache.py"},
                    {"role": "tool", "content": FILE_28K},
                    {"role": "user", "content": "Now re-check it"},
                    {"role": "tool", "content": FILE_28K},
                    {"role": "assistant", "content": "Checked."},
                    {"role": "user", "content": "Summarize."},
                ]
            ),
        )
    )

    out.append(
        (
            "chat_no_dup",
            "/v1/chat/completions",
            _chat(
                [
                    {"role": "system", "content": "You are a reviewer."},
                    {"role": "user", "content": "Review cache.py"},
                    {"role": "tool", "content": FILE_28K},
                    {"role": "user", "content": "Thanks"},
                    {"role": "tool", "content": "no repeats here"},
                ]
            ),
        )
    )

    out.append(
        (
            "chat_stream_dup",
            "/v1/chat/completions",
            _chat(
                [
                    {"role": "system", "content": "s"},
                    {"role": "user", "content": "u"},
                    {"role": "tool", "content": FILE_28K},
                    {"role": "user", "content": "again"},
                    {"role": "tool", "content": FILE_28K},
                    {"role": "user", "content": "end"},
                ],
                stream=True,
            ),
        )
    )

    out.append(
        (
            "chat_min_chars",
            "/v1/chat/completions",
            _chat(
                [
                    {"role": "system", "content": "s"},
                    {"role": "user", "content": "u"},
                    {"role": "tool", "content": "small block"},
                    {"role": "user", "content": "again"},
                    {"role": "tool", "content": "small block"},
                    {"role": "user", "content": "end"},
                ]
            ),
        )
    )

    # Same output, differing only in timings -> normalizer match.
    # Second copy sits OUTSIDE the protected tail (or norm mode: protect_last=0).
    out.append(
        (
            "chat_normalized",
            "/v1/chat/completions",
            _chat(
                [
                    {"role": "system", "content": "s"},
                    {"role": "user", "content": "run tests"},
                    {
                        "role": "tool",
                        "content": "1 failed in 0.91s\n" + "collected 42 items\n" * 60,
                    },
                    {"role": "user", "content": "run again"},
                    {
                        "role": "tool",
                        "content": "1 failed in 1.27s\n" + "collected 42 items\n" * 60,
                    },
                    {"role": "assistant", "content": "ok"},
                    {"role": "user", "content": "continue"},
                    {"role": "assistant", "content": "done"},
                    {"role": "user", "content": "end"},
                ]
            ),
        )
    )

    # Shared 30-line run aligned on a 25-line chunk window boundary (windows are
    # sliced from line 0), behind a unique 25-line prefix per block — otherwise
    # the windows never align and the chunk path cannot match.
    # Needs TOOLRECALL_DEDUP_CHUNKS.
    out.append(
        (
            "chat_chunk",
            "/v1/chat/completions",
            _chat(
                [
                    {"role": "system", "content": "s"},
                    {"role": "user", "content": "read log"},
                    {"role": "tool", "content": _PREFIX_A + "\n" + _SEGMENT + "\nFOOTER-A"},
                    {"role": "user", "content": "read other log"},
                    {"role": "tool", "content": _PREFIX_B + "\n" + _SEGMENT + "\nFOOTER-B"},
                    {"role": "assistant", "content": "ok"},
                    {"role": "user", "content": "continue"},
                    {"role": "assistant", "content": "done"},
                    {"role": "user", "content": "end"},
                ]
            ),
        )
    )

    out.append(
        (
            "chat_image_dup",
            "/v1/chat/completions",
            _chat(
                [
                    {"role": "system", "content": "s"},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "what is this"},
                            {
                                "type": "image_url",
                                "image_url": {"url": _DATA_URL, "detail": "high"},
                            },
                        ],
                    },
                    {"role": "tool", "content": "ok"},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "and this"},
                            {"type": "image_url", "image_url": {"url": _DATA_URL}},
                        ],
                    },
                    {"role": "assistant", "content": "same"},
                    {"role": "user", "content": "continue"},
                    {"role": "assistant", "content": "done"},
                    {"role": "user", "content": "end"},
                ]
            ),
        )
    )

    out.append(
        (
            "chat_tool_input",
            "/v1/chat/completions",
            _chat(
                [
                    {"role": "system", "content": "s"},
                    {"role": "user", "content": "go"},
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "c1",
                                "type": "function",
                                "function": {
                                    "name": "terminal",
                                    "arguments": json.dumps({"command": BIG_CMD}),
                                },
                            },
                            {
                                "id": "c2",
                                "type": "function",
                                "function": {
                                    "name": "read_file",
                                    "arguments": json.dumps({"path": "/repo/h.py"}),
                                },
                            },
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "c1",
                        "tool_name": "terminal",
                        "content": json.dumps({"output": TERM_OUT}),
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "c2",
                        "tool_name": "read_file",
                        "content": json.dumps({"content": FILE_28K}),
                    },
                    {"role": "assistant", "content": "done"},
                    {"role": "user", "content": "next"},
                ]
            ),
        )
    )

    out.append(
        (
            "anthropic_tool_results",
            "/v1/messages",
            {
                "model": "claude-sonnet-4-6",
                "max_tokens": 1024,
                "messages": [
                    {"role": "user", "content": [{"type": "text", "text": "Fix the bug."}]},
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "t_read",
                                "name": "Read",
                                "input": {"file_path": "/repo/clean.py"},
                            },
                            {
                                "type": "tool_use",
                                "id": "t_bash",
                                "name": "Bash",
                                "input": {"command": "pytest -q"},
                            },
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "t_read",
                                "content": FILE_28K,
                                "cache_control": {"type": "ephemeral"},
                            },
                            {"type": "tool_result", "tool_use_id": "t_bash", "content": TERM_OUT},
                        ],
                    },
                    {"role": "assistant", "content": [{"type": "text", "text": "Done."}]},
                    {"role": "user", "content": [{"type": "text", "text": "Next ticket."}]},
                ],
            },
        )
    )

    out.append(
        (
            "anthropic_text_dup",
            "/v1/messages",
            {
                "model": "claude-sonnet-4-6",
                "max_tokens": 1024,
                "messages": [
                    {"role": "user", "content": [{"type": "text", "text": FILE_28K}]},
                    {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
                    {"role": "user", "content": [{"type": "text", "text": FILE_28K}]},
                    {"role": "assistant", "content": [{"type": "text", "text": "ok2"}]},
                    {"role": "user", "content": [{"type": "text", "text": "end"}]},
                ],
            },
        )
    )

    # Three reads of the same path -> only the latest may stay full.
    out.append(
        (
            "ws_superseded_file",
            "/v1/chat/completions",
            _chat(
                [
                    {"role": "system", "content": "s"},
                    {"role": "user", "content": "start"},
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "r1",
                                "type": "function",
                                "function": {
                                    "name": "read_file",
                                    "arguments": json.dumps({"path": "/repo/a.py"}),
                                },
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "r1",
                        "tool_name": "read_file",
                        "content": json.dumps({"content": FILE_28K}),
                    },
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "r2",
                                "type": "function",
                                "function": {
                                    "name": "read_file",
                                    "arguments": json.dumps({"path": "/repo/a.py"}),
                                },
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "r2",
                        "tool_name": "read_file",
                        "content": json.dumps({"content": FILE_28K + "v2"}),
                    },
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "r3",
                                "type": "function",
                                "function": {
                                    "name": "read_file",
                                    "arguments": json.dumps({"path": "/repo/a.py"}),
                                },
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "r3",
                        "tool_name": "read_file",
                        "content": json.dumps({"content": FILE_28K + "v3"}),
                    },
                    {"role": "assistant", "content": "done"},
                    {"role": "user", "content": "next"},
                ]
            ),
        )
    )

    out.append(
        (
            "ws_ephemeral",
            "/v1/chat/completions",
            _chat(
                [
                    {"role": "system", "content": "s"},
                    {"role": "user", "content": "run"},
                    {"role": "tool", "content": json.dumps({"output": TERM_OUT + "1"})},
                    {"role": "assistant", "content": "hmm"},
                    {"role": "tool", "content": json.dumps({"output": TERM_OUT + "2"})},
                    {"role": "assistant", "content": "hmm2"},
                    {"role": "user", "content": "keep going"},
                ]
            ),
        )
    )

    out.append(
        (
            "ws_below_trigger",
            "/v1/chat/completions",
            _chat(
                [
                    {"role": "system", "content": "s"},
                    {"role": "user", "content": "hi"},
                ]
            ),
        )
    )

    out.append(
        (
            "hermes_mixed",
            "/v1/chat/completions",
            _chat(
                [
                    {"role": "system", "content": "You are Hermes."},
                    {"role": "user", "content": "Fix bug."},
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_r1",
                                "type": "function",
                                "function": {
                                    "name": "read_file",
                                    "arguments": json.dumps({"path": "/repo/h.py"}),
                                },
                            },
                            {
                                "id": "call_t1",
                                "type": "function",
                                "function": {
                                    "name": "terminal",
                                    "arguments": json.dumps({"command": BIG_CMD}),
                                },
                            },
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "call_r1",
                        "tool_name": "read_file",
                        "content": json.dumps(
                            {"content": "def hermes_clean():\n    return " + ("h" * 3200)}
                        ),
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "call_t1",
                        "tool_name": "terminal",
                        "content": json.dumps({"output": TERM_OUT}),
                    },
                    {"role": "assistant", "content": "Done."},
                    {"role": "user", "content": "Next ticket."},
                ]
            ),
        )
    )

    return out


CORPUS = _cases()

# Every lever path the extraction must not disturb, driven through the proxy:
# the three opt-in dedup modes (normalizer / media / chunks) are separate code
# paths inside dedup_messages and must be gated, not assumed.
VARIANTS = {
    "ws_only": {"ws": True, "dedup": False},
    "dedup_only": {"ws": False, "dedup": True},
    "both": {"ws": True, "dedup": True},
    "dedup_norm": {"ws": False, "dedup": True, "env": {"TOOLRECALL_DEDUP_NORMALIZE": "1"}},
    "dedup_media": {"ws": False, "dedup": True, "env": {"TOOLRECALL_DEDUP_MEDIA": "1"}},
    "dedup_chunks": {"ws": False, "dedup": True, "env": {"TOOLRECALL_DEDUP_CHUNKS": "1"}},
}
_OPT_IN = ("TOOLRECALL_DEDUP_NORMALIZE", "TOOLRECALL_DEDUP_MEDIA", "TOOLRECALL_DEDUP_CHUNKS")


def _fresh_workdir(case: str, variant: str) -> Path:
    d = _BASE / case / variant
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True, exist_ok=True)
    return d


def configure(workdir: Path) -> None:
    """Pin every env var that could make a rewrite non-deterministic."""
    cfg = workdir / "working_set.json"
    cfg.write_text(json.dumps(WS_CONFIG), encoding="utf-8")
    os.environ.update(
        {
            "TOOLRECALL_WORKING_SET_CONFIG": str(cfg),
            "TOOLRECALL_WORKING_SET_DECISIONS": str(workdir / "decisions.jsonl"),
            "TOOLRECALL_WORKING_SET_STATE": str(workdir / "state.json"),
            "TOOLRECALL_DATA_DIR": str(workdir / "data"),
            # evict_dir is derived from TOOLRECALL_DATA_DIR inside _load_ws_config,
            # so archive paths embedded in pointer text follow the workdir and stay
            # byte-stable across capture and gate runs.
            "TOOLRECALL_DEDUP_MIN_CHARS": "800",
            "TOOLRECALL_DEDUP_PROTECT_LAST": "2",
            "TOOLRECALL_FORWARD_WORKING_SET": "false",
            "TOOLRECALL_FORWARD_DEDUP": "false",
        }
    )
    for opt_in in _OPT_IN:  # never inherit a previous variant's opt-in mode
        os.environ.pop(opt_in, None)


def run_case(name: str, path: str, body: dict, variant: str) -> dict:
    """Apply the two stages in proxy order and return the observable result."""
    from toolrecall.proxy import dedup_policy as dm
    from toolrecall.proxy import working_set_policy as wsm

    ws_on, dd_on = VARIANTS[variant]["ws"], VARIANTS[variant]["dedup"]
    workdir = _fresh_workdir(name, variant)
    configure(workdir)
    os.environ["TOOLRECALL_FORWARD_WORKING_SET"] = "true" if ws_on else "false"
    os.environ["TOOLRECALL_FORWARD_DEDUP"] = "true" if dd_on else "false"
    os.environ.update(VARIANTS[variant].get("env", {}))

    raw = json.dumps(body).encode("utf-8")
    after_ws, ws_stats = wsm._maybe_working_set_body(raw, path) if ws_on else (raw, None)
    final, dd_stats = dm._maybe_dedup_body(after_ws, profile=None) if dd_on else (after_ws, None)
    return {
        "raw": raw,
        "after_ws": after_ws,
        "final": final,
        "ws_stats": ws_stats,
        "dd_stats": dd_stats,
        "ws_on": ws_on,
        "dd_on": dd_on,
    }


def record(result: dict) -> dict:
    """Fixture record: body pinned by sha256; int/str stats only (no floats)."""
    import hashlib

    def slim(st):
        if not st:
            return None
        keep = {}
        for k, v in st.items():
            if isinstance(v, bool) or isinstance(v, (int, str)):
                keep[k] = v
        return keep

    return {
        "sha256": hashlib.sha256(result["final"]).hexdigest(),
        "len": len(result["final"]),
        "len_after_ws": len(result["after_ws"]),
        "len_raw": len(result["raw"]),
        "ws_stats": slim(result["ws_stats"]),
        "dd_stats": slim(result["dd_stats"]),
    }


def all_records() -> dict:
    out = {}
    for name, path, body in CORPUS:
        for variant in VARIANTS:
            out[f"{name}::{variant}"] = record(run_case(name, path, body, variant))
    return out


def temp_root() -> str:
    return tempfile.mkdtemp(prefix="tr_golden_meta_")
