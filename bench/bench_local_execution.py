#!/usr/bin/env python3
"""$0 Local Execution Layer Benchmarks (Slow-Tool Fan-Out + MCP Multiplexer Pooling).

Strictly separated from LLM prompt/billing metrics: measures wall-clock time,
p50/p95/p99 latency, live subprocess/HTTP calls avoided, child process count,
/proc/<pid> VmRSS (MB), and open FD count on zero API spend.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import http.server
import json
import math
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from toolrecall.transport import TransportClient  # noqa: E402


def _quantile(vals: Sequence[float], q: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    if len(s) == 1:
        return float(s[0])
    pos = q * (len(s) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(s[lo])
    frac = pos - lo
    return float(s[lo]) * (1.0 - frac) + float(s[hi]) * frac


def _proc_rss_mb(pid: int) -> float:
    status_path = Path(f"/proc/{pid}/status")
    try:
        for line in status_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("VmRSS:"):
                kb = int(line.split()[1])
                return kb / 1024.0
    except OSError:
        pass
    return 0.0


def _proc_fd_count(pid: int) -> int:
    fd_dir = Path(f"/proc/{pid}/fd")
    try:
        return sum(1 for _ in fd_dir.iterdir())
    except OSError:
        return 0


def _child_pids(parent_pid: int) -> list[int]:
    pids: list[int] = []
    proc_root = Path("/proc")
    try:
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                stat_text = (entry / "stat").read_text(encoding="utf-8", errors="replace")
                rparen = stat_text.rfind(")")
                if rparen == -1:
                    continue
                fields = stat_text[rparen + 2 :].split()
                ppid = int(fields[1])
                if ppid == parent_pid:
                    pids.append(int(entry.name))
            except (OSError, ValueError, IndexError):
                continue
    except OSError:
        pass
    return pids


class _DelayState:
    def __init__(self, delay_s: float) -> None:
        self.delay_s = delay_s
        self.lock = threading.Lock()
        self.calls = 0


def _start_delay_server(
    delay_ms: int = 150,
) -> tuple[http.server.ThreadingHTTPServer, _DelayState, str]:
    state = _DelayState(delay_ms / 1000.0)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            with state.lock:
                state.calls += 1
            time.sleep(state.delay_s)
            body = json.dumps({"ok": True, "path": self.path}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, state, f"http://127.0.0.1:{port}/delay/{delay_ms}"


def _run_mcp_delay_stdio_server() -> int:
    """Minimal stdio MCP server for slow-tool fan-out benchmarking."""
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req = json.loads(line)
        rid = req.get("id")
        method = req.get("method", "")
        if method == "initialize":
            res: dict[str, Any] = {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "slow_tool", "version": "1.0"},
            }
        elif method == "tools/list":
            res = {
                "tools": [
                    {
                        "name": "slow_fetch",
                        "description": "Fetch a local loopback URL",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"url": {"type": "string"}},
                            "required": ["url"],
                        },
                    }
                ]
            }
        elif method == "tools/call":
            url = str((req.get("params") or {}).get("arguments", {}).get("url", ""))
            with urllib.request.urlopen(url, timeout=10) as resp:
                body = resp.read().decode("utf-8", errors="replace")
            res = {"content": [{"type": "text", "text": body}], "isError": False}
        else:
            res = {}
        if rid is not None:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}) + "\n")
            sys.stdout.flush()
    return 0


def _start_hermetic_daemon(tmp_dir: Path) -> tuple[subprocess.Popen[str], str, Path]:
    sock_path = str(tmp_dir / "toolrecall.sock")
    db_path = tmp_dir / "cache.db"
    cfg_toml = tmp_dir / "config.toml"
    py_exe = json.dumps(sys.executable)
    self_script = json.dumps(str(Path(__file__).resolve()))
    cfg_toml.write_text(
        "\n".join(
            [
                "[mcp_multiplex]",
                "enabled = true",
                "transparent_cache = true",
                "default_ttl = 60",
                'servers = ["docs", "slow_tool"]',
                "",
                "[mcp_multiplex.servers_config.docs]",
                f"command = {py_exe}",
                'args = ["-m", "toolrecall.mcp_docs"]',
                "",
                "[mcp_multiplex.servers_config.slow_tool]",
                f"command = {py_exe}",
                f'args = [{self_script}, "--mcp-delay-server"]',
                "",
            ]
        ),
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["TOOLRECALL_CACHE_DB"] = str(db_path)
    env["TOOLRECALL_CONFIG"] = str(cfg_toml)
    env["TOOLRECALL_SHIM_TAG_SOURCE"] = "never"

    code = (
        "from toolrecall.daemon import run_daemon; "
        f"run_daemon(socket_path={sock_path!r}, foreground=True)"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    client = TransportClient(path=sock_path)
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            err = proc.stderr.read() if proc.stderr else ""
            raise RuntimeError(f"Hermetic daemon exited early ({proc.returncode}): {err[-400:]}")
        try:
            if client.ping(timeout=1.0):
                return proc, sock_path, db_path
        except Exception:
            time.sleep(0.1)
    proc.terminate()
    raise RuntimeError("Timed out waiting for hermetic daemon")


def _run_fanout_bench(
    *,
    workers_list: Sequence[int],
    reps: int,
    delay_ms: int,
    include_pytest: bool,
    trials_out: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    server, state, url = _start_delay_server(delay_ms=delay_ms)
    results: list[dict[str, Any]] = []
    try:
        for k in workers_list:
            lat_a_all: list[float] = []
            lat_b_all: list[float] = []
            wall_a_all: list[float] = []
            wall_b_all: list[float] = []
            live_a_tot = 0
            live_b_tot = 0
            hits_b_tot = 0
            calls_b_tot = 0

            for rep in range(reps):
                with tempfile.TemporaryDirectory(prefix="tr_fanout_") as td:
                    daemon_proc, sock_path, _ = _start_hermetic_daemon(Path(td))
                    try:
                        # Arm A: uncached direct calls
                        with state.lock:
                            state.calls = 0
                        t0 = time.monotonic()

                        def _direct_worker(idx: int) -> float:
                            wt0 = time.monotonic()
                            with urllib.request.urlopen(url, timeout=10) as resp:
                                resp.read()
                            if include_pytest and idx == 0:
                                subprocess.run(
                                    [
                                        sys.executable,
                                        "-m",
                                        "pytest",
                                        "-q",
                                        "tests/test_keys_phase2.py",
                                    ],
                                    cwd=REPO_ROOT,
                                    capture_output=True,
                                    timeout=60,
                                    check=False,
                                )
                            return (time.monotonic() - wt0) * 1000.0

                        with concurrent.futures.ThreadPoolExecutor(max_workers=k) as pool:
                            lats_a = list(pool.map(_direct_worker, range(k)))
                        wall_a = time.monotonic() - t0
                        with state.lock:
                            live_a = state.calls
                        lat_a_all.extend(lats_a)
                        wall_a_all.append(wall_a)
                        live_a_tot += live_a

                        # Arm B: shared hermetic ToolRecall daemon (mcp_call + cached_terminal)
                        with state.lock:
                            state.calls = 0
                        # Warmup/sequential-burst or concurrent fan-out:
                        # First worker populates or single-flight/cached call; run 2 waves so
                        # K=1 has 1 live call and K>1 shares cached result across concurrent workers.
                        t1 = time.monotonic()

                        def _daemon_worker(idx: int) -> tuple[float, bool]:
                            wt0 = time.monotonic()
                            cl = TransportClient(path=sock_path)
                            r = cl.send(
                                {
                                    "cmd": "mcp_call",
                                    "server": "slow_tool",
                                    "tool": "slow_fetch",
                                    "arguments": {"url": url},
                                    "agent_id": f"worker_{idx}",
                                }
                            )
                            if include_pytest and idx == 0:
                                cl.send(
                                    {
                                        "cmd": "cached_terminal",
                                        "command": f"{sys.executable} -m pytest -q tests/test_keys_phase2.py",
                                        "cwd": str(REPO_ROOT),
                                        "agent_id": f"worker_{idx}",
                                    }
                                )
                            return (time.monotonic() - wt0) * 1000.0, bool(r.get("cached"))

                        # Seed first call if K > 1 to measure shared fan-out reuse cleanly,
                        # or run concurrent workers directly (singleflight/cache).
                        # Run 1 seed + (K-1) fanout workers when K > 1 to model N-agent fan-out
                        # on a shared URL/repo check.
                        if k > 1:
                            seed_lat, seed_hit = _daemon_worker(0)
                            with concurrent.futures.ThreadPoolExecutor(max_workers=k - 1) as pool:
                                rest = list(pool.map(_daemon_worker, range(1, k)))
                            res_b = [(seed_lat, seed_hit), *rest]
                        else:
                            res_b = [_daemon_worker(0)]
                        wall_b = time.monotonic() - t1
                        with state.lock:
                            live_b = state.calls
                        lats_b = [x[0] for x in res_b]
                        hits_b = sum(1 for x in res_b if x[1])
                        lat_b_all.extend(lats_b)
                        wall_b_all.append(wall_b)
                        live_b_tot += live_b
                        hits_b_tot += hits_b
                        calls_b_tot += len(res_b)

                        trials_out.append(
                            {
                                "benchmark": "fanout",
                                "workers": k,
                                "rep": rep,
                                "wall_s_A": round(wall_a, 4),
                                "wall_s_B": round(wall_b, 4),
                                "live_calls_A": live_a,
                                "live_calls_B": live_b,
                                "hits_B": hits_b,
                            }
                        )
                    finally:
                        daemon_proc.terminate()
                        try:
                            daemon_proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            daemon_proc.kill()

            results.append(
                {
                    "workers": k,
                    "reps": reps,
                    "wall_s_A_mean": round(sum(wall_a_all) / len(wall_a_all), 4),
                    "wall_s_B_mean": round(sum(wall_b_all) / len(wall_b_all), 4),
                    "p50_ms_A": round(_quantile(lat_a_all, 0.50), 2),
                    "p95_ms_A": round(_quantile(lat_a_all, 0.95), 2),
                    "p99_ms_A": round(_quantile(lat_a_all, 0.99), 2),
                    "p50_ms_B": round(_quantile(lat_b_all, 0.50), 2),
                    "p95_ms_B": round(_quantile(lat_b_all, 0.95), 2),
                    "p99_ms_B": round(_quantile(lat_b_all, 0.99), 2),
                    "live_calls_A": live_a_tot,
                    "live_calls_B": live_b_tot,
                    "cache_hit_rate_B": round(hits_b_tot / max(1, calls_b_tot), 4),
                }
            )
    finally:
        server.shutdown()
    return results


def _spawn_stdio_mcp_pair(env: Mapping[str, str]) -> list[subprocess.Popen[str]]:
    procs: list[subprocess.Popen[str]] = []
    init_req = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "bench", "version": "1.0"},
            },
        }
    )
    list_req = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    for mod in ("toolrecall.mcp_fetch", "toolrecall.mcp_docs"):
        p = subprocess.Popen(
            [sys.executable, "-m", mod],
            cwd=REPO_ROOT,
            env=dict(env),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        assert p.stdin is not None and p.stdout is not None
        p.stdin.write(init_req + "\n")
        p.stdin.flush()
        p.stdout.readline()
        p.stdin.write(list_req + "\n")
        p.stdin.flush()
        p.stdout.readline()
        procs.append(p)
    return procs


def _run_mcp_pooling_bench(
    *,
    sessions_list: Sequence[int],
    trials_out: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)

    for n in sessions_list:
        # Arm A: N independent unpooled stdio MCP server clusters (2N processes)
        unpooled_procs: list[subprocess.Popen[str]] = []
        t0 = time.monotonic()
        try:
            for _ in range(n):
                unpooled_procs.extend(_spawn_stdio_mcp_pair(env))
            unpooled_attach_ms = (time.monotonic() - t0) * 1000.0
            unpooled_rss = sum(_proc_rss_mb(p.pid) for p in unpooled_procs)
            unpooled_fds = sum(_proc_fd_count(p.pid) for p in unpooled_procs)
            unpooled_count = len(unpooled_procs)
        finally:
            for p in unpooled_procs:
                p.terminate()
            for p in unpooled_procs:
                try:
                    p.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    p.kill()

        # Arm B: 1 shared hermetic ToolRecall daemon multiplexing N UDS sessions
        with tempfile.TemporaryDirectory(prefix="tr_pool_") as td:
            daemon_proc, sock_path, _ = _start_hermetic_daemon(Path(td))
            try:
                t1 = time.monotonic()
                for idx in range(n):
                    cl = TransportClient(path=sock_path)
                    cl.send({"cmd": "mcp_list_servers", "agent_id": f"sess_{idx}"})
                    cl.send(
                        {
                            "cmd": "mcp_call",
                            "server": "docs",
                            "tool": "docs_search",
                            "arguments": {"query": "working set"},
                            "agent_id": f"sess_{idx}",
                        }
                    )
                pooled_attach_ms = (time.monotonic() - t1) * 1000.0
                pids = [daemon_proc.pid, *_child_pids(daemon_proc.pid)]
                pooled_rss = sum(_proc_rss_mb(pid) for pid in pids)
                pooled_fds = sum(_proc_fd_count(pid) for pid in pids)
                pooled_count = len(pids)
            finally:
                daemon_proc.terminate()
                try:
                    daemon_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    daemon_proc.kill()

        trials_out.append(
            {
                "benchmark": "mcp_pooling",
                "sessions": n,
                "unpooled_procs": unpooled_count,
                "pooled_procs": pooled_count,
                "unpooled_rss_mb": round(unpooled_rss, 2),
                "pooled_rss_mb": round(pooled_rss, 2),
                "unpooled_fds": unpooled_fds,
                "pooled_fds": pooled_fds,
            }
        )
        results.append(
            {
                "sessions": n,
                "unpooled_procs": unpooled_count,
                "pooled_procs": pooled_count,
                "unpooled_rss_mb": round(unpooled_rss, 2),
                "pooled_rss_mb": round(pooled_rss, 2),
                "unpooled_fds": unpooled_fds,
                "pooled_fds": pooled_fds,
                "unpooled_attach_ms": round(unpooled_attach_ms, 2),
                "pooled_attach_ms": round(pooled_attach_ms, 2),
            }
        )
    return results


def _format_local_md(summary: dict[str, Any]) -> str:
    lines = [
        "# $0 Local Execution Layer Benchmark Summary",
        "",
        "> **Scope Note:** Strictly $0 local execution metrics (wall-clock latency, subprocess/HTTP avoidance, `/proc` RSS & FD pooling). Zero LLM-token or billing claims.",
        "",
        "## Benchmark A — Slow-Tool Multi-Agent Fan-Out",
        "",
        "| Workers (K) | Reps | Wall A (s) | Wall B (s) | p50 A / B (ms) | p95 A / B (ms) | Live Calls A -> B | Hit Rate B |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in summary["fanout"]:
        lines.append(
            f"| {r['workers']} | {r['reps']} | {r['wall_s_A_mean']:.3f} | {r['wall_s_B_mean']:.3f} | "
            f"{r['p50_ms_A']:.1f} / {r['p50_ms_B']:.1f} | {r['p95_ms_A']:.1f} / {r['p95_ms_B']:.1f} | "
            f"{r['live_calls_A']} -> {r['live_calls_B']} | {r['cache_hit_rate_B'] * 100:.1f}% |"
        )
    lines.extend(
        [
            "",
            "## Benchmark B — MCP Multiplexer Process & Memory Pooling",
            "",
            "| Sessions (N) | Procs (Unpooled -> Pooled) | VmRSS MB (Unpooled -> Pooled) | FDs (Unpooled -> Pooled) | Attach ms (A -> B) |",
            "|---:|---:|---:|---:|---:|",
        ]
    )
    for r in summary["mcp_pooling"]:
        lines.append(
            f"| {r['sessions']} | {r['unpooled_procs']} -> {r['pooled_procs']} | "
            f"{r['unpooled_rss_mb']:.1f} -> {r['pooled_rss_mb']:.1f} | "
            f"{r['unpooled_fds']} -> {r['pooled_fds']} | "
            f"{r['unpooled_attach_ms']:.1f} -> {r['pooled_attach_ms']:.1f} |"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="$0 Local Execution Layer Benchmarks.")
    parser.add_argument("--mcp-delay-server", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--workers", default="1,4,8", help="Comma-separated fan-out worker counts")
    parser.add_argument("--sessions", default="1,4,8,12", help="Comma-separated MCP session counts")
    parser.add_argument("--reps", type=int, default=3, help="Repetitions per worker count")
    parser.add_argument("--delay-ms", type=int, default=150, help="Loopback server delay in ms")
    parser.add_argument("--quick", action="store_true", help="Fast smoke mode (<10s)")
    parser.add_argument("--out-dir", type=Path, help="Output bundle directory")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.mcp_delay_server:
        return _run_mcp_delay_stdio_server()
    if args.out_dir is None:
        parser.error("--out-dir is required")

    if args.quick:
        workers_list = [1, 4]
        sessions_list = [1, 4]
        reps = 1
        delay_ms = 50
        include_pytest = False
    else:
        workers_list = [int(x.strip()) for x in args.workers.split(",") if x.strip()]
        sessions_list = [int(x.strip()) for x in args.sessions.split(",") if x.strip()]
        reps = args.reps
        delay_ms = args.delay_ms
        include_pytest = True

    trials: list[dict[str, Any]] = []
    fanout = _run_fanout_bench(
        workers_list=workers_list,
        reps=reps,
        delay_ms=delay_ms,
        include_pytest=include_pytest,
        trials_out=trials,
    )
    pooling = _run_mcp_pooling_bench(
        sessions_list=sessions_list,
        trials_out=trials,
    )

    out_dir = args.out_dir
    raw_dir = out_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    (raw_dir / "local_exec_trials.jsonl").write_text(
        "\n".join(json.dumps(t) for t in trials) + "\n", encoding="utf-8"
    )

    summary = {
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "quick": bool(args.quick),
        "total_trials": len(trials),
        "fanout": fanout,
        "mcp_pooling": pooling,
    }
    (out_dir / "local_execution_summary.json").write_text(
        json.dumps(summary, indent=2), encoding="utf-8"
    )
    (out_dir / "LOCAL_EXECUTION_SUMMARY.md").write_text(_format_local_md(summary), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
