"""Tests for native Gemini ``contents``/``parts`` and Antigravity Working Set eviction."""

from __future__ import annotations

import copy
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from toolrecall import working_set as ws  # noqa: E402
from toolrecall.proxy import working_set_policy as ws_policy  # noqa: E402


def _g_user_text(text: str) -> dict:
    return {"role": "user", "parts": [{"text": text}]}


def _g_model_call(
    name: str,
    args: dict,
    *,
    call_id: str | None = None,
    thought: str | None = None,
    thought_sig: str | None = None,
) -> dict:
    parts: list[dict] = []
    if thought is not None:
        parts.append({"thought": True, "text": thought})
    fc: dict = {"name": name, "args": args}
    if call_id:
        fc["id"] = call_id
    fc_part: dict = {"functionCall": fc}
    if thought_sig is not None:
        fc_part["thoughtSignature"] = thought_sig
    parts.append(fc_part)
    return {"role": "model", "parts": parts}


def _g_func_resp(
    name: str,
    response: dict,
    *,
    call_id: str | None = None,
    extra_parts: list[dict] | None = None,
    role: str = "user",
) -> dict:
    fr: dict = {"name": name, "response": response}
    if call_id:
        fr["id"] = call_id
    if extra_parts is not None:
        fr["parts"] = extra_parts
    return {"role": role, "parts": [{"functionResponse": fr}]}


def _g_model_text(text: str) -> dict:
    return {"role": "model", "parts": [{"text": text}]}


def _clear_ws_env() -> None:
    for k in (
        "TOOLRECALL_FORWARD_WORKING_SET",
        "TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC",
        "TOOLRECALL_WORKING_SET_CONFIG",
        "TOOLRECALL_WORKING_SET_DECISIONS",
        "TOOLRECALL_WORKING_SET_STATE",
        "TOOLRECALL_DATA_DIR",
    ):
        os.environ.pop(k, None)


