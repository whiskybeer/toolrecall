"""Anthropic-lane accounting (usage.py:anthropic_lane) — hermetic.

Pins the contract the dashboards rely on: only api.anthropic.com rows inside the
window count, tokens aggregate exactly, sessions/agents/models are attributed,
and the tail reader (the 24h fast path) agrees with a full-file parse.
"""

import csv
import os
import time

from toolrecall.proxy import usage

HEADER = [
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


def _row(
    ts,
    host="api.anthropic.com",
    pt=1000,
    ct=10,
    crt=400,
    cwt=50,
    agent="claude-code",
    model="claude-sonnet-4-5",
    session="cc-1",
    cost=0.0,
    status="STREAM",
):
    return [
        ts,
        status,
        host,
        "/v1/messages",
        "h",
        pt,
        ct,
        crt,
        cwt,
        cost,
        0,
        0.0,
        "p",
        0,
        agent,
        model,
        session,
    ]


def _write(path, rows):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(HEADER)
        w.writerows(rows)


def _point_at(tmp_path, monkeypatch, rows):
    p = str(tmp_path / "proxy_usage.csv")
    _write(p, rows)
    monkeypatch.setattr(usage, "_USAGE_LOG_PATH", p)
    return p


def test_lane_counts_only_anthropic_rows_in_window(tmp_path, monkeypatch):
    now = time.time()
    _point_at(
        tmp_path,
        monkeypatch,
        [
            _row(now - 60),  # counted
            _row(now - 120, pt=2000, session="cc-2"),  # counted, other session
            _row(now - 90, host="openrouter.ai"),  # other lane: ignored
            _row(now - 3 * 86400),  # outside 24h: ignored
        ],
    )
    lane = usage.anthropic_lane(1.0)
    assert lane["requests"] == 2
    assert lane["sent"] == 3000
    assert lane["cache_read"] == 800 and lane["cache_write"] == 100
    assert lane["sessions"] == 2
    assert lane["agents"] == {"claude-code": 2}


def test_lane_marks_unattributed_rows(tmp_path, monkeypatch):
    now = time.time()
    _point_at(
        tmp_path,
        monkeypatch,
        [
            _row(now - 30, agent="", model="", session=""),
            _row(now - 20),
        ],
    )
    lane = usage.anthropic_lane(1.0)
    assert lane["requests"] == 2
    assert lane["unattributed"] == 1
    assert lane["agents"].get("(none)") == 1
    assert lane["models"].get("(unknown)") == 1


def test_lane_accepts_pre_v5_rows(tmp_path, monkeypatch):
    """Rows written before the attribution columns existed must still count."""
    now = time.time()
    p = str(tmp_path / "proxy_usage.csv")
    with open(p, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(HEADER[:14])
        w.writerow(_row(now - 45)[:14])
    monkeypatch.setattr(usage, "_USAGE_LOG_PATH", p)
    lane = usage.anthropic_lane(1.0)
    assert lane["requests"] == 1 and lane["sent"] == 1000
    assert lane["sessions"] == 0 and lane["unattributed"] == 1


def test_lane_empty_and_missing_are_zero(tmp_path, monkeypatch):
    p = _point_at(tmp_path, monkeypatch, [])
    lane = usage.anthropic_lane(1.0)
    assert lane["requests"] == 0 and lane["share_pct"] == 0.0
    monkeypatch.setattr(usage, "_USAGE_LOG_PATH", p + ".missing")
    assert usage.anthropic_lane(1.0)["requests"] == 0


def test_tail_reader_matches_full_parse(tmp_path, monkeypatch):
    """The 24h fast path must CONTAIN every recent row a full read would find."""
    now = time.time()
    rows = [_row(now - i * 60) for i in range(1, 200)]
    rows += [_row(now - 5 * 86400 - i * 60) for i in range(1, 400)]
    p = _point_at(tmp_path, monkeypatch, rows)
    tail = usage._iter_usage_rows_tail(1.0)
    with open(p, newline="") as f:
        allrows = [r for r in csv.DictReader(f) if float(r["timestamp"]) >= now - 86400]
    recent_tail = [r for r in tail if float(r["timestamp"]) >= now - 86400]
    assert len(recent_tail) == len(allrows) == 199
    assert {r["timestamp"] for r in recent_tail} == {r["timestamp"] for r in allrows}


def test_wave_drop_is_measured_from_the_provider_not_the_estimate(tmp_path, monkeypatch):
    """The provider's prompt delta wins: saved_tokens is chars/4 and ~1.8x low."""
    now = time.time()
    _point_at(
        tmp_path,
        monkeypatch,
        [
            _row(now - 180, pt=225_627),
            _row(now - 60, pt=120_404, crt=0, cwt=76_938),
            _row(now - 20, pt=200_000),
        ],
    )
    dec = str(tmp_path / "working_set_decisions.jsonl")
    with open(dec, "w") as f:
        f.write(
            '{"ts": %f, "allowed": true, "provider": "anthropic", "saved_tokens": 60553}\n'
            % (now - 90)
        )
    monkeypatch.setattr(usage, "_USAGE_LOG_PATH", str(tmp_path / "proxy_usage.csv"))
    monkeypatch.setattr("toolrecall.proxy.working_set_policy._resolve_decisions_path", lambda: dec)
    lane = usage.anthropic_lane(1.0)
    assert lane["evicted_estimated"] == 60_553
    assert lane["evicted"] == 105_223
    assert lane["calibration"] == 1.74
    assert lane["waves_measured"] == 1
    assert lane["peak_prompt"] == 225_627
    # Counterfactual is per request: the 200k row plus what had been evicted by then.
    assert lane["counterfactual_peak"] == 305_223
    assert lane["headroom_pct"] == 26.1  # 1 - 225,627 / 305,223


def test_headroom_does_not_double_count_a_wave_after_the_peak(tmp_path, monkeypatch):
    """A wave that fires AFTER the peak cannot have made that peak smaller.

    Live case: the deepest prompt (488,689) came just before wave 3, so adding all
    three waves to it overstated the counterfactual by wave 3's 157,838 tokens.
    """
    now = time.time()
    _point_at(
        tmp_path,
        monkeypatch,
        [
            _row(now - 300, pt=900_000),
            _row(now - 180, pt=1_000_000),
            _row(now - 60, pt=700_000),
        ],
    )
    dec = str(tmp_path / "working_set_decisions.jsonl")
    with open(dec, "w") as f:
        f.write(
            '{"ts": %f, "allowed": true, "provider": "anthropic", "saved_tokens": 200000}\n'
            % (now - 240)
        )
        f.write(
            '{"ts": %f, "allowed": true, "provider": "anthropic", "saved_tokens": 300000}\n'
            % (now - 90)
        )
    monkeypatch.setattr(usage, "_USAGE_LOG_PATH", str(tmp_path / "proxy_usage.csv"))
    monkeypatch.setattr("toolrecall.proxy.working_set_policy._resolve_decisions_path", lambda: dec)
    lane = usage.anthropic_lane(1.0)
    assert lane["peak_prompt"] == 1_000_000
    # At the peak only wave 1 (200k) had fired: 1.0M + 200k = 1.2M. Adding wave 2
    # (300k) to it — the old formula — would claim 1.5M and 33.3 %.
    assert lane["counterfactual_peak"] == 1_200_000
    assert lane["headroom_pct"] == 16.7  # 1 - 1,000,000 / 1,200,000


def test_headroom_ignores_a_wave_that_fired_after_the_last_request(tmp_path, monkeypatch):
    now = time.time()
    _point_at(tmp_path, monkeypatch, [_row(now - 120, pt=500_000), _row(now - 60, pt=520_000)])
    dec = str(tmp_path / "working_set_decisions.jsonl")
    with open(dec, "w") as f:
        f.write(
            '{"ts": %f, "allowed": true, "provider": "anthropic", "saved_tokens": 100000}\n'
            % (now - 30)
        )
    monkeypatch.setattr(usage, "_USAGE_LOG_PATH", str(tmp_path / "proxy_usage.csv"))
    monkeypatch.setattr("toolrecall.proxy.working_set_policy._resolve_decisions_path", lambda: dec)
    lane = usage.anthropic_lane(1.0)
    assert lane["counterfactual_peak"] == 520_000  # no request carried the eviction
    assert lane["headroom_pct"] == 0.0


def test_list_price_value_uses_model_rates_and_measured_drop(tmp_path, monkeypatch):
    """List-price value prices reads at the cache-read rate and rewrites as writes."""
    now = time.time()
    _point_at(
        tmp_path,
        monkeypatch,
        [
            _row(now - 300, pt=200_000, model="claude-opus-5-5"),
            _row(now - 240, pt=100_000, crt=0, cwt=76_938, model="claude-opus-5-5"),
            _row(now - 180, pt=120_000, crt=120_000, cwt=0, model="claude-opus-5-5"),
        ],
    )
    dec = str(tmp_path / "working_set_decisions.jsonl")
    with open(dec, "w") as f:
        f.write(
            '{"ts": %f, "allowed": true, "provider": "anthropic", "saved_tokens": 60553,'
            ' "session": "cc-1"}\n' % (now - 270)
        )
    monkeypatch.setattr(usage, "_USAGE_LOG_PATH", str(tmp_path / "proxy_usage.csv"))
    monkeypatch.setattr("toolrecall.proxy.working_set_policy._resolve_decisions_path", lambda: dec)
    lane = usage.anthropic_lane(1.0)
    assert lane["evicted"] == 100_000  # measured drop, not the 60,553 estimate
    # one rewrite at Opus $8 + one read at $0.20, minus the 76,938-token bust at $7.80
    assert lane["list_price_saved_usd"] == 0.22
    assert lane["priced_turns"] == 2


def test_share_pct_is_evicted_over_sent_plus_evicted(tmp_path, monkeypatch):
    now = time.time()
    p = _point_at(tmp_path, monkeypatch, [_row(now - 60, pt=900_000)])
    dec = str(tmp_path / "working_set_decisions.jsonl")
    with open(dec, "w") as f:
        f.write(
            '{"ts": %f, "allowed": true, "provider": "anthropic", "saved_tokens": 100000}\n'
            % (now - 30)
        )
        f.write(
            '{"ts": %f, "allowed": true, "provider": "openai", "saved_tokens": 500000}\n'
            % (now - 30)
        )
        f.write('{"ts": %f, "allowed": false, "provider": "anthropic", "reason": "below"}\n' % now)
    monkeypatch.setattr(usage, "_USAGE_LOG_PATH", p)
    monkeypatch.setattr("toolrecall.proxy.working_set_policy._resolve_decisions_path", lambda: dec)
    lane = usage.anthropic_lane(1.0)
    assert lane["waves"] == 1 and lane["evicted"] == 100_000
    assert lane["share_pct"] == 10.0  # 100k / (900k + 100k)
    # No request after the wave, so there is no measured post-wave depth yet:
    # the counterfactual equals the observed peak and headroom is 0.
    assert lane["peak_prompt"] == 900_000
    assert lane["counterfactual_peak"] == 900_000
    assert lane["headroom_pct"] == 0.0


# ─── regressions found live on 2026-11-30 ────────────────────


def test_lane_counts_replays_separately_from_sent(tmp_path, monkeypatch):
    """A cache HIT never reaches Anthropic — its tokens must not inflate ``sent``."""
    now = time.time()
    _point_at(
        tmp_path,
        monkeypatch,
        [
            _row(now - 90, pt=1000),
            _row(now - 60, pt=5000, status="HIT", crt=0, cwt=0),
        ],
    )
    lane = usage.anthropic_lane(1.0)
    assert lane["requests"] == 2
    assert lane["sent"] == 1000  # only the live request
    assert lane["replays"] == 1 and lane["replay_tokens"] == 5000


def test_headroom_counts_prior_waves_of_the_same_session(tmp_path, monkeypatch):
    """A wave keeps later prompts small even after it ages out of the 24h window."""
    now = time.time()
    p = _point_at(tmp_path, monkeypatch, [_row(now - 60, pt=900_000, session="s-1")])
    dec = str(tmp_path / "working_set_decisions.jsonl")
    with open(dec, "w") as f:
        f.write(
            '{"ts": %f, "allowed": true, "provider": "anthropic", "saved_tokens": 100000,'
            ' "session": "s-1"}\n' % (now - 3 * 86400)
        )
    monkeypatch.setattr(usage, "_USAGE_LOG_PATH", p)
    monkeypatch.setattr("toolrecall.proxy.working_set_policy._resolve_decisions_path", lambda: dec)
    lane = usage.anthropic_lane(1.0)
    assert lane["waves"] == 0 and lane["evicted"] == 0  # outside the money window
    assert lane["headroom_tokens"] == 100_000  # but it shaped this session
    assert lane["peak_prompt"] == 900_000
    assert lane["headroom_pct"] == 10.0


def test_tail_reader_works_when_header_is_outside_the_chunk(tmp_path, monkeypatch):
    """A tail read has no header line: DictReader must not eat a data row as one.

    Live symptom: a 7.4 MB log returned 0 rows in the 24h window because the
    first chunked line was adopted as the field names.
    """
    now = time.time()
    rows = [_row(now - 5 * 86400 - i * 30) for i in range(1, 400)]  # old filler
    rows += [_row(now - 60), _row(now - 30, pt=7)]
    p = _point_at(tmp_path, monkeypatch, rows)
    assert os.path.getsize(p) > 4096
    tail = usage._iter_usage_rows_tail(1.0, chunk=4096)
    recent = [r for r in tail if float(r["timestamp"]) >= now - 86400]
    assert len(recent) == 2
    assert {r["prompt_tokens"] for r in recent} == {"1000", "7"}


def test_anthropic_prompt_tokens_include_cache_read_and_write(tmp_path, monkeypatch):
    """Anthropic input_tokens EXCLUDES the cached prefix; the row must add it back.

    Live symptom: a Claude Code turn logged prompt_tokens=2 while cache_write was
    19,275 — understating the billed prompt (and every share computed from it).
    """
    p = str(tmp_path / "proxy_usage.csv")
    _write(p, [])
    monkeypatch.setattr(usage, "_USAGE_LOG_PATH", p)
    usage._log_proxy_usage(
        "STREAM",
        "api.anthropic.com",
        "/v1/messages",
        "h",
        usage={
            "input_tokens": 2,
            "output_tokens": 4,
            "cache_read_input_tokens": 100,
            "cache_creation_input_tokens": 19_275,
        },
        agent_id="claude-code",
        model="claude-sonnet-5-5",
        session="cc-1",
    )
    row = list(csv.DictReader(open(p)))[-1]
    assert row["prompt_tokens"] == "19377"  # 2 + 100 + 19,275
    assert row["cache_write_tokens"] == "19275"
    assert row["completion_tokens"] == "4"


def test_openai_prompt_tokens_are_not_double_counted(tmp_path, monkeypatch):
    """OpenAI prompt_tokens already includes cached tokens — never add them again."""
    p = str(tmp_path / "proxy_usage.csv")
    _write(p, [])
    monkeypatch.setattr(usage, "_USAGE_LOG_PATH", p)
    usage._log_proxy_usage(
        "STREAM",
        "openrouter.ai",
        "/api/v1/chat/completions",
        "h",
        usage={
            "prompt_tokens": 1000,
            "completion_tokens": 5,
            "prompt_tokens_details": {"cached_tokens": 400},
        },
    )
    row = list(csv.DictReader(open(p)))[-1]
    assert row["prompt_tokens"] == "1000"
    assert row["cache_read_tokens"] == "400"


def test_measured_only_drops_the_chars4_fallback(tmp_path, monkeypatch):
    """A wave with no measured prompt drop counts 0 under measured_only.

    The prompt grows across the wave (new turns outweigh the eviction), so the
    provider never shows a drop: the default path fills in the scaled chars/4
    estimate, the measured_only path (used by `status`/`top`) reports nothing.
    """
    now = time.time()
    _point_at(tmp_path, monkeypatch, [_row(now - 180, pt=100_000), _row(now - 60, pt=150_000)])
    dec = str(tmp_path / "working_set_decisions.jsonl")
    with open(dec, "w") as f:
        f.write(
            '{"ts": %f, "allowed": true, "provider": "anthropic", "saved_tokens": 40000}\n'
            % (now - 120)
        )
    monkeypatch.setattr(usage, "_USAGE_LOG_PATH", str(tmp_path / "proxy_usage.csv"))
    monkeypatch.setattr("toolrecall.proxy.working_set_policy._resolve_decisions_path", lambda: dec)
    estimated = usage.anthropic_lane(1.0)
    measured = usage.anthropic_lane(1.0, measured_only=True)
    assert estimated["evicted"] > 0
    assert measured["evicted"] == 0
    assert measured["waves_measured"] == 0
    assert measured["counterfactual_peak"] == measured["peak_prompt"] == 150_000
    assert measured["headroom_pct"] == 0.0
    assert measured["evicted_estimated"] == 40_000  # still reported for diagnostics


def test_list_price_credits_a_wave_only_to_its_own_session(tmp_path, monkeypatch):
    """Over a week the window holds many sessions. A wave in session A must not
    be priced against session B's later turns (it only shrank A's prompts)."""
    OPUS = "claude-opus-5-5"
    now = time.time()
    rows = [
        _row(now - 400, pt=200_000, session="A", crt=0, cwt=0, model=OPUS),
        _row(now - 300, pt=150_000, session="A", crt=140_000, cwt=0, model=OPUS),
        # many later turns of a DIFFERENT session
        *[
            _row(now - 200 + i, pt=150_000, session="B", crt=140_000, cwt=0, model=OPUS)
            for i in range(20)
        ],
    ]
    p = _point_at(tmp_path, monkeypatch, rows)
    dec = str(tmp_path / "working_set_decisions.jsonl")
    with open(dec, "w") as f:
        f.write(
            '{"ts": %f, "allowed": true, "provider": "anthropic", "session": "A",'
            ' "saved_tokens": 50000}\n' % (now - 350)
        )
    monkeypatch.setattr(usage, "_USAGE_LOG_PATH", p)
    monkeypatch.setattr("toolrecall.proxy.working_set_policy._resolve_decisions_path", lambda: dec)
    lane = usage.anthropic_lane(1.0)
    assert lane["priced_turns"] == 1  # only A's one later turn, not B's 20


# ── Pay-per-token lanes: waves carry the request's session, priced at billed rates ──

from toolrecall.telemetry import usage_lane  # noqa: E402

DEEPSEEK = "deepseek/deepseek-v4.1-flash-1017"
# Billed rates (USD/token) the fit must recover: fresh input, cached input, output.
_FRESH, _CACHED, _OUT = 0.020e-6, 0.001e-6, 0.20e-6


def _billed(pt, crt, ct):
    return _FRESH * (pt - crt) + _CACHED * crt + _OUT * ct


def _or_row(ts, pt, crt, ct=300, session="hermes-A"):
    return _row(ts, host="openrouter.ai", pt=pt, ct=ct, crt=crt, cwt=0, agent="hermes",
                model=DEEPSEEK, session=session, cost=_billed(pt, crt, ct))  # fmt: skip


def test_openai_wave_takes_the_session_from_run_id_or_body(tmp_path, monkeypatch):
    """Usage rows key a request by ``run_id or body session``; the wave must use the
    same key, or the proxy's follow-up measurement can never close it."""
    import json

    from toolrecall.proxy import working_set_policy as wsp

    dec = tmp_path / "decisions.jsonl"
    monkeypatch.setenv("TOOLRECALL_FORWARD_WORKING_SET", "true")
    monkeypatch.setenv("TOOLRECALL_WORKING_SET_DECISIONS", str(dec))
    monkeypatch.setenv("TOOLRECALL_WORKING_SET_STATE", str(tmp_path / "state.json"))
    monkeypatch.setenv("TOOLRECALL_WORKING_SET_CONFIG", str(tmp_path / "cfg.json"))
    (tmp_path / "cfg.json").write_text(
        json.dumps({"trigger_tokens": 2000, "target_tokens": 500, "min_batch_tokens": 500})
    )
    body_text = "def f():\n    return 1\n" * 400

    def body(tag, **extra):
        msgs = [{"role": "user", "content": "review"}]
        for i in range(14):  # enough history that the cut pays for its cache rebuild
            msgs.append(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": f"c{i}",
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": json.dumps({"path": f"m{i}.py"}),
                            },
                        }
                    ],
                }
            )
            msgs.append(
                {
                    "role": "tool",
                    "tool_call_id": f"c{i}",
                    "content": json.dumps({"content": body_text + tag + str(i)}),
                }
            )
        msgs.append({"role": "user", "content": "go on"})
        return json.dumps({"model": DEEPSEEK, "messages": msgs, **extra}).encode()  # fmt: skip

    def last_wave():
        recs = [json.loads(x) for x in dec.read_text().splitlines() if x.strip()]
        return [r for r in recs if r.get("allowed")][-1]

    wsp._maybe_working_set_body(body("a", session_id="body-sess"), "/v1/chat/completions")
    assert last_wave().get("session") == "body-sess"
    # a different conversation: the same one would only replay the earlier cut
    wsp._maybe_working_set_body(body("b"), "/v1/chat/completions", run_id="run-7")
    assert last_wave().get("session") == "run-7"


