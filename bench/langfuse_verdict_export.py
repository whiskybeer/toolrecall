"""Langfuse adapter eval-loop benchmark — exported-verdict verification.

Simulates the Langfuse dataset-experiment loop against a REAL OTLP export
sink, so the numbers describe what Langfuse would ingest, not in-process state:

  - N dataset items, each does 2 deterministic tool calls (a real local HTTP
    fetch plus a deterministic parse), re-run R times (eval re-runs).
  - Two arms, one subprocess each, separate named DBs, identical workload:
      naive  — @cached_tool(ttl=0)   (bypass; every call executes live)
      cached — @cached_tool(ttl=300)
  - Each arm's own HTTP sink receives the SDK's actual OTLP exports. The arm
    counts the verdict occurrences in its exported bytes (hit / miss) and
    verifies the experiment-arm metadata survives next to the verdict
    (merge integrity).

This benchmark measures TOOL RE-EXECUTION AVOIDANCE and verdict
observability. It does NOT bill an LLM — no token savings are claimed
here; billed numbers need their own per-arm billing run.

Run (venv with langfuse installed, worktree on PYTHONPATH):

    PYTHONPATH=. <venv>/bin/python bench/langfuse_verdict_export.py

Writes bench/results/langfuse_verdict_export_<UTC>.json.
DB naming follows the repo convention: {project}-{purpose}-{arm}-s{seed};
an existing DB is never overwritten — a fresh run gets a fresh stamp.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

N_ITEMS = 8  # dataset items
N_RUNS = 3  # eval re-runs
TABLE_ROWS = 100  # ~1.5 KB of table per doc

# ---- OTLP export sink: receives what Langfuse would ingest ---------------------


class _SinkHandler(BaseHTTPRequestHandler):
    sink = None

    def do_POST(self):  # noqa: N802 — http.server API
        body = self.rfile.read(int(self.headers.get("content-length", 0)))
        # The v5 SDK gzip-compresses span batches by default (LANGFUSE_OTEL_
        # COMPRESSION) — decompress before counting, else every byte search
        # misses the verdict.
        if body[:2] == b"\x1f\x8b":
            import gzip

            try:
                body = gzip.decompress(body)
                self.sink.gzipped += 1
            except OSError:
                pass  # count raw bytes if decompression fails
        self.sink.bodies.append(body)
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


class OTLPSink:
    def __init__(self):
        self.bodies = []
        self.gzipped = 0
        self._handler = type("_BoundHandler", (_SinkHandler,), {"sink": self})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def count(self, needle: bytes) -> int:
        return b"".join(self.bodies).count(needle)


# ---- Deterministic docs fixture server ------------------------------------------


class _DocsHandler(BaseHTTPRequestHandler):
    docs = {}

    def do_GET(self):  # noqa: N802 — http.server API
        body = self.docs.get(self.path)
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("content-type", "text/html")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def start_docs_server() -> tuple[int, list[str]]:
    paths = [f"/docs/page-{i}.html" for i in range(N_ITEMS)]
    rows = "| col_a | col_b | col_c |\n" + "".join(
        f"| bug_{i} | fix_{i} | {i * 17} |\n" for i in range(TABLE_ROWS)
    )
    for p in paths:
        _DocsHandler.docs[p] = (
            f"<html><body><pre>{'#' * 40}\n{rows}\n{'#' * 40}</pre></body></html>"
        ).encode("utf-8")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _DocsHandler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return port, [f"http://127.0.0.1:{port}{p}" for p in paths]


# ---- One arm: the eval loop from docs/langfuse-adapter.md ------------------------


def run_arm(arm: str, sink: OTLPSink) -> dict:
    # LANGFUSE_BASE_URL is the v5 SDK's live knob — LANGFUSE_HOST is
    # deprecated and was silently ignored by 5.2.0 (exporter went to the
    # default cloud URL). Set both so 4.x SDKs also route to the sink.
    os.environ["LANGFUSE_PUBLIC_KEY"] = "pk-lf-bench"
    os.environ["LANGFUSE_SECRET_KEY"] = "sk-lf-bench"
    os.environ["LANGFUSE_BASE_URL"] = f"http://127.0.0.1:{sink.port}"
    os.environ["LANGFUSE_HOST"] = f"http://127.0.0.1:{sink.port}"

    from langfuse import get_client  # real SDK

    import toolrecall.client as tr_client
    from toolrecall.adapters.langfuse import cached_tool

    tr_client.daemon_running = lambda: True  # real in-process cache path

    _, urls = DOCS
    client = get_client()
    executions = {"fetch_page": 0, "parse_table": 0}
    ttl = 0 if arm == "naive" else 300

    @cached_tool(ttl=ttl)
    def fetch_page(url: str) -> str:
        executions["fetch_page"] += 1
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.read().decode("utf-8")

    @cached_tool(ttl=ttl)
    def parse_table(text: str) -> dict:
        executions["parse_table"] += 1
        pairs = re.findall(r"\|\s*(bug_\d+)\s*\|\s*(fix_\d+)", text)
        return {"rows": len(pairs), "first": list(pairs[0]) if pairs else None}

    run_times = []
    arm_tag = f"langfuse-verdict-export-{arm}"
    with client.start_as_current_observation(
        name="eval-arm", as_type="span", metadata={"experiment_arm": arm_tag}
    ) as span:
        for _run in range(N_RUNS):
            t0 = time.perf_counter()
            for url in urls:
                # Per-tool observation spans — the way Langfuse documents tool
                # instrumentation. Each verdict rides its own observation, so
                # the exported trace shows per-call hit/miss instead of one
                # overwritten verdict on the parent span.
                with client.start_as_current_observation(name="fetch_page", as_type="tool"):
                    page = fetch_page(url)
                with client.start_as_current_observation(name="parse_table", as_type="tool"):
                    parse_table(page)
            run_times.append(time.perf_counter() - t0)
        span.update(metadata={"run_count": N_RUNS})  # merge-friendliness

    get_client().flush()
    time.sleep(1.0)  # exporter drain
    return {
        "arm": arm,
        "ttl": ttl,
        "real_executions": executions,
        "tool_calls": N_ITEMS * N_RUNS * 2,
        "run_wall_s": [round(t, 4) for t in run_times],
        "total_wall_s": round(sum(run_times), 4),
        # Sink-side counts = what Langfuse would actually ingest:
        "exported_batches": len(sink.bodies),
        "exported_gzipped_batches": sink.gzipped,
        "exported_bytes": sum(len(b) for b in sink.bodies),
        "exported_verdict_attrs": sink.count(b"toolrecall"),
        "exported_hit_true": sink.count(b'"hit":true') + sink.count(b'"hit": true'),
        "exported_hit_false": sink.count(b'"hit":false') + sink.count(b'"hit": false'),
        "exported_arm_tag": sink.count(arm_tag.encode()),
    }


DOCS = None  # set in main()


def child_main(arm: str, out_path: str):
    global DOCS
    sink = OTLPSink()
    port, urls = start_docs_server()
    DOCS = (port, urls)
    result = run_arm(arm, sink)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2, sort_keys=True)


# ---- Parent: run both arms, merge ------------------------------------------------


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--arm", choices=["naive", "cached"])
    parser.add_argument("--out", help="child mode: write this arm's JSON here")
    args = parser.parse_args()

    if args.arm:
        child_main(args.arm, args.out)
        return

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = f"/tmp/tr-bench-langfuseverdict-{stamp}"
    results_path = os.path.join(root, f"bench/results/langfuse_verdict_export_{stamp}.json")
    if os.path.exists(results_path):
        sys.exit(f"refusing to overwrite existing benchmark output: {results_path}")

    port, urls = start_docs_server()
    global DOCS
    DOCS = (port, urls)

    merged = {
        "n_items": N_ITEMS,
        "n_runs": N_RUNS,
        "tool_calls": N_ITEMS * N_RUNS * 2,
        "arms": {},
    }
    for arm in ("naive", "cached"):
        out = f"{base}-{arm}-s1.json"
        env = dict(
            os.environ,
            PYTHONPATH=root,
            TOOLRECALL_NO_AUTOSTART="1",
            TOOLRECALL_DOCS_INDEX_TTL="0",
            TOOLRECALL_CACHE_DB=f"{base}-{arm}-s1.db",
            TOOLRECALL_KNOWLEDGE_DB=f"{base}-{arm}-s1-knowledge.db",
        )
        proc = subprocess.run(
            [sys.executable, __file__, "--arm", arm, "--out", out],
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
            cwd=root,
        )
        if proc.returncode != 0:
            sys.stderr.write(proc.stderr[-2000:])
            sys.exit(f"arm {arm} failed (rc={proc.returncode})")
        with open(out, encoding="utf-8") as f:
            merged["arms"][arm] = json.load(f)

    naive, cached = merged["arms"]["naive"], merged["arms"]["cached"]
    naive_exec = sum(naive["real_executions"].values())
    cached_exec = sum(cached["real_executions"].values())
    merged["summary"] = {
        "naive_executions": naive_exec,
        "cached_executions": cached_exec,
        "executions_avoided": naive_exec - cached_exec,
        "wall_ratio_naive_over_cached": round(
            naive["total_wall_s"] / max(cached["total_wall_s"], 1e-9), 2
        ),
        "verdict_attrs_exported_cached": cached["exported_verdict_attrs"],
        "hit_true_exported_cached": cached["exported_hit_true"],
        "miss_false_exported_cached": cached["exported_hit_false"],
        "arm_tag_exported_cached": cached["exported_arm_tag"],
        "method_note": (
            "Exported counts are byte-occurrence tallies of the OTLP payloads "
            "a real Langfuse instance would ingest; tool-level wall-time "
            "differences only — no LLM billed in this benchmark."
        ),
    }

    os.makedirs(os.path.dirname(results_path), exist_ok=True)
    with open(results_path, "w", encoding="utf-8") as f:
        json.dump(merged, f, indent=2, sort_keys=True)
    print(json.dumps(merged, indent=2, sort_keys=True))
    print(f"\nwritten: {results_path}")


if __name__ == "__main__":
    main()
