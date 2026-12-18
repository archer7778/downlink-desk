"""Does the public radio record agree with the official catalogue?

For a group of satellites, pull their recent observations from the SatNOGS Network archive and
compare what volunteer stations actually heard with the status the catalogue gives them.

    pip install -e ".[analysis]"
    python -m analysis.archive_vs_catalogue --country AU
    python -m analysis.archive_vs_catalogue --norad 60527 60469 --days 90

Writes analysis/results/: a per-satellite summary (CSV), heard passes per week (CSV), a station
table (CSV) and a short report (Markdown). Raw SatNOGS answers are cached in analysis/cache/, so
re-running the numbers doesn't ask SatNOGS again.

Be polite: SatNOGS is run by volunteers. Requests are at least 1.5 s apart and capped per
satellite; ask the Libre Space Foundation before pulling the archive in bulk.

What "heard" means here: a station's observation that was vetted good, or whose waterfall was
marked as showing a signal. Silence on SatNOGS is not the same as a dead satellite: it may only
transmit to its own ground station, on a band SatNOGS doesn't cover, or only when commanded.
"""
from __future__ import annotations

import argparse
import json
import time
import urllib.parse
import urllib.request
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
NETWORK_API = "https://network.satnogs.org/api"
DB_API = "https://db.satnogs.org/api"
CELESTRAK = "https://celestrak.org/satcat/records.php"
USER_AGENT = "downlink-desk-analysis (+https://github.com/archer7778/downlink-desk)"

# CelesTrak SATCAT operational status codes.
CELESTRAK_STATUS = {
    "+": "Operational", "-": "Nonoperational", "P": "Partially operational", "B": "Backup/standby",
    "S": "Spare", "X": "Extended mission", "D": "Decayed", "?": "Unknown",
}
OPERATIONAL = {"Operational", "Partially operational", "Extended mission"}


# ---------- fetching (the only part that touches the network) ----------

@dataclass
class Polite:
    """Keeps requests at least `gap_s` apart."""
    gap_s: float = 1.5
    _last: float = 0.0

    def get_json(self, url: str, timeout: float = 30) -> tuple[Any, str | None]:
        wait = self._last + self.gap_s - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8")), _next_link(r.headers.get("Link"))
        finally:
            self._last = time.monotonic()


def _next_link(header: str | None) -> str | None:
    """The rel="next" URL from a Link header (SatNOGS Network pages with a cursor)."""
    for part in (header or "").split(","):
        if 'rel="next"' in part and "<" in part:
            return part[part.index("<") + 1:part.index(">")]
    return None


def fetch_observations(norad: int, since: datetime, until: datetime, max_obs: int,
                       http: Polite, cache_dir: Path | None = None) -> list[dict[str, Any]]:
    """Past observations of one satellite, newest first, at most max_obs of them."""
    cache = cache_dir / f"obs_{norad}_{since:%Y%m%d}_{until:%Y%m%d}_{max_obs}.json" if cache_dir else None
    if cache and cache.is_file():
        cached: list[dict[str, Any]] = json.loads(cache.read_text())
        return cached
    q = urllib.parse.urlencode({"norad_cat_id": norad, "start": f"{since:%Y-%m-%dT%H:%M:%SZ}",
                                "end": f"{until:%Y-%m-%dT%H:%M:%SZ}", "format": "json"})
    url: str | None = f"{NETWORK_API}/observations/?{q}"
    out: list[dict[str, Any]] = []
    while url and len(out) < max_obs:
        page, url = http.get_json(url)
        if not isinstance(page, list) or not page:
            break
        out.extend(o for o in page if isinstance(o, dict))
    out = out[:max_obs]
    if cache:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(out))
    return out


def fetch_satellites(http: Polite) -> list[dict[str, Any]]:
    """Every satellite in the SatNOGS DB (one request)."""
    data, _ = http.get_json(f"{DB_API}/satellites/?format=json", timeout=60)
    return [s for s in data if isinstance(s, dict)] if isinstance(data, list) else []