def test_paid_lane_prices_waves_at_its_own_billed_rates(tmp_path, monkeypatch):
    """OpenRouter models are not in the list-price table: the lane is priced from
    the rates the provider billed, and labelled as such."""
    now = time.time()
    rows = []
    for i in range(20):  # varied sizes so the 3-column fit is well conditioned
        pt = 60_000 + 7_000 * i
        rows.append(
            _or_row(now - 600 + 20 * i, pt, crt=pt - 3_000 - 500 * (i % 5), ct=200 + 37 * i)
        )
    p = _point_at(tmp_path, monkeypatch, rows)
    dec = str(tmp_path / "working_set_decisions.jsonl")
    with open(dec, "w") as f:
        f.write(
            '{"ts": %f, "allowed": true, "provider": "openai", "session": "hermes-A", "saved_tokens": 30000}\n'
            % (now - 450)
        )
        f.write(
            '{"type": "wave_measured", "ts": %f, "session": "hermes-A", "measured_drop": 30000, "measured_tail": 20000}\n'
            % (now - 449)
        )
    lane = usage_lane.anthropic_lane(
        1.0,
        usage_csv=p,
        decisions_path=dec,
        hosts=("openrouter.ai",),
        provider="openai",
        measured_only=True,
    )
    assert lane["price_basis"] == "billed"
    later = sum(1 for r in rows if r[0] > now - 450)
    expected = 30_000 * _CACHED * later - 20_000 * (_FRESH - _CACHED)
    assert lane["priced_turns"] == later
    assert abs(lane["list_price_saved_usd"] - round(expected, 2)) <= 0.01


