"""Fetch new frames from SatNOGS for every tracked satellite, decode them and store them.

Run by a systemd timer (every `poll_minutes`). Safe to run by hand:
    python -m downlink_desk.fetch                 # respects the polling interval
    python -m downlink_desk.fetch --force         # fetch now (still rate-limited)
    python -m downlink_desk.fetch --sat 62394     # just one satellite
    python -m downlink_desk.fetch --rebuild       # recompute values after editing a channels file
    python -m downlink_desk.fetch --summary       # print the morning summary (and send it, with --send)
    python -m downlink_desk.fetch --spaceweather  # refresh NOAA space weather now
    python -m downlink_desk.fetch --history 21    # fill in three weeks of older frames now
"""
import argparse
import fcntl
import json
import sqlite3
import sys
import time
from collections.abc import Sequence

from sgp4.api import Satrec

from . import baseline, catalog, decode, notify, satnogs, spacewx, summary
from . import db as dbm
from ._types import JSON, Log
from .config import Config, find_config
from .orbit import tle_epoch_ms, valid_tle

DAY_MS = 86_400_000
AUTO_SPEC: JSON = {"channels": [], "frame_types": []}


def spec_for(cfg: Config, sat: JSON) -> JSON:
    """The channels file for a satellite, or automatic channels when it has none."""
    if sat.get("channels"):
        try:
            with open(cfg.resolve(sat["channels"]), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            pass
    return AUTO_SPEC


def refresh_meta(conn: sqlite3.Connection, client: satnogs.Client, norad: int, log: Log) -> None:
    """Once every 12 h: latest TLE and the satellite's SatNOGS record."""
    if dbm.now_ms() - (dbm.smeta_get(conn, norad, "meta_refreshed_ms", 0) or 0) < 12 * 3600_000:
        return
    try:
        sat = client.satellite(norad)
        if sat and sat.get("name"):   # not an error object
            dbm.smeta_set(conn, norad, "satellite", {k: sat.get(k) for k in
                          ("sat_id", "name", "status", "is_frequency_violator", "website", "reception_status")})
        t = client.tle(norad)
        if t and valid_tle(t.get("tle1"), t.get("tle2")):
            dbm.smeta_set(conn, norad, "tle", {"tle1": t["tle1"], "tle2": t["tle2"], "source": t.get("tle_source"),
                                              "updated": t.get("updated"), "epoch_ms": tle_epoch_ms(t["tle1"])})
        dbm.smeta_set(conn, norad, "meta_refreshed_ms", dbm.now_ms())
        log(f"[{norad}] Refreshed satellite record and TLE.")
    except satnogs.Refused as e:
        log(f"[{norad}] Could not refresh TLE/satellite record: {e}")


def refresh_observations(conn: sqlite3.Connection, cfg: Config, norad: int, log: Log) -> None:
    """Every 3 h: which SatNOGS stations are scheduled to listen, and when. Public, one request."""
    if dbm.now_ms() - (dbm.smeta_get(conn, norad, "obs_refreshed_ms", 0) or 0) < 3 * 3600_000:
        return
    dbm.smeta_set(conn, norad, "obs_refreshed_ms", dbm.now_ms())
    try:
        obs, complete = satnogs.scheduled_observations(cfg["satnogs"]["network_api"], norad)
    except Exception as e:   # the schedule is useful but optional; never let it stop a fetch
        log(f"[{norad}] Could not load scheduled observations: {type(e).__name__}: {e}")
        return
    now = dbm.now_ms()
    conn.executemany(
        "INSERT INTO observations(id,start_ms,end_ms,station_id,station_name,lat,lng,max_alt,mode,fetched_ms,norad)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET start_ms=excluded.start_ms, end_ms=excluded.end_ms,"
        " max_alt=excluded.max_alt, fetched_ms=excluded.fetched_ms, norad=excluded.norad",
        [(o["id"], o["start_ms"], o["end_ms"], o["station_id"], o["station_name"], o["lat"], o["lng"],
          o["max_alt"], o["mode"], now, norad) for o in obs])
    # A scheduled observation that vanished before it started was cancelled; forget it
    # (only when we saw the whole list, so a missing one really is gone).
    if complete:
        conn.execute("DELETE FROM observations WHERE norad=? AND start_ms>? AND fetched_ms<?", (norad, now, now))
    conn.execute("DELETE FROM observations WHERE end_ms<?", (now - 30 * DAY_MS,))
    conn.commit()
    log(f"[{norad}] Loaded {len(obs)} scheduled observations.")


def _satrec(conn: sqlite3.Connection, norad: int) -> Satrec | None:
    tle = dbm.smeta_get(conn, norad, "tle")
    if not tle:
        return None
    from sgp4.api import Satrec
    return Satrec.twoline2rv(tle["tle1"], tle["tle2"])


def _context(sat: Satrec | None, ts: int) -> tuple[int | None, float | None, float | None]:
    if sat is None:
        return (None, None, None)
    from .orbit import state
    st = state(sat, ts)
    return (1 if st["sunlit"] else 0, st["lat"], st["lon"]) if st else (None, None, None)


def store(conn: sqlite3.Connection, sat_row: JSON, spec: JSON, frames: list[JSON]) -> tuple[int, list[int | None]]:
    norad, decoder = sat_row["norad"], sat_row["decoder"]
    horizon = dbm.now_ms() + 3600_000
    orbit = _satrec(conn, norad)
    new, new_ids = 0, []
    for f in frames:
        ts = satnogs.parse_ts(f.get("timestamp"))
        hexf = f.get("frame")
        hexf = hexf.strip() if isinstance(hexf, str) else ""   # anyone can upload; expect anything
        if ts is None or not hexf or ts > horizon:   # volunteers occasionally upload future-dated frames
            continue
        if len(hexf) > 4096:   # anyone can upload frames; a CubeSat frame is a few hundred bytes at most
            continue
        try:
            bytes.fromhex(hexf)
        except ValueError:
            continue
        hexf = hexf.upper()   # some stations upload lowercase; the same bytes must look the same
        if dbm.same_packet(conn, norad, hexf, ts):   # another station already gave us this packet
            continue
        fields = decode.clean(decode.decode(decoder, hexf))
        ftype = decode.frame_type(spec, fields)   # None: the decoder didn't recognise it
        cur = conn.execute(
            "INSERT OR IGNORE INTO frames(ts_ms,observer,station_id,app_source,frame_hex,frame_type,decoded_ok,fields_json,"
            "fetched_ms,sunlit,sub_lat,sub_lon,norad) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ts, str(f.get("observer") or "")[:80], str(f.get("station_id") or "")[:40] or None,
             str(f.get("app_source") or "")[:40], hexf, ftype or "Unrecognised",
             1 if ftype else 0, json.dumps(fields if ftype else {}, separators=(",", ":")), dbm.now_ms(), *_context(orbit, ts), norad))
        if cur.rowcount:
            new += 1
            fid = cur.lastrowid
            new_ids.append(fid)
            conn.executemany("INSERT OR IGNORE INTO points(ts_ms,channel,value,frame_id,norad) VALUES(?,?,?,?,?)",
                             [(ts, ch, v, fid, norad) for ch, v in (decode.channel_points(spec, fields) if ftype else [])])
    conn.commit()
    return new, new_ids