def fetch_celestrak_status(norads: Iterable[int], http: Polite) -> pd.DataFrame:
    """Operational status from CelesTrak's SATCAT. CelesTrak rate-limits, so go slowly."""
    slow = Polite(gap_s=max(http.gap_s, 6.0))
    rows = []
    for n in norads:
        try:
            data, _ = slow.get_json(f"{CELESTRAK}?CATNR={n}&FORMAT=json")
            rec = data[0] if isinstance(data, list) and data else {}
            code = rec.get("OPS_STATUS_CODE")
            rows.append({"norad": n, "catalogue_status": CELESTRAK_STATUS.get(code or "?", "Unknown"),
                         "catalogue_name": rec.get("OBJECT_NAME")})
        except (OSError, ValueError) as e:
            rows.append({"norad": n, "catalogue_status": "Lookup failed", "catalogue_name": None, "error": str(e)})
    return pd.DataFrame(rows)


# ---------- analysis (pure functions over DataFrames; tested without the network) ----------

def observations_frame(raw: Sequence[dict[str, Any]]) -> pd.DataFrame:
    """One row per observation, with the columns the analysis needs."""
    cols = ["obs_id", "norad", "start", "station", "status", "waterfall", "vetted", "heard", "decoded"]
    if not raw:
        return pd.DataFrame(columns=cols)
    df = pd.DataFrame.from_records(raw)
    for c in ("status", "waterfall_status", "station_name", "demoddata"):
        if c not in df:
            df[c] = None
    out = pd.DataFrame({
        "obs_id": df["id"],
        "norad": df["norad_cat_id"].astype(int),
        "start": pd.to_datetime(df["start"], utc=True),
        "station": df["station_name"].fillna("unknown"),
        "status": df["status"].fillna("unknown"),
        "waterfall": df["waterfall_status"].fillna("unknown"),
    })
    # failed and future observations say nothing about the satellite
    out = out[~out["status"].isin(["failed", "future"])].copy()
    decoded = df.loc[out.index, "demoddata"].map(lambda d: isinstance(d, list) and len(d) > 0)
    out["decoded"] = decoded.astype(bool)
    out["heard"] = (out["status"].eq("good") | out["waterfall"].eq("with-signal") | out["decoded"])
    out["vetted"] = (out["status"].isin(["good", "bad"]) | out["waterfall"].isin(["with-signal", "without-signal"])
                     | out["decoded"])
    return out[cols].sort_values(["norad", "start"]).reset_index(drop=True)


def satellite_summary(obs: pd.DataFrame, now: datetime, recent_days: int = 14,
                      norads: Iterable[int] = ()) -> pd.DataFrame:
    """Per satellite: how often stations hear it, when they last did, and a plain verdict.
    Satellites listed in norads but never observed still get a row (with no evidence)."""
    every = sorted(set(obs["norad"].astype(int)) | {int(n) for n in norads})
    if not every:
        return pd.DataFrame(columns=["norad", "observations", "vetted", "heard", "decoded", "heard_rate",
                                     "last_heard", "days_since_heard", "stations_heard", "verdict"])
    v = obs[obs["vetted"]]
    g = obs.groupby("norad")
    s = pd.DataFrame({
        "observations": g.size(),
        "vetted": v.groupby("norad").size(),
        "heard": obs[obs["heard"]].groupby("norad").size(),
        "decoded": obs[obs["decoded"]].groupby("norad").size(),
        "last_heard": obs[obs["heard"]].groupby("norad")["start"].max(),
        "stations_heard": obs[obs["heard"]].groupby("norad")["station"].nunique(),
    }).reindex(every)
    s["observations"] = s["observations"].fillna(0).astype(int)
    for c in ("vetted", "heard", "decoded", "stations_heard"):
        s[c] = s[c].fillna(0).astype(int)
    s["heard_rate"] = np.where(s["vetted"] > 0, s["heard"] / s["vetted"].where(s["vetted"] > 0, 1), np.nan)
    now_ts = pd.Timestamp(now)
    s["days_since_heard"] = (now_ts - s["last_heard"]).dt.total_seconds() / 86_400
    s["verdict"] = [verdict(int(n), float(rate), float(ago), int(dec), recent_days)
                    for n, rate, ago, dec in zip(s["vetted"].tolist(), s["heard_rate"].tolist(),
                                                 s["days_since_heard"].tolist(), s["decoded"].tolist())]
    s.index.name = "norad"
    return s.reset_index()