def test_anthropic_lane_keeps_list_prices(tmp_path, monkeypatch):
    now = time.time()
    rows = [
        _row(now - 100 + i, pt=150_000, crt=140_000, cwt=0, model="claude-opus-5-5", session="A")
        for i in range(5)
    ]
    p = _point_at(tmp_path, monkeypatch, rows)
    dec = str(tmp_path / "d.jsonl")
    with open(dec, "w") as f:
        f.write(
            '{"ts": %f, "allowed": true, "provider": "anthropic", "session": "A", "saved_tokens": 40000}\n'
            % (now - 200)
        )
    lane = usage_lane.anthropic_lane(1.0, usage_csv=p, decisions_path=dec)
    assert lane["price_basis"] == "list"


def test_paid_lane_fits_each_model_separately(tmp_path):
    """One lane can mix models with different cache discounts (live: 0.023/0.0012
    vs 0.05/0.05 $/M). A single fit across both is refused; per-model fits price
    each turn at its own model's billed rates."""
    now = time.time()
    other = "deepseek/deepseek-v4-flash"
    o_fresh, o_cached, o_out = 0.05e-6, 0.049e-6, 0.30e-6
    rows = []
    for i in range(20):
        pt = 60_000 + 7_000 * i
        rows.append(
            _or_row(now - 600 + 20 * i, pt, crt=pt - 3_000 - 500 * (i % 5), ct=200 + 37 * i)
        )
        ot, oc, oo = 40_000 + 5_000 * i, 35_000 + 4_000 * i - 300 * (i % 4), 150 + 29 * i
        rows.append(_row(now - 590 + 20 * i, host="openrouter.ai", pt=ot, ct=oo, crt=oc, cwt=0, agent="hermes",
                         model=other, session="hermes-B", cost=o_fresh * (ot - oc) + o_cached * oc + o_out * oo))  # fmt: skip
    p = str(tmp_path / "u.csv")
    _write(p, rows)
    dec = str(tmp_path / "d.jsonl")
    with open(dec, "w") as f:
        f.write(
            '{"ts": %f, "allowed": true, "provider": "openai", "session": "hermes-A", "saved_tokens": 30000}\n'
            % (now - 450)
        )
        f.write(
            '{"type": "wave_measured", "ts": %f, "session": "hermes-A", "measured_drop": 30000, "measured_tail": 20000}\n'
            % (now - 449)
        )
    lane = usage_lane.anthropic_lane(
        1.0,
        usage_csv=p,
        decisions_path=dec,
        hosts=("openrouter.ai",),
        provider="openai",
        measured_only=True,
    )
    assert lane["price_basis"] == "billed"
    later_a = sum(1 for r in rows if r[0] > now - 450 and r[16] == "hermes-A")
    expected = 30_000 * _CACHED * later_a - 20_000 * (_FRESH - _CACHED)
    assert lane["priced_turns"] == later_a  # only session A's turns
    assert abs(lane["list_price_saved_usd"] - round(expected, 2)) <= 0.01


def test_wave_without_session_is_not_priced(tmp_path):
    """Live: unattributed OpenRouter waves across interleaved sessions were credited
    1,157 times for 267 requests. Unattributable money is not reported; the evicted
    tokens still are."""
    now = time.time()
    rows = []
    for i in range(20):
        pt = 60_000 + 7_000 * i
        rows.append(
            _or_row(
                now - 600 + 20 * i,
                pt,
                crt=pt - 3_000 - 500 * (i % 5),
                ct=200 + 37 * i,
                session=f"s{i % 4}",
            )
        )
    p = str(tmp_path / "u.csv")
    _write(p, rows)
    dec = str(tmp_path / "d.jsonl")
    with open(dec, "w") as f:
        f.write(
            '{"ts": %f, "allowed": true, "provider": "openai", "saved_tokens": 30000}\n'
            % (now - 450)
        )
    lane = usage_lane.anthropic_lane(
        1.0,
        usage_csv=p,
        decisions_path=dec,
        hosts=("openrouter.ai",),
        provider="openai",
        measured_only=False,
    )
    assert lane["priced_turns"] == 0
    assert lane["list_price_saved_usd"] is None
    assert lane["evicted"] > 0