class TestGeminiWorkingSetCore(unittest.TestCase):
    def test_file_reads_with_and_without_ids_and_antigravity_keys(self):
        big_a = "def alpha():\n    return " + ("a" * 3_500)
        big_b = "def beta():\n    return " + ("b" * 3_500)
        contents = [
            _g_user_text("Inspect alpha and beta."),
            _g_model_call("read_file", {"Path": "/repo/alpha.py"}, call_id="c_a"),
            _g_func_resp("read_file", {"content": big_a, "total_lines": 2}, call_id="c_a"),
            # No id -> paired FIFO with model call
            _g_model_call("view_file", {"AbsolutePath": "/repo/beta.py"}),
            _g_func_resp("view_file", {"result": big_b}),
            _g_model_text("Both look good."),
            _g_user_text("Continue."),
        ]
        clean = ws.transcript_clean_paths(contents)
        self.assertEqual(
            clean, {ws.normalize_path("/repo/alpha.py"), ws.normalize_path("/repo/beta.py")}
        )

        plan = ws.plan_eviction(
            contents,
            clean_paths=clean,
            trigger_tokens=500,
            target_tokens=100,
            min_batch_tokens=200,
            cache_ratio=0.05,
            protect_last=2,
            expected_turns=20,
        )
        self.assertTrue(plan.allowed, plan.reason)
        new_contents, stats = ws.apply_eviction(contents, plan)
        self.assertEqual(stats["evicted_messages"], 2)

        resp_a = new_contents[2]["parts"][0]["functionResponse"]["response"]
        resp_b = new_contents[4]["parts"][0]["functionResponse"]["response"]
        # functionResponse.response MUST remain a JSON dict (protobuf Struct)
        self.assertIsInstance(resp_a, dict)
        self.assertIsInstance(resp_b, dict)
        self.assertIn(ws.POINTER_MARKER, resp_a["content"])
        self.assertEqual(resp_a["total_lines"], 2)
        self.assertIn(ws.POINTER_MARKER, resp_b["result"])

        # Re-planning is idempotent (pointers are not re-evicted)
        again = ws.find_file_bodies(
            new_contents, clean_paths=ws.transcript_clean_paths(new_contents)
        )
        self.assertEqual(again, [])

    def test_reread_same_file_without_ids_fifo_prevents_tail_clobber(self):
        big_x = "x = 1\n" * 600
        contents = [
            _g_user_text("Read x."),
            _g_model_call("read_file", {"Path": "/repo/x.py"}),
            _g_func_resp("read_file", {"content": big_x}),
            _g_model_call("read_file", {"Path": "/repo/other.py"}),
            _g_func_resp("read_file", {"content": "y = 2\n" * 600}),
            _g_model_text("Working."),
            _g_user_text("Re-read x please."),
            # Second identical read without id sits inside protect_last
            _g_model_call("read_file", {"Path": "/repo/x.py"}),
            _g_func_resp("read_file", {"content": big_x}),
        ]
        clean = ws.transcript_clean_paths(contents)
        plan = ws.plan_eviction(
            contents,
            clean_paths=clean,
            trigger_tokens=500,
            target_tokens=500,
            min_batch_tokens=200,
            cache_ratio=0.05,
            protect_last=3,
            expected_turns=20,
            evict_superseded_files=True,
        )
        self.assertTrue(plan.allowed, plan.reason)
        new_contents, stats = ws.apply_eviction(contents, plan)
        # Turn 1 occurrence evicted, Turn 2 occurrence inside protect_last stays intact
        self.assertIn(
            ws.POINTER_MARKER,
            new_contents[2]["parts"][0]["functionResponse"]["response"]["content"],
        )
        self.assertEqual(
            new_contents[8]["parts"][0]["functionResponse"]["response"]["content"], big_x
        )

        # Sticky replay onto original turn-2 transcript must NOT clobber index 8!
        replayed, count = ws.apply_sticky_evictions(contents, stats["evicted_map"])
        self.assertGreaterEqual(count, 1)
        self.assertEqual(replayed[2], new_contents[2])
        self.assertEqual(replayed[8]["parts"][0]["functionResponse"]["response"]["content"], big_x)

    def test_antigravity_edit_marks_dirty_and_supersedes_pre_edit_read(self):
        pre = "def f(): return " + ("1" * 2_000)
        diff = "@@ -1 +1 @@\n-return 1\n+return 2\n" * 30
        contents = [
            _g_user_text("Fix mod.py"),
            _g_model_call("read_file", {"Path": "/repo/mod.py"}),
            _g_func_resp("read_file", {"content": pre}),
            _g_model_call(
                "replace_file_content",
                {
                    "TargetFile": "/repo/mod.py",
                    "TargetContent": "return 1",
                    "ReplacementContent": "return 2",
                },
            ),
            _g_func_resp("replace_file_content", {"output": diff, "success": True}),
            _g_model_call(
                "multi_replace_file_content",
                {"TargetFile": "/repo/other.py", "ReplacementChunks": []},
            ),
            _g_func_resp("multi_replace_file_content", {"output": "ok"}),
            _g_model_call("read_file", {"Path": "/repo/clean.py"}),
            _g_func_resp("read_file", {"content": "clean = True\n" * 300}),
            _g_model_text("Updated."),
            _g_user_text("Verify."),
        ]
        clean = ws.transcript_clean_paths(contents)
        self.assertNotIn(ws.normalize_path("/repo/mod.py"), clean)
        self.assertIn(ws.normalize_path("/repo/clean.py"), clean)

        # With evict_superseded_files=False, pre-edit read of mod.py is NOT clean
        cands_default = ws.find_file_bodies(
            contents, clean_paths=clean, evict_superseded_files=False
        )
        mod_cands = [c for c in cands_default if c.path == ws.normalize_path("/repo/mod.py")]
        self.assertEqual([c.clean for c in mod_cands], [False])

        # With evict_superseded_files + evict_ephemeral, pre-edit read & edit output become clean
        cands_ext = ws.find_file_bodies(
            contents,
            clean_paths=clean,
            evict_superseded_files=True,
            evict_ephemeral=True,
            min_ephemeral_chars=384,
        )
        by_idx = {c.index: c for c in cands_ext}
        self.assertEqual(by_idx[2].kind, "file_superseded")
        self.assertTrue(by_idx[2].clean)
        self.assertEqual(by_idx[4].kind, "edit")
        self.assertIn("/repo/mod.py [ok]", by_idx[4].label)

    def test_ephemeral_tools_dict_matches_and_multimodal_media_skip(self):
        big_cmd_out = "PASSED test_one\n" * 120
        big_matches = [f"/repo/pkg/m{i:03d}.py: match line " + ("z" * 40) for i in range(40)]
        big_web = "Search result abstract " * 60
        contents = [
            _g_user_text("Search and run tests."),
            _g_model_call("run_command", {"CommandLine": "pytest -q tests/"}),
            _g_func_resp("run_command", {"stdout": big_cmd_out, "exit_code": 0}),
            _g_model_call("grep_search", {"Query": "foo", "SearchPath": "/repo"}),
            _g_func_resp("grep_search", {"matches": big_matches}),
            _g_model_call("search_web", {"query": "gemini caching"}),
            _g_func_resp("search_web", {"content": big_web}),
            _g_model_call("read_file", {"Path": "/repo/shot.png"}),
            # inlineData image inside part / nested functionResponse.parts must NEVER be evicted
            {
                "role": "user",
                "parts": [
                    {
                        "functionResponse": {
                            "name": "read_file",
                            "response": {"content": "x" * 2_000},
                            "parts": [{"inlineData": {"mimeType": "image/png", "data": "AAAA"}}],
                        }
                    },
                    {"inlineData": {"mimeType": "image/png", "data": "BBBB"}},
                ],
            },
            _g_model_text("Analyzed."),
            _g_user_text("Continue."),
        ]
        clean = ws.transcript_clean_paths(contents)
        plan = ws.plan_eviction(
            contents,
            clean_paths=clean,
            trigger_tokens=500,
            target_tokens=100,
            min_batch_tokens=200,
            cache_ratio=0.05,
            protect_last=2,
            expected_turns=20,
            evict_ephemeral=True,
            min_ephemeral_chars=384,
        )
        self.assertTrue(plan.allowed, plan.reason)
        with tempfile.TemporaryDirectory() as tmp:
            new_contents, _ = ws.apply_eviction(contents, plan, evict_dir=tmp)
        cmd_resp = new_contents[2]["parts"][0]["functionResponse"]["response"]
        grep_resp = new_contents[4]["parts"][0]["functionResponse"]["response"]
        web_resp = new_contents[6]["parts"][0]["functionResponse"]["response"]
        self.assertIn(ws.POINTER_MARKER, cmd_resp["stdout"])
        self.assertEqual(cmd_resp["exit_code"], 0)
        self.assertIsInstance(grep_resp, dict)
        self.assertIn(ws.POINTER_MARKER, grep_resp["result"])
        self.assertIn(ws.POINTER_MARKER, web_resp["content"])
        # Multimodal part stayed byte-identical
        self.assertEqual(new_contents[8], contents[8])

    def test_thought_and_thought_signature_preserved_even_with_evict_tool_inputs(self):
        big_script = "python3 - << 'EOF'\n" + ("print('step')\n" * 60) + "EOF"
        unsigned_cmd = "echo " + ("u" * 2_400)
        contents = [
            _g_user_text("Run."),
            {
                "role": "model",
                "parts": [
                    {"thought": True, "text": "internal thought " + ("t" * 600)},
                    {
                        "functionCall": {
                            "name": "run_command",
                            "args": {"CommandLine": big_script},
                        },
                        "thoughtSignature": "sig_opaque_abc123==",
                    },
                    {
                        "functionCall": {
                            "name": "run_command",
                            "args": {"CommandLine": unsigned_cmd},
                        }
                    },
                ],
            },
            _g_func_resp("run_command", {"stdout": "ok " * 600}),
            _g_model_text("Done."),
            _g_user_text("Next."),
        ]
        # Default evict_tool_inputs=False leaves ALL model parts untouched
        cands_off = ws.find_file_bodies(
            contents,
            evict_ephemeral=True,
            min_ephemeral_chars=384,
            evict_tool_inputs=False,
        )
        self.assertFalse(any(c.kind == "tool_input" for c in cands_off))

        # Even with evict_tool_inputs=True, thought and thoughtSignature parts are NEVER mutated
        cands_on = ws.find_file_bodies(
            contents,
            evict_ephemeral=True,
            min_ephemeral_chars=384,
            evict_tool_inputs=True,
            min_tool_input_chars=384,
        )
        ti = [c for c in cands_on if c.kind == "tool_input"]
        self.assertEqual(len(ti), 1)
        self.assertEqual(ti[0].block_index, 2)  # unsigned part only!

        plan = ws.plan_eviction(
            contents,
            trigger_tokens=100,
            target_tokens=50,
            min_batch_tokens=50,
            cache_ratio=0.05,
            protect_last=2,
            expected_turns=20,
            evict_ephemeral=True,
            min_ephemeral_chars=384,
            evict_tool_inputs=True,
            min_tool_input_chars=384,
        )
        self.assertTrue(plan.allowed, plan.reason)
        new_contents, stats = ws.apply_eviction(contents, plan)
        # Signed part + thought part preserved verbatim
        self.assertEqual(new_contents[1]["parts"][0], contents[1]["parts"][0])
        self.assertEqual(new_contents[1]["parts"][1], contents[1]["parts"][1])
        # Unsigned part evicted and sticky-replayed cleanly
        self.assertIn(
            ws.POINTER_MARKER,
            new_contents[1]["parts"][2]["functionCall"]["args"]["CommandLine"],
        )
        replayed, _ = ws.apply_sticky_evictions(contents, stats["evicted_map"])
        self.assertEqual(replayed[1], new_contents[1])

    def test_agy_model_role_function_response_and_output_envelope(self):
        # Real agy v1.5.23 wire format places functionResponse inside role="model"
        # and returns read_file / run_command bodies under response={"output": "..."}.
        big_file = "\n".join(f"line {i:03d}: def f_{i}(): return {i}" for i in range(180))
        big_cmd = "Ran test_optimizer\n" * 160
        contents = [
            _g_user_text("Fix optimizer."),
            {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {
                            "id": "call_read_1",
                            "name": "read_file",
                            "args": {"Path": "/repo/target.py", "StartLine": 1, "EndLine": 180},
                        },
                        "thoughtSignature": "sig_agy_read_1==",
                    },
                    {
                        "functionCall": {
                            "id": "call_cmd_1",
                            "name": "run_command",
                            "args": {"CommandLine": "python tests/runtests.py"},
                        },
                    },
                ],
            },
            {
                "role": "model",
                "parts": [
                    {
                        "functionResponse": {
                            "id": "call_read_1",
                            "name": "read_file",
                            "response": {"output": big_file},
                        }
                    },
                    {
                        "functionResponse": {
                            "id": "call_cmd_1",
                            "name": "run_command",
                            "response": {"output": big_cmd},
                        }
                    },
                ],
            },
            _g_model_text("Analysed target.py."),
            _g_user_text("Proceed."),
        ]

        clean = ws.transcript_clean_paths(contents)
        self.assertIn(ws.normalize_path("/repo/target.py"), clean)

        cands = ws.find_file_bodies(
            contents,
            clean_paths=clean,
            evict_ephemeral=True,
            min_ephemeral_chars=384,
        )
        self.assertEqual([c.kind for c in cands], ["file", "terminal"])
        self.assertTrue(all(c.clean for c in cands))

        plan = ws.plan_eviction(
            contents,
            clean_paths=clean,
            trigger_tokens=500,
            target_tokens=100,
            min_batch_tokens=200,
            cache_ratio=0.10,
            protect_last=2,
            expected_turns=20,
            evict_ephemeral=True,
            min_ephemeral_chars=384,
        )
        self.assertTrue(plan.allowed, plan.reason)
        with tempfile.TemporaryDirectory() as tmp:
            new_contents, stats = ws.apply_eviction(contents, plan, evict_dir=tmp)
        self.assertEqual(stats["evicted_messages"], 2)
        # thoughtSignature preserved verbatim on functionCall
        self.assertEqual(new_contents[1]["parts"][0]["thoughtSignature"], "sig_agy_read_1==")
        # Both functionResponse.response dicts remain Struct mappings with POINTER_MARKER under "output"
        for pidx in (0, 1):
            resp = new_contents[2]["parts"][pidx]["functionResponse"]["response"]
            self.assertIsInstance(resp, dict)
            self.assertIn(ws.POINTER_MARKER, resp["output"])

        # Sticky replay onto a subsequent role="model" turn produces byte-identical contents
        replayed, n_rep = ws.apply_sticky_evictions(contents, stats["evicted_map"])
        self.assertEqual(n_rep, 2)
        self.assertEqual(replayed, new_contents)

    def test_range_aware_read_supersession(self):
        slice_body = "def slice_fn():\n    pass\n" * 60
        contents = [
            _g_user_text("Read slices of mod.py and helper.py."),
            # Read 1: mod.py [190, 300]
            _g_model_call("read_file", {"Path": "/repo/mod.py", "StartLine": 190, "EndLine": 300}),
            _g_func_resp("read_file", {"output": slice_body}),
            # Read 2: mod.py [100, 195] (disjoint / tiny margin -> does NOT supersede Read 1)
            _g_model_call("read_file", {"Path": "/repo/mod.py", "StartLine": 100, "EndLine": 195}),
            _g_func_resp("read_file", {"output": slice_body}),
            # Read 3: helper.py [1, 50]
            _g_model_call("read_file", {"Path": "/repo/helper.py", "StartLine": 1, "EndLine": 50}),
            _g_func_resp("read_file", {"output": slice_body}),
            # Read 4: helper.py [1, 80] (covers [1, 50] -> DOES supersede Read 3)
            _g_model_call("read_file", {"Path": "/repo/helper.py", "StartLine": 1, "EndLine": 80}),
            _g_func_resp("read_file", {"output": slice_body}),
            _g_model_text("Done."),
        ]
        # With clean_paths=None, only truly superseded reads become clean=True
        cands = ws.find_file_bodies(
            contents,
            clean_paths=None,
            evict_superseded_files=True,
        )
        by_idx = {c.index: c for c in cands}
        self.assertEqual(by_idx[2].kind, "file")
        self.assertFalse(by_idx[2].clean)
        self.assertEqual(by_idx[4].kind, "file")
        self.assertFalse(by_idx[4].clean)
        self.assertEqual(by_idx[6].kind, "file_superseded")
        self.assertTrue(by_idx[6].clean)
        self.assertEqual(by_idx[8].kind, "file")
        self.assertFalse(by_idx[8].clean)

        # Editing mod.py supersedes ALL earlier slices of mod.py regardless of range
        contents_edited = list(contents) + [
            _g_model_call("edit_file", {"Path": "/repo/mod.py"}),
            _g_func_resp("edit_file", {"success": True}),
        ]
        cands_edited = ws.find_file_bodies(
            contents_edited,
            clean_paths=None,
            evict_superseded_files=True,
        )
        by_idx_ed = {c.index: c for c in cands_edited}
        self.assertEqual(by_idx_ed[2].kind, "file_superseded")
        self.assertTrue(by_idx_ed[2].clean)
        self.assertEqual(by_idx_ed[4].kind, "file_superseded")
        self.assertTrue(by_idx_ed[4].clean)