def verdict(vetted: int, heard_rate: float, days_since_heard: float, decoded: int, recent_days: int = 14) -> str:
    """Heard regularly / heard rarely / silent / not enough evidence."""
    if vetted < 5:
        return "not enough evidence"
    if np.isnan(days_since_heard):
        return "silent"
    if heard_rate >= 0.5 and days_since_heard <= recent_days and decoded > 0:
        return "heard regularly"
    if days_since_heard > recent_days and heard_rate < 0.2:
        return "silent lately"
    return "heard rarely"


def compare_with_catalogue(summary: pd.DataFrame, status: pd.DataFrame) -> pd.DataFrame:
    """Join the radio evidence to the catalogue status and flag where they disagree."""
    m = summary.merge(status[["norad", "catalogue_status"]], on="norad", how="left")
    m["catalogue_status"] = m["catalogue_status"].fillna("Not looked up")
    operational = m["catalogue_status"].isin(OPERATIONAL)
    quiet = m["verdict"].isin(["silent", "silent lately", "heard rarely"])
    m["disagrees"] = operational & quiet
    return m


def weekly_heard(obs: pd.DataFrame) -> pd.DataFrame:
    """Heard observations per satellite per week (rows: week starting Monday, columns: NORAD)."""
    if obs.empty:
        return pd.DataFrame()
    h = obs[obs["heard"]].assign(week=lambda d: d["start"].dt.tz_convert(None).dt.to_period("W-SUN").dt.start_time)
    t = h.pivot_table(index="week", columns="norad", values="obs_id", aggfunc="count", fill_value=0)
    return t.reindex(columns=sorted(obs["norad"].unique()), fill_value=0)


def station_reliability(obs: pd.DataFrame, reliable: Iterable[int], prior_strength: float = 4.0) -> pd.DataFrame:
    """How often each station hears satellites known to be transmitting.

    Uses only satellites that are heard regularly, so a miss by a station counts against the
    station, not the satellite. The rate is pulled toward the network average by prior_strength
    observations' worth (a Beta prior), so a station with two lucky passes doesn't top the table."""
    v = obs[obs["vetted"] & obs["norad"].isin(list(reliable))]
    if v.empty:
        return pd.DataFrame(columns=["station", "observations", "heard", "rate", "rate_smoothed"])
    base = float(v["heard"].mean())
    g = v.groupby("station")["heard"].agg(observations="size", heard="sum").reset_index()
    g["rate"] = g["heard"] / g["observations"]
    g["rate_smoothed"] = (g["heard"] + prior_strength * base) / (g["observations"] + prior_strength)
    return g.sort_values(["rate_smoothed", "observations"], ascending=False).reset_index(drop=True)


# ---------- report ----------

