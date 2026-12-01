"""Per-lane savings model: the paid lane's dollars, the quota lane's tokens."""

import csv
import time

from toolrecall.telemetry import lane_savings as ls


def _csv(tmp_path, rows):
    path = tmp_path / "usage.csv"
    with open(path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(ls.usage_lane.USAGE_LOG_COLUMNS)
        writer.writerows(rows)
    return str(path)


def _row(ts, *, host="openrouter.ai", pt=100_000, ct=500, crt=90_000, dedup=0, cost=0.01):
    return [
        ts,
        "STREAM",
        host,
        "/v1/chat/completions",
        "h",
        pt,
        ct,
        crt,
        0,
        cost,
        dedup,
        0.0,
        "p",
        0,
        "hermes",
        "deepseek/deepseek-v4.1-flash-1017",
        "s1",
    ]


def test_fit_rates_recovers_known_rates():
    """Three-row least squares: fresh, cache-read and completion weights."""
    a, b, c = 3e-8, 1e-8, 2e-7
    # Independent variation in all three columns: a design where prompt, cache and
    # completion move together is rank-deficient and cannot be fitted at all.
    samples = [
        (120_000, 40_000, 300),
        (90_000, 80_000, 500),
        (200_000, 10_000, 900),
        (60_000, 55_000, 120),
        (300_000, 120_000, 700),
        (150_000, 140_000, 250),
        (80_000, 70_000, 640),
        (500_000, 480_000, 810),
        (45_000, 5_000, 90),
        (260_000, 240_000, 380),
        (33_000, 30_000, 55),
        (410_000, 90_000, 610),
    ]
    reqs = [(p, cr, cp, a * (p - cr) + b * cr + c * cp) for p, cr, cp in samples]
    fit = ls.fit_rates(reqs)
    assert fit is not None
    assert abs(fit[0] - a) / a < 0.02
    assert abs(fit[1] - b) / b < 0.05


def test_fit_rates_refuses_an_unstable_sample():
    assert ls.fit_rates([(1000, 400, 10, 0.001)] * 3) is None


def test_stub_provenance_markers_are_location_based_not_file_type():
    assert ls._provenance("/home/hermes/project/app.py") == "agent"
    assert ls._provenance("/home/hermes/.venv/lib/python3.11/site-packages/x.py") == "infra"
    assert ls._provenance("/home/hermes/toolrecall/plugin.yaml") == "infra"


def test_lane_savings_prices_only_the_paid_lane(tmp_path, monkeypatch):
    now = time.time()
    rows = [_row(now - i * 60) for i in range(20)]
    # one agent stub, one minute before the newest request: it rides along.
    monkeypatch.setattr(ls, "agent_stub_events", lambda *a, **k: [(now - 1_200, 50_000)])
    out = ls.lane_savings(1.0, usage_csv=_csv(tmp_path, rows), include_claude=False)
    assert set(out) == {"hermes"}
    lane = out["hermes"]
    assert lane["requests"] == 20
    assert lane["equal"] >= 50_000  # carried into at least one later request
    assert lane["avoided_usd"] is not None and lane["avoided_usd"] > 0
    assert 0 < lane["share_pct"] < 100
    assert lane["rate_source"] in {"fitted", "blended"}


def test_lane_savings_never_prices_a_quota_lane(tmp_path, monkeypatch):
    """Anthropic rows carry no provider cost: the lane must not invent dollars."""
    now = time.time()
    rows = [_row(now - i * 60, host="api.anthropic.com", cost=0.0) for i in range(12)]
    monkeypatch.setattr(ls, "agent_stub_events", lambda *a, **k: [])
    out = ls.lane_savings(1.0, usage_csv=_csv(tmp_path, rows), include_claude=True)
    assert out["claude"]["avoided_usd"] is None
    assert out["claude"]["share_pct"] is None
    assert out["claude"]["rate_source"] == "quota"