class TestProxyWorkingSetGeminiPolicy(unittest.TestCase):
    def setUp(self):
        _clear_ws_env()
        ws_policy._LAST_PRUNE.clear()
        ws_policy._STATE_CACHE.clear()
        ws_policy._LAST_REFUSAL.clear()
        self.tmp = Path(tempfile.mkdtemp(prefix="tr_ws_gemini_"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.addCleanup(_clear_ws_env)
        os.environ["TOOLRECALL_DATA_DIR"] = str(self.tmp / "data")
        self.cfg_path = self.tmp / "ws.json"
        os.environ["TOOLRECALL_WORKING_SET_CONFIG"] = str(self.cfg_path)
        os.environ["TOOLRECALL_WORKING_SET_DECISIONS"] = str(self.tmp / "decisions.jsonl")
        os.environ["TOOLRECALL_WORKING_SET_STATE"] = str(self.tmp / "state.json")

    def test_gemini_cache_ratio_default_and_override(self):
        import toolrecall.config as tr_cfg

        # No cache_ratio in config -> Gemini uses provider-scoped default (google_gemini: 0.25)
        self.cfg_path.write_text(json.dumps({"enabled": True}), encoding="utf-8")
        with patch.object(tr_cfg, "DEFAULT_PATHS", []):
            cfg_gem = ws_policy._load_ws_config(is_gemini=True)
            cfg_oai = ws_policy._load_ws_config()
        self.assertEqual(cfg_gem["cache_ratio"], 0.25)
        self.assertEqual(cfg_oai["cache_ratio"], 0.10)
        self.assertEqual(cfg_gem["trigger_tokens"], 60_000)

        # Explicit working_set.json override wins
        self.cfg_path.write_text(json.dumps({"cache_ratio": 0.15}), encoding="utf-8")
        with patch.object(tr_cfg, "DEFAULT_PATHS", []):
            cfg_override = ws_policy._load_ws_config(is_gemini=True)
        self.assertEqual(cfg_override["cache_ratio"], 0.15)
        self.assertFalse(cfg_override["gemini_enabled"])

    def test_gemini_opt_in_default_off(self):
        import toolrecall.config as tr_cfg

        self.cfg_path.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "trigger_tokens": 500,
                    "target_tokens": 100,
                    "min_batch_tokens": 500,
                    "protect_last": 2,
                }
            ),
            encoding="utf-8",
        )
        huge_read = "def big_fn():\n    return " + ("z" * 16_000)
        body = {
            "contents": [
                _g_user_text("Inspect big.py."),
                _g_model_call("read_file", {"Path": "/repo/big.py"}),
                _g_func_resp("read_file", {"content": huge_read}),
                _g_model_text("Short answer."),
                _g_user_text("Continue."),
            ],
        }
        raw = json.dumps(body).encode("utf-8")
        with patch.object(tr_cfg, "DEFAULT_PATHS", []):
            out, st = ws_policy._maybe_working_set_body(
                raw,
                path="/v1beta/models/gemini-3-pro:streamGenerateContent?alt=sse",
            )
        self.assertIsNone(st)
        self.assertEqual(out, raw)

    def test_gemini_payback_gating_sticky_replay_and_envelope_preservation(self):
        import toolrecall.config as tr_cfg

        # Saved = ~1,250 tok; Tail (large protected message) = ~2,500 tok.
        # At Gemini default cache_ratio=0.05 and expected_turns=20:
        # payback = 1250 * 0.05 * 20 = 1250 < bust = 2500 * 0.95 = 2375 -> REFUSED!
        self.cfg_path.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "gemini_enabled": True,
                    "cache_ratio": 0.05,
                    "trigger_tokens": 500,
                    "target_tokens": 100,
                    "min_batch_tokens": 500,
                    "protect_last": 2,
                    "expected_turns": 20,
                }
            ),
            encoding="utf-8",
        )
        small_read = "line\n" * 1_000  # ~1,250 tok
        big_tail = "tail " * 2_000  # ~2,500 tok
        body_unprofitable = {
            "systemInstruction": {"parts": [{"text": "You are Agy."}]},
            "generationConfig": {"thinkingConfig": {"thinkingBudget": 1024}},
            "tools": [{"functionDeclarations": [{"name": "read_file"}]}],
            "contents": [
                _g_user_text("Start."),
                _g_model_call("read_file", {"Path": "/repo/small.py"}),
                _g_func_resp("read_file", {"content": small_read}),
                _g_model_text(big_tail),
                _g_user_text("Go."),
            ],
        }
        with patch.object(tr_cfg, "DEFAULT_PATHS", []):
            out_ref, st_ref = ws_policy._maybe_working_set_body(
                json.dumps(body_unprofitable).encode("utf-8"),
                path="/v1beta/models/gemini-3-pro:streamGenerateContent?alt=sse",
            )
        self.assertIsNone(st_ref)
        self.assertEqual(out_ref, json.dumps(body_unprofitable).encode("utf-8"))

        # Now increase saved file size so payback >= bust (>= 4,000 tok vs 500 tok tail)
        huge_read = "def big_fn():\n    return " + ("z" * 16_000)
        body_t1 = {
            "systemInstruction": {"parts": [{"text": "You are Agy."}]},
            "generationConfig": {"thinkingConfig": {"thinkingBudget": 1024}},
            "tools": [{"functionDeclarations": [{"name": "read_file"}]}],
            "contents": [
                _g_user_text("Inspect big.py."),
                _g_model_call("read_file", {"Path": "/repo/big.py"}),
                _g_func_resp("read_file", {"content": huge_read}),
                _g_model_text("Short answer."),
                _g_user_text("Continue."),
            ],
        }
        raw_t1 = json.dumps(body_t1).encode("utf-8")
        with patch.object(tr_cfg, "DEFAULT_PATHS", []):
            out_t1, st_t1 = ws_policy._maybe_working_set_body(
                raw_t1,
                path="/v1beta/models/gemini-3-pro:streamGenerateContent?alt=sse",
                run_id="agy-run-1",
            )
        self.assertIsNotNone(st_t1)
        assert st_t1 is not None
        self.assertEqual(st_t1["provider"], "gemini")
        self.assertEqual(st_t1["model"], "gemini-3-pro")
        self.assertEqual(st_t1["cache_write_ratio"], 1.0)
        self.assertEqual(st_t1["evicted_messages"], 1)

        sent_t1 = json.loads(out_t1.decode("utf-8"))
        # systemInstruction, generationConfig, tools untouched
        self.assertEqual(sent_t1["systemInstruction"], body_t1["systemInstruction"])
        self.assertEqual(sent_t1["generationConfig"], body_t1["generationConfig"])
        self.assertEqual(sent_t1["tools"], body_t1["tools"])
        self.assertIn(
            ws.POINTER_MARKER,
            sent_t1["contents"][2]["parts"][0]["functionResponse"]["response"]["content"],
        )

        # Turn 2 replays Turn 1's eviction identically even below trigger
        body_t2 = copy.deepcopy(body_t1)
        body_t2["contents"].extend([_g_model_text("Next."), _g_user_text("More.")])
        with patch.object(tr_cfg, "DEFAULT_PATHS", []):
            out_t2, st_t2 = ws_policy._maybe_working_set_body(
                json.dumps(body_t2).encode("utf-8"),
                path="/v1beta/models/gemini-3-pro:streamGenerateContent?alt=sse",
                run_id="agy-run-1",
            )
        self.assertIsNotNone(st_t2)
        sent_t2 = json.loads(out_t2.decode("utf-8"))
        self.assertEqual(sent_t2["contents"][: len(body_t1["contents"])], sent_t1["contents"])

        # Exact rerun of Turn 1 sends byte-identical body
        with patch.object(tr_cfg, "DEFAULT_PATHS", []):
            out_t1_rerun, _ = ws_policy._maybe_working_set_body(
                raw_t1,
                path="/v1beta/models/gemini-3-pro:streamGenerateContent?alt=sse",
                run_id="agy-run-1",
            )
        self.assertEqual(out_t1_rerun, out_t1)


if __name__ == "__main__":
    unittest.main()