HISTORY_WINDOW_MS = 6 * 3600_000
HISTORY_MIN_WINDOW_MS = 3600_000


def fill_history(conn: sqlite3.Connection, cfg: Config, client: satnogs.Client, sat_row: JSON, spec: JSON, log: Log, pages: int | None=None, days: int | None=None) -> bool:
    """Walk back through older frames on SatNOGS, a few pages at a time, until `history_days`
    are stored (or SatNOGS has nothing older). Old frames feed the health model and the
    battery check; they never trigger phone alerts. Returns True when history is complete.

    It works back in time windows that adapt: a quiet stretch takes one request and the window
    grows (up to 4 days); a busy one shrinks the window and carries on from the oldest frame it
    got. Only a flood packed into less than an hour is sampled (its newest pages) and skipped:
    the model needs frames spread across the weeks, not every copy of one busy hour, and a page
    budget per fetch keeps the load on SatNOGS fixed."""
    sc = cfg["satnogs"]
    norad = sat_row["norad"]
    days = sc["history_days"] if days is None else days
    budget = int(sc["history_pages_per_fetch"] if pages is None else pages)
    target = dbm.now_ms() - int(days * DAY_MS)
    done = dbm.smeta_get(conn, norad, "history_done_ms")
    if budget <= 0 or (done is not None and done <= target):
        return True
    cursor = dbm.smeta_get(conn, norad, "history_cursor_ms")
    if cursor is None:   # start just below the oldest frame we have (ignoring any absurdly old one)
        cursor = conn.execute("SELECT MIN(ts_ms) FROM frames WHERE norad=? AND ts_ms>?", (norad, target)).fetchone()[0]
        if cursor is None:
            return False   # nothing stored yet: the regular fetch goes first
    added, sampled = 0, 0
    win = dbm.smeta_get(conn, norad, "history_window_ms") or HISTORY_WINDOW_MS
    while budget > 0 and cursor > target:
        lo = max(target, cursor - win)
        frames = client.telemetry(norad, max_pages=min(budget, 3), start_ms=lo, end_ms=cursor - 1)
        budget -= max(1, getattr(client, "pages_used", 1))
        new, _ = store(conn, sat_row, spec, frames)
        added += new
        got = [t for t in (satnogs.parse_ts(f.get("timestamp")) for f in frames) if t]
        if getattr(client, "exhausted", True):
            if getattr(client, "pages_used", 1) <= 1:
                win = min(4 * DAY_MS, win * 2)       # quiet: take bigger steps
            cursor = lo
        elif win > HISTORY_MIN_WINDOW_MS and got and lo < min(got) < cursor:
            # busier than one look can cover: keep what came back and look at shorter stretches
            cursor = min(got)
            win = max(HISTORY_MIN_WINDOW_MS, win // 2)
        else:
            # a flood packed into under an hour: what came back is a fair sample; skip the rest
            sampled += 1
            cursor = lo
        dbm.smeta_set(conn, norad, "history_cursor_ms", cursor)
        dbm.smeta_set(conn, norad, "history_window_ms", win)
    baseline.fill_phases(conn, norad)
    when = time.strftime("%Y-%m-%d %H:%M", time.gmtime(cursor / 1000))
    if cursor <= target:
        dbm.smeta_set(conn, norad, "history_done_ms", target)
        log(f"[{norad}] History complete back to {when[:10]} ({added} older frames in this step).")
        return True
    log(f"[{norad}] History: {added} older frames added, now back to {when} UTC"
        + (" (a busy period was sampled rather than read in full)." if sampled else "."))
    return False


def fetch_one(conn: sqlite3.Connection, cfg: Config, client: satnogs.Client, sat_row: JSON, force: bool, log: Log) -> int:
    sc = cfg["satnogs"]
    norad = sat_row["norad"]
    now = dbm.now_ms()
    last = dbm.smeta_get(conn, norad, "last_attempt_ms", 0) or 0
    min_gap = (2 * 60_000) if force else int(max(20, sc["poll_minutes"]) * 60_000 * 0.8)   # never under 20 min
    never_ok = dbm.smeta_get(conn, norad, "last_ok_ms") is None
    if now - last < min_gap and not (force and never_ok):   # a newly tracked satellite may retry straight away
        log(f"[{norad}] Fetched recently; skipping to stay polite to SatNOGS.")
        return 0
    refresh_meta(conn, client, norad, log)
    refresh_observations(conn, cfg, norad, log)
    meta = dbm.smeta_get(conn, norad, "satellite", {}) or {}
    if meta.get("is_frequency_violator") and now - last < DAY_MS:
        dbm.record_fetch(conn, True, None, 0, 0, "Satellite is flagged by SatNOGS; telemetry limited to once a day.", norad)
        log(f"[{norad}] Flagged as a frequency violator; holding to one request a day.")
        return 0
    if not client.token:
        dbm.record_fetch(conn, False, None, 0, 0, "No SatNOGS API key. Add it to secrets/satnogs_token.", norad)
        log("No SatNOGS API key configured.")
        return 2
    dbm.smeta_set(conn, norad, "last_attempt_ms", now)
    newest = conn.execute("SELECT MAX(ts_ms) m FROM frames WHERE norad=?", (norad,)).fetchone()["m"]
    pages = int(sc["max_pages"] if newest else sc["backfill_pages"])
    # SatNOGS lists frames by when the satellite sent them, not when a station uploaded them, and
    # stations often upload a pass hours later. So look back a few hours past the newest frame we
    # have; anything already stored is ignored on insert.
    look_from = newest - int(sc.get("upload_lookback_hours", 6) * 3600_000) if newest else None
    spec = spec_for(cfg, sat_row)
    try:
        frames = client.telemetry(norad, newer_than_ms=look_from, max_pages=pages)
    except satnogs.AuthError as e:
        dbm.record_fetch(conn, False, client.last_status, 0, 0, str(e), norad)
        dbm.meta_set(conn, "auth_error", True)
        notify.fetch_failed(conn, cfg)
        log(str(e))
        return 3
    except satnogs.Refused as e:
        dbm.record_fetch(conn, False, e.status, 0, 0, str(e), norad)
        notify.fetch_failed(conn, cfg)
        log(f"[{norad}] {e}")
        return 4
    dbm.meta_set(conn, "auth_error", False)
    new, new_ids = store(conn, sat_row, spec, frames)
    dbm.smeta_set(conn, norad, "last_ok_ms", dbm.now_ms())
    dbm.meta_set(conn, "last_ok_ms", dbm.now_ms())
    dbm.record_fetch(conn, True, client.last_status, len(frames), new,
                     f"{sat_row['name']}: {new} new of {len(frames)} frames", norad)
    log(f"[{norad}] {sat_row['name']}: {new} new frames stored ({len(frames)} returned).")
    notify.fetch_ok(conn)
    baseline.fill_phases(conn, norad)   # orbit phase for the new frames, before the model looks at them
    notify.after_fetch(conn, cfg, spec, new_ids, log, sat_row)
    try:
        fill_history(conn, cfg, client, sat_row, spec, log)
    except satnogs.Refused as e:
        log(f"[{norad}] History paused: {e}")
    try:
        if new:   # the model only changes when data does; it's the heaviest step on a Pi Zero
            notify.model_changes(conn, cfg, sat_row, baseline.compute(conn, spec, norad), log)
    except Exception as e:   # the model is an extra; a bad channel must never stop fetching
        log(f"[{norad}] Health model skipped: {e}")
    return 0


def optimize(conn: sqlite3.Connection) -> None:
    """Keep query plans good as the tables grow; near-free. It reads statistics and then may write
    them, and in WAL mode a reader can't wait its way into being a writer if the web server wrote in
    between, so take the write lock first. Skipped if the database is busy; it's only housekeeping."""
    try:
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("PRAGMA optimize")
        conn.commit()
    except sqlite3.OperationalError:
        conn.rollback()


def run(cfg: Config, force: bool=False, log: Log=print, only: int | None=None) -> int:
    conn = dbm.open_db(cfg)
    lock = open(cfg.db_path.parent / "fetch.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("Another fetch is running; skipping.")
        return 0
    try:
        # A Pi has no clock battery: just after boot, before it syncs over the network, it can
        # think it's hours or days in the past. Frames would look future-dated and the morning
        # summary would go out on the wrong day, so wait for the clock instead.
        last_seen = conn.execute("SELECT MAX(fetched_ms) FROM frames").fetchone()[0] or 0
        if last_seen > dbm.now_ms() + 10 * 60_000:
            log("The system clock is behind the newest stored data (not synced yet?); skipping this fetch.")
            return 0
        client = satnogs.Client(cfg["satnogs"]["api"], cfg.token)   # one client: pacing is shared
        dbm.meta_set(conn, "last_attempt_ms", dbm.now_ms())
        worst = 0
        for sat_row in dbm.satellites(conn):
            if only and sat_row["norad"] != only:
                continue
            try:
                rc = fetch_one(conn, cfg, client, sat_row, force, log)
            except satnogs.Refused as e:   # a broken connection in a step that doesn't expect one
                conn.rollback()
                dbm.record_fetch(conn, False, e.status, 0, 0, str(e), sat_row["norad"])
                notify.fetch_failed(conn, cfg)
                log(f"[{sat_row['norad']}] {e}")
                rc = 4
            except Exception as e:   # a bug for one satellite mustn't stop the others; it's logged
                conn.rollback()
                dbm.record_fetch(conn, False, None, 0, 0, f"Internal error: {type(e).__name__}: {e}"[:300], sat_row["norad"])
                log(f"[{sat_row['norad']}] Internal error: {type(e).__name__}: {e}")
                import traceback
                traceback.print_exc()
                rc = 5
            worst = max(worst, rc)
            if rc == 3:   # the key is bad for every satellite; stop
                break
        # Extras: each one is useful but optional, so a surprise in one never costs the fetch.
        for name, job in (("catalog", lambda: catalog.refresh(conn, cfg, log)),
                          ("space weather", lambda: spacewx.refresh(conn, cfg, log)),
                          ("orbit phases", lambda: [baseline.fill_phases(conn, s["norad"]) for s in dbm.satellites(conn)]),
                          ("storage check", lambda: notify.storage_check(conn, cfg, log))):
            try:
                job()
            except Exception as e:
                conn.rollback()
                log(f"{name.capitalize()} skipped: {type(e).__name__}: {e}")
        optimize(conn)
        try:
            summary.maybe_send(conn, cfg, log)
        except Exception as e:
            log(f"Morning summary skipped: {e}")
        return worst
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def history(cfg: Config, days: int, only: int | None=None, log: Log=print) -> int:
    """One-off: fill in history now instead of a few pages per fetch."""
    conn = dbm.open_db(cfg)
    lock = open(cfg.db_path.parent / "fetch.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("A fetch is running; try again in a minute.")
        return 1
    try:
        client = satnogs.Client(cfg["satnogs"]["api"], cfg.token)
        for sat_row in dbm.satellites(conn):
            if only and sat_row["norad"] != only:
                continue
            dbm.smeta_set(conn, sat_row["norad"], "history_done_ms", None)
            spec = spec_for(cfg, sat_row)
            log(f"[{sat_row['norad']}] Filling in {days:g} days of {sat_row['name']} history from SatNOGS "
                "(one request every 11 s; Ctrl+C is safe, it carries on at the next fetch)...")
            try:
                while not fill_history(conn, cfg, client, sat_row, spec, log, pages=10, days=days):
                    pass
            except satnogs.Refused as e:
                log(f"SatNOGS paused us: {e}. The rest will fill in with the regular fetches.")
        n = conn.execute("SELECT COUNT(*), MIN(ts_ms) FROM frames").fetchone()
        log(f"Done: {n[0]} frames stored, oldest {time.strftime('%Y-%m-%d', time.gmtime((n[1] or 0) / 1000))}.")
        return 0
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def rebuild(cfg: Config, log: Log=print) -> int:
    """Recompute every channel value and the orbit context from the stored frames,
    using the current channels files. Run after changing units or conversions."""
    conn = dbm.open_db(cfg)
    total = 0
    for sat_row in dbm.satellites(conn, enabled_only=False):
        norad = sat_row["norad"]
        spec = spec_for(cfg, sat_row)
        orbit = _satrec(conn, norad)
        if orbit is not None:
            for r in conn.execute("SELECT id, ts_ms FROM frames WHERE norad=?", (norad,)).fetchall():
                conn.execute("UPDATE frames SET sunlit=?, sub_lat=?, sub_lon=?, phase_min=NULL, shadow_min=NULL WHERE id=?",
                             (*_context(orbit, r["ts_ms"]), r["id"]))
            conn.commit()
            baseline.fill_phases(conn, norad, limit=10**9)
        rows = conn.execute("SELECT id, ts_ms, fields_json FROM frames WHERE decoded_ok=1 AND norad=?", (norad,)).fetchall()
        conn.execute("DELETE FROM points WHERE norad=?", (norad,))
        for r in rows:
            pts = decode.channel_points(spec, json.loads(r["fields_json"] or "{}"))
            conn.executemany("INSERT OR IGNORE INTO points(ts_ms,channel,value,frame_id,norad) VALUES(?,?,?,?,?)",
                             [(r["ts_ms"], ch, v, r["id"], norad) for ch, v in pts])
            total += len(pts)
        log(f"[{norad}] {sat_row['name']}: rebuilt from {len(rows)} decoded frames.")
    conn.commit()
    log(f"Rebuilt {total} channel values.")
    return 0


def main(argv: Sequence[str] | None=None) -> None:
    ap = argparse.ArgumentParser(description="Fetch telemetry from SatNOGS DB")
    ap.add_argument("--config")
    ap.add_argument("--force", action="store_true", help="fetch now instead of waiting for the interval")
    ap.add_argument("--sat", type=int, help="only this NORAD number")
    ap.add_argument("--rebuild", action="store_true", help="recompute channel values after editing a channels file")
    ap.add_argument("--catalog", action="store_true", help="refresh the satellite catalog now")
    ap.add_argument("--summary", action="store_true", help="print the morning summary")
    ap.add_argument("--send", action="store_true", help="with --summary: also push it to your phone now")
    ap.add_argument("--spaceweather", action="store_true", help="refresh NOAA space weather now")
    ap.add_argument("--history", type=float, metavar="DAYS",
                    help="fill in this many days of older frames now (polite: about 2 min per 1,000 frames)")
    a = ap.parse_args(argv)
    cfg = find_config(a.config)
    if a.history:
        sys.exit(history(cfg, a.history, only=a.sat))
    if a.spaceweather:
        spacewx.refresh(dbm.open_db(cfg), cfg, force=True)
        sys.exit(0)
    if a.summary:
        conn = dbm.open_db(cfg)
        s = summary.build(conn, cfg)
        print(s["title"])
        print(s["text"])
        if a.send:
            print("Sent." if summary.maybe_send(conn, cfg, force=True) else "Not sent: set ntfy_topic in config.toml.")
        sys.exit(0)
    if a.catalog:
        catalog.refresh(dbm.open_db(cfg), cfg, force=True)
        sys.exit(0)
    sys.exit(rebuild(cfg) if a.rebuild else run(cfg, force=a.force, only=a.sat))


if __name__ == "__main__":
    main()
