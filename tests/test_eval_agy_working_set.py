"""Tests for bench/eval_agy_working_set.py offline replay and A/B arm evaluator."""

from __future__ import annotations

import csv
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from bench import eval_agy_working_set as eval_agy


class TestEvalAgyWorkingSet(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tr_test_eval_agy_"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def test_synthetic_smoke_fires_waves_and_preserves_invariants(self):
        out_json = self.tmp / "smoke.json"
        rc = eval_agy.main(["--synthetic-smoke", "--json-out", str(out_json)])
        self.assertEqual(rc, 0)
        data = json.loads(out_json.read_text(encoding="utf-8"))
        self.assertGreaterEqual(data["waves_fired"], 1)
        self.assertEqual(data["invariant_errors"], [])
        self.assertTrue(data["sticky_determinism_ok"])
        self.assertLess(data["peak_after"], data["peak_before"])

    def test_paired_arm_evaluation_separates_input_and_output_pricing(self):
        base_dir = self.tmp / "baseline"
        ws_dir = self.tmp / "working_set"
        (base_dir / "brain" / "c1" / ".system_generated" / "logs").mkdir(parents=True)
        (ws_dir / "brain" / "c2" / ".system_generated" / "logs").mkdir(parents=True)

        header = [
            "timestamp",
            "cache_status",
            "target_host",
            "target_path",
            "request_hash",
            "prompt_tokens",
            "completion_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "cost_usd",
            "dedup_tokens",
            "cache_discount_usd",
            "prefix_hash",
            "cache_bust_tokens",
            "agent_id",
            "model",
            "session",
        ]
        with (base_dir / "proxy_usage.csv").open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(header)
            w.writerow(
                [
                    1000.0,
                    "STREAM",
                    "generativelanguage.googleapis.com",
                    "/v1beta/models/gemini-2.5-pro:streamGenerateContent",
                    "h1",
                    200_000,
                    1_500,
                    150_000,
                    0,
                    0.0,
                    0,
                    0.0,
                    "",
                    0,
                    "antigravity",
                    "gemini-2.5-pro",
                    "s0",
                ]
            )
            w.writerow(
                [
                    1010.0,
                    "STREAM",
                    "generativelanguage.googleapis.com",
                    "/v1beta/models/gemini-2.5-pro:streamGenerateContent",
                    "h2",
                    250_000,
                    1_500,
                    200_000,
                    0,
                    0.0,
                    0,
                    0.0,
                    "",
                    0,
                    "antigravity",
                    "gemini-2.5-pro",
                    "s0",
                ]
            )

        with (ws_dir / "proxy_usage.csv").open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(header)
            w.writerow(
                [
                    2000.0,
                    "STREAM",
                    "generativelanguage.googleapis.com",
                    "/v1beta/models/gemini-2.5-pro:streamGenerateContent",
                    "h3",
                    120_000,
                    1_600,
                    80_000,
                    0,
                    0.0,
                    0,
                    0.0,
                    "",
                    0,
                    "antigravity",
                    "gemini-2.5-pro",
                    "s1",
                ]
            )
            w.writerow(
                [
                    2010.0,
                    "STREAM",
                    "generativelanguage.googleapis.com",
                    "/v1beta/models/gemini-2.5-pro:streamGenerateContent",
                    "h4",
                    130_000,
                    1_400,
                    110_000,
                    0,
                    0.0,
                    0,
                    0.0,
                    "",
                    0,
                    "antigravity",
                    "gemini-2.5-pro",
                    "s1",
                ]
            )

        (ws_dir / "working_set_decisions.jsonl").write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "ts": 1999.0,
                            "allowed": True,
                            "provider": "gemini",
                            "saved_tokens": 50_000,
                        }
                    ),
                    json.dumps({"ts": 1999.0, "type": "wave_measured", "measured_drop": 80_000}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        (base_dir / "results.jsonl").write_text(
            json.dumps({"task": "t1", "passed": True, "wall_s": 40.0}) + "\n", encoding="utf-8"
        )
        (ws_dir / "results.jsonl").write_text(
            json.dumps({"task": "t1", "passed": True, "wall_s": 35.0}) + "\n", encoding="utf-8"
        )
        (base_dir / "brain" / "c1" / ".system_generated" / "logs" / "transcript.jsonl").write_text(
            json.dumps({"type": "USER_INPUT", "content": "<CONTEXT_SUMMARY> compacted"}) + "\n",
            encoding="utf-8",
        )
        (ws_dir / "brain" / "c2" / ".system_generated" / "logs" / "transcript.jsonl").write_text(
            json.dumps({"type": "USER_INPUT", "content": "ok"}) + "\n",
            encoding="utf-8",
        )

        out_json = self.tmp / "arms.json"
        rc = eval_agy.main(
            [
                "--arm",
                f"baseline={base_dir}",
                "--arm",
                f"working_set={ws_dir}",
                "--input-rate",
                "1.50",
                "--cached-rate",
                "0.075",
                "--output-rate",
                "6.00",
                "--json-out",
                str(out_json),
            ]
        )
        self.assertEqual(rc, 0)
        res = json.loads(out_json.read_text(encoding="utf-8"))
        b, w = res["arms"]
        self.assertEqual(b["prompt_tokens"], 450_000)
        self.assertEqual(w["prompt_tokens"], 250_000)
        self.assertEqual(w["peak_prompt"], 130_000)
        self.assertEqual(w["evicted_measured"], 80_000)
        self.assertEqual(b["native_compactions"], 1)
        self.assertEqual(w["native_compactions"], 0)
        self.assertLess(w["pricing"]["input_only_usd"], b["pricing"]["input_only_usd"])
        self.assertIsNotNone(w["pricing"]["total_repriced_usd"])

    def test_replay_pairs_real_generic_steps_and_prefers_transcript_full(self):
        logs_dir = self.tmp / "logs"
        logs_dir.mkdir(parents=True)
        compact_path = logs_dir / "transcript.jsonl"
        full_path = logs_dir / "transcript_full.jsonl"

        real_file_body = "def real_impl(x):\n    return x * 2\n" * 600
        real_cmd_out = "PASSED test_real\n" * 400
        compact_steps = [
            {"type": "USER_INPUT", "content": "Inspect real_impl.py"},
            {
                "type": "PLANNER_RESPONSE",
                "thinking": "Reading real_impl.py first.",
                "tool_calls": [
                    {"name": "read_file", "args": {"Path": "/repo/real_impl.py"}},
                    {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
                ],
            },
            {"type": "GENERIC", "content": "TRUNCATED...", "truncated_fields": ["content"]},
            {"type": "GENERIC", "content": "TRUNCATED...", "truncated_fields": ["content"]},
            {"type": "PLANNER_RESPONSE", "content": "Done."},
        ]
        full_steps = [
            {"type": "USER_INPUT", "content": "Inspect real_impl.py"},
            {
                "type": "PLANNER_RESPONSE",
                "thinking": "Reading real_impl.py first.",
                "tool_calls": [
                    {"name": "read_file", "args": {"Path": "/repo/real_impl.py"}},
                    {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
                ],
            },
            {"type": "GENERIC", "content": real_file_body},
            {"type": "GENERIC", "content": real_cmd_out},
            {"type": "PLANNER_RESPONSE", "content": "Final check."},
            {
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "read_file", "args": {"Path": "/repo/small_1.py"}}],
            },
            {"type": "GENERIC", "content": "x = 1\n"},
            {"type": "USER_INPUT", "content": "Check small_2 next."},
            {
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "read_file", "args": {"Path": "/repo/small_2.py"}}],
            },
            {"type": "GENERIC", "content": "y = 2\n"},
            {"type": "USER_INPUT", "content": "Any other checks?"},
            {"type": "PLANNER_RESPONSE", "content": "Checking final status."},
            {"type": "USER_INPUT", "content": "Summarize please."},
            {"type": "PLANNER_RESPONSE", "content": "Complete."},
        ]
        compact_path.write_text(
            "\n".join(json.dumps(s) for s in compact_steps) + "\n", encoding="utf-8"
        )
        full_path.write_text("\n".join(json.dumps(s) for s in full_steps) + "\n", encoding="utf-8")

        turns = eval_agy.load_gemini_turns_from_transcript(compact_path)
        self.assertGreaterEqual(len(turns), 3)
        first_resp_parts = turns[0]["contents"][2]["parts"]
        self.assertEqual(
            first_resp_parts[0]["functionResponse"]["response"]["content"], real_file_body
        )
        self.assertEqual(
            first_resp_parts[1]["functionResponse"]["response"]["output"], real_cmd_out
        )

        report = eval_agy.run_replay_eval(
            turns,
            trigger_tokens=1_000,
            target_tokens=500,
            min_batch_tokens=500,
        )
        self.assertGreaterEqual(report["waves_fired"], 1)
        self.assertEqual(report["invariant_errors"], [])
        self.assertTrue(report["sticky_determinism_ok"])
        self.assertIn("modeled_rebuild_premium_tok_equiv", report)
        self.assertIn("modeled_net_input_tok_equiv", report)

    def test_rebuild_premium_and_symmetric_slice_repeat_reads(self):
        base_dir = self.tmp / "base_sym"
        ws_dir = self.tmp / "ws_sym"
        base_dir.mkdir()
        ws_dir.mkdir()

        # Baseline has NO working_set_decisions.jsonl, 2 disjoint reads + 1 overlapping repeat
        (base_dir / "transcript.jsonl").write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "tool_calls": [
                                {
                                    "name": "read_file",
                                    "args": {"Path": "/repo/a.py", "StartLine": 1, "EndLine": 100},
                                }
                            ],
                        }
                    ),
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "tool_calls": [
                                {
                                    "name": "read_file",
                                    "args": {
                                        "Path": "/repo/a.py",
                                        "StartLine": 101,
                                        "EndLine": 200,
                                    },
                                }
                            ],
                        }
                    ),
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "tool_calls": [
                                {
                                    "name": "read_file",
                                    "args": {"Path": "/repo/a.py", "StartLine": 1, "EndLine": 100},
                                }
                            ],
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        base_res = eval_agy.evaluate_arm("baseline", base_dir)
        self.assertEqual(base_res["total_file_reads"], 3)
        self.assertEqual(base_res["repeat_file_reads"], 1)

        header = [
            "timestamp",
            "cache_status",
            "target_host",
            "target_path",
            "request_hash",
            "prompt_tokens",
            "completion_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "cost_usd",
            "dedup_tokens",
            "cache_discount_usd",
            "prefix_hash",
            "cache_bust_tokens",
            "agent_id",
            "model",
            "session",
        ]
        with (ws_dir / "proxy_usage.csv").open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(header)
            # Non-wave row: 5,000 uncached
            w.writerow(
                [
                    1000.0,
                    "STREAM",
                    "h",
                    "/p",
                    "h1",
                    50_000,
                    100,
                    45_000,
                    0,
                    0,
                    0,
                    0,
                    "",
                    0,
                    "agy",
                    "m",
                    "s",
                ]
            )
            # Wave row at ts=1010: 25,000 uncached -> spike = 20,000
            w.writerow(
                [
                    1010.0,
                    "STREAM",
                    "h",
                    "/p",
                    "h2",
                    40_000,
                    100,
                    15_000,
                    0,
                    0,
                    0,
                    0,
                    "",
                    0,
                    "agy",
                    "m",
                    "s",
                ]
            )

        (ws_dir / "working_set_decisions.jsonl").write_text(
            json.dumps(
                {
                    "ts": 1009.5,
                    "allowed": True,
                    "saved_tokens": 30_000,
                    "tail_tokens": 18_000,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        ws_res = eval_agy.evaluate_arm(
            "working_set",
            ws_dir,
            input_rate_per_m=1.00,
            cached_rate_per_m=0.10,
            output_rate_per_m=2.00,
        )
        self.assertEqual(ws_res["wave_tail_tokens_est"], 18_000)
        self.assertEqual(ws_res["wave_uncached_spike_tokens"], 20_000)
        self.assertAlmostEqual(ws_res["pricing"]["rebuild_premium_est_usd"], 0.0162, places=6)
        self.assertAlmostEqual(ws_res["pricing"]["rebuild_premium_measured_usd"], 0.018, places=6)


if __name__ == "__main__":
    unittest.main()
