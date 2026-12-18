"""The archive analysis, on made-up observations (no network).

    python -m pytest tests/test_analysis.py
"""
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pd = pytest.importorskip("pandas")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from analysis.archive_vs_catalogue import (  # noqa: E402
    _next_link,
    compare_with_catalogue,
    observations_frame,
    report,
    satellite_summary,
    station_reliability,
    verdict,
    weekly_heard,
)

NOW = datetime(2026, 12, 18, tzinfo=UTC)


def obs(i, norad, days_ago, station="A", status="good", waterfall="with-signal", decoded=False):
    t = NOW - timedelta(days=days_ago)
    return {"id": i, "norad_cat_id": norad, "start": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "station_name": station,
            "status": status, "waterfall_status": waterfall, "demoddata": [{"payload_demod": "x"}] if decoded else []}


def sample():
    raw = []
    i = 0
    # 1: a lively satellite, heard by most stations most of the time, decoded
    for d in range(20):
        i += 1
        raw.append(obs(i, 1, d * 0.5, station="ABC"[d % 3], decoded=d % 2 == 0,
                       status="good" if d % 5 else "bad", waterfall="with-signal" if d % 5 else "without-signal"))
    # 2: a satellite heard once, long ago, then nothing for months
    i += 1
    raw.append(obs(i, 2, 120))
    for d in range(10):
        i += 1
        raw.append(obs(i, 2, d * 3, status="bad", waterfall="without-signal"))
    # 3: only failed and unvetted observations: no evidence either way
    for d in range(6):
        i += 1
        raw.append(obs(i, 3, d, status="failed" if d % 2 else "unknown", waterfall="unknown"))
    return raw


def test_observations_frame_drops_failed_and_flags_heard():
    df = observations_frame(sample())
    assert set(df.columns) >= {"norad", "start", "heard", "vetted", "decoded"}
    assert (df["status"] != "failed").all()
    assert df["start"].dt.tz is not None
    one = df[df["norad"] == 1]
    # 16 vetted good, plus 2 vetted bad whose frames were decoded anyway: decoded data means it was heard
    assert one["heard"].sum() == 18 and one["decoded"].sum() == 10
    # unvetted, undecoded observations count as neither heard nor vetted
    three = df[df["norad"] == 3]
    assert not three["vetted"].any() and not three["heard"].any()


def test_summary_and_verdicts():
    s = satellite_summary(observations_frame(sample()), NOW).set_index("norad")
    assert s.loc[1, "verdict"] == "heard regularly"
    assert s.loc[1, "stations_heard"] == 3
    assert s.loc[2, "verdict"] == "silent lately"
    assert 100 < s.loc[2, "days_since_heard"] < 140
    assert s.loc[3, "verdict"] == "not enough evidence"


def test_unobserved_satellites_still_listed():
    s = satellite_summary(observations_frame(sample()), NOW, norads=[1, 2, 3, 99]).set_index("norad")
    assert s.loc[99, "observations"] == 0 and s.loc[99, "verdict"] == "not enough evidence"


def test_verdict_edges():
    assert verdict(4, 1.0, 1.0, 3) == "not enough evidence"
    assert verdict(10, 0.0, float("nan"), 0) == "silent"
    assert verdict(10, 0.9, 2.0, 0) == "heard rarely"        # heard, but never decoded
    assert verdict(10, 0.6, 2.0, 5) == "heard regularly"


def test_catalogue_disagreement():
    s = satellite_summary(observations_frame(sample()), NOW)
    status = pd.DataFrame({"norad": [1, 2], "catalogue_status": ["Operational", "Operational"]})
    m = compare_with_catalogue(s, status).set_index("norad")
    assert not m.loc[1, "disagrees"]                 # operational and heard: agree
    assert m.loc[2, "disagrees"]                     # operational but silent: disagree
    assert m.loc[3, "catalogue_status"] == "Not looked up" and not m.loc[3, "disagrees"]


def test_weekly_heard_counts_every_heard_pass_once():
    df = observations_frame(sample())
    w = weekly_heard(df)
    assert list(w.columns) == [1, 2, 3]
    assert w.values.sum() == df["heard"].sum()
    assert (w[3] == 0).all()


def test_station_reliability_uses_only_reliable_satellites():
    df = observations_frame(sample())
    st = station_reliability(df, reliable=[1])
    assert set(st["station"]) == {"A", "B", "C"}
    assert st["observations"].sum() == 20
    assert ((st["rate_smoothed"] > 0) & (st["rate_smoothed"] < 1)).all()
    assert st["rate_smoothed"].is_monotonic_decreasing


def test_report_and_link_parsing():
    df = observations_frame(sample())
    s = satellite_summary(df, NOW)
    m = compare_with_catalogue(s, pd.DataFrame({"norad": [1, 2], "catalogue_status": ["Operational"] * 2}))
    text = report(m, {1: "Lively", 2: "Quiet"}, station_reliability(df, [1]), NOW - timedelta(days=180), NOW, "test")
    assert "**1 of 3**" in text and "Quiet" in text and "⚠" in text
    assert _next_link('<https://x/api/?cursor=abc>; rel="next"') == "https://x/api/?cursor=abc"
    assert _next_link(None) is None


def test_empty_input():
    df = observations_frame([])
    assert df.empty and satellite_summary(df, NOW).empty and weekly_heard(df).empty