def report(compared: pd.DataFrame, names: dict[int, str], stations: pd.DataFrame, since: datetime,
           until: datetime, status_source: str, max_obs: int | None = None) -> str:
    def fmt_date(x: Any) -> str:
        return "never" if pd.isna(x) else pd.Timestamp(x).strftime("%Y-%m-%d")

    lines = [
        "# SatNOGS radio evidence against catalogue status",
        "",
        f"Window: {since:%Y-%m-%d} to {until:%Y-%m-%d}"
        + (f", or each satellite's latest {max_obs} observations if that's fewer" if max_obs else "")
        + f". Catalogue status: {status_source}. Heard means vetted good, a signal marked on the "
        "waterfall, or decoded data.",
        "",
        "| NORAD | Name | Catalogue | Heard / vetted | Decoded | Last heard | Stations | Radio verdict |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in compared.sort_values(["disagrees", "heard_rate"], ascending=[True, False]).to_dict("records"):
        flag = " ⚠" if r["disagrees"] else ""
        lines.append(f"| {r['norad']} | {names.get(int(r['norad']), '')} | {r['catalogue_status']} "
                     f"| {r['heard']} / {r['vetted']} | {r['decoded']} | {fmt_date(r['last_heard'])} "
                     f"| {r['stations_heard']} | {r['verdict']}{flag} |")
    n_dis = int(compared["disagrees"].sum())
    lines += [
        "",
        f"**{n_dis} of {len(compared)}** satellites are listed as operational but are rarely or never heard "
        "on SatNOGS in this window (marked ⚠).",
        "",
        "Silence on SatNOGS is not proof a satellite is dead: it may only transmit over its own ground "
        "station, on a band SatNOGS doesn't cover, or only when commanded. Treat each ⚠ as a question to "
        "check against the operator, not an answer.",
    ]
    if not stations.empty:
        lines += ["", "## Stations that most reliably hear transmitting satellites", "",
                  "| Station | Observations | Heard | Rate (smoothed) |", "|---|---|---|---|"]
        for st in stations.head(10).to_dict("records"):
            lines.append(f"| {st['station']} | {st['observations']} | {st['heard']} | {st['rate_smoothed']:.0%} |")
    return "\n".join(lines) + "\n"


# ---------- command line ----------

def main(argv: Sequence[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    who = ap.add_mutually_exclusive_group(required=True)
    who.add_argument("--country", help="two-letter country code from the SatNOGS DB, e.g. AU")
    who.add_argument("--norad", type=int, nargs="+", help="NORAD catalogue numbers")
    ap.add_argument("--days", type=int, default=180, help="how far back to look (default 180)")
    ap.add_argument("--max-obs", type=int, default=300, help="observations per satellite at most (default 300)")
    ap.add_argument("--status-csv", type=Path, help="catalogue status from a file (norad,catalogue_status) "
                                                     "instead of asking CelesTrak")
    ap.add_argument("--out", type=Path, default=HERE / "results")
    a = ap.parse_args(argv)

    http = Polite()
    until = datetime.now(UTC).replace(microsecond=0)
    since = until - timedelta(days=a.days)
    sats = fetch_satellites(http)
    names = {int(s["norad_cat_id"]): s["name"] for s in sats if s.get("norad_cat_id")}
    if a.country:
        cc = a.country.upper()
        # still in orbit, with the country among its owners (some satellites are joint missions)
        norads = sorted({int(s["norad_cat_id"]) for s in sats
                         if s.get("norad_cat_id") and s.get("status") != "re-entered" and not s.get("decayed")
                         and cc in str(s.get("countries") or "").split(",")})
    else:
        norads = list(a.norad)
    print(f"{len(norads)} satellites: {', '.join(names.get(n, str(n)) for n in norads)}")

    raw: list[dict[str, Any]] = []
    for n in norads:
        got = fetch_observations(n, since, until, a.max_obs, http, HERE / "cache")
        print(f"  {names.get(n, n)}: {len(got)} observations")
        raw.extend(got)
    obs = observations_frame(raw)
    summary = satellite_summary(obs, until, norads=norads)

    if a.status_csv:
        status = pd.read_csv(a.status_csv)
        source = f"{a.status_csv.name}"
    else:
        status = fetch_celestrak_status(norads, http)
        source = f"CelesTrak SATCAT, {until:%Y-%m-%d}"
    compared = compare_with_catalogue(summary, status)
    compared.insert(1, "name", compared["norad"].map(names))
    reliable = compared.loc[compared["verdict"].eq("heard regularly"), "norad"]
    stations = station_reliability(obs, reliable)

    a.out.mkdir(parents=True, exist_ok=True)
    compared.to_csv(a.out / "satellites.csv", index=False)
    weekly_heard(obs).to_csv(a.out / "heard_per_week.csv")
    stations.to_csv(a.out / "stations.csv", index=False)
    (a.out / "report.md").write_text(report(compared, names, stations, since, until, source, a.max_obs))
    print(f"Wrote {a.out}/report.md, satellites.csv, heard_per_week.csv and stations.csv")


if __name__ == "__main__":
    main()
