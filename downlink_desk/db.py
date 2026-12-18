"""SQLite storage. One small file; WAL mode keeps the SD card happier and lets
the web server read while the fetch job writes."""
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from ._types import JSON
from .config import Config

SCHEMA = """
CREATE TABLE IF NOT EXISTS frames (
  id INTEGER PRIMARY KEY,
  ts_ms INTEGER NOT NULL,
  observer TEXT,
  station_id TEXT,
  app_source TEXT,
  frame_hex TEXT NOT NULL,
  frame_type TEXT,
  decoded_ok INTEGER NOT NULL DEFAULT 0,
  fields_json TEXT,
  fetched_ms INTEGER NOT NULL,
  UNIQUE (ts_ms, frame_hex)
);
CREATE INDEX IF NOT EXISTS frames_ts ON frames (ts_ms);
CREATE TABLE IF NOT EXISTS points (
  ts_ms INTEGER NOT NULL,
  channel TEXT NOT NULL,
  value REAL NOT NULL,
  frame_id INTEGER NOT NULL,
  PRIMARY KEY (channel, ts_ms, frame_id)
);
CREATE INDEX IF NOT EXISTS points_ts ON points (ts_ms);
CREATE TABLE IF NOT EXISTS log (
  seq INTEGER PRIMARY KEY,
  t_ms INTEGER NOT NULL,
  kind TEXT NOT NULL,
  data_json TEXT NOT NULL,
  msg TEXT NOT NULL,
  cs TEXT NOT NULL,
  prev TEXT NOT NULL,
  hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fetches (
  id INTEGER PRIMARY KEY,
  t_ms INTEGER NOT NULL,
  ok INTEGER NOT NULL,
  http_status INTEGER,
  frames_seen INTEGER NOT NULL DEFAULT 0,
  frames_new INTEGER NOT NULL DEFAULT 0,
  message TEXT
);
CREATE TABLE IF NOT EXISTS observations (
  id INTEGER PRIMARY KEY,
  start_ms INTEGER NOT NULL,
  end_ms INTEGER NOT NULL,
  station_id INTEGER,
  station_name TEXT,
  lat REAL,
  lng REAL,
  max_alt REAL,
  mode TEXT,
  fetched_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS observations_end ON observations (end_ms);
CREATE TABLE IF NOT EXISTS satellites (
  norad INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  decoder TEXT NOT NULL,
  channels TEXT NOT NULL DEFAULT '',
  enabled INTEGER NOT NULL DEFAULT 1,
  added_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS spacewx (
  kind TEXT NOT NULL,
  t_ms INTEGER NOT NULL,
  value REAL NOT NULL,
  PRIMARY KEY (kind, t_ms)
);
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""


def now_ms() -> int:
    return int(time.time() * 1000)


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA journal_size_limit=4194304")   # keep the -wal file small on the SD card
    conn.executescript(SCHEMA)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(frames)")}
    for col, typ in (("sunlit", "INTEGER"), ("sub_lat", "REAL"), ("sub_lon", "REAL"),
                     ("phase_min", "REAL"), ("shadow_min", "REAL")):
        if col not in cols:
            conn.execute(f"ALTER TABLE frames ADD COLUMN {col} {typ}")
    conn.commit()
    return conn


PER_SAT_META = ("tle", "satellite", "last_attempt_ms", "last_ok_ms", "auth_error", "meta_refreshed_ms",
                "obs_refreshed_ms")

# Every station that hears a packet uploads it with its own reception time, a second or more
# apart, so identical bytes within this window are one transmission, not several.
SAME_PACKET_MS = 20_000


def same_packet(conn: sqlite3.Connection, norad: int, frame_hex: str, ts: int) -> bool:
    """True if this exact packet is already stored, heard by another station (or the same one twice)."""
    return conn.execute("SELECT 1 FROM frames WHERE norad=? AND ts_ms BETWEEN ? AND ? AND frame_hex=? LIMIT 1",
                        (norad, ts - SAME_PACKET_MS, ts + SAME_PACKET_MS, frame_hex)).fetchone() is not None


def dedupe_frames(conn: sqlite3.Connection) -> int:
    """One-off clean-up for databases filled before packets were matched across stations: upper-case
    the hex, then keep the first copy of each packet and drop the rest with their channel values.
    Returns how many copies were removed."""
    ids = [r[0] for r in conn.execute(
        "SELECT b.id FROM frames a JOIN frames b ON b.ts_ms BETWEEN a.ts_ms - ? AND a.ts_ms + ? "
        "AND UPPER(b.frame_hex)=UPPER(a.frame_hex) AND b.id>a.id AND b.norad IS a.norad",
        (SAME_PACKET_MS, SAME_PACKET_MS))]
    ids = sorted(set(ids))
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        q = ",".join("?" * len(chunk))
        conn.execute(f"DELETE FROM points WHERE frame_id IN ({q})", chunk)
        conn.execute(f"DELETE FROM frames WHERE id IN ({q})", chunk)
    conn.execute("UPDATE frames SET frame_hex=UPPER(frame_hex) WHERE frame_hex<>UPPER(frame_hex)")
    conn.commit()
    return len(ids)


def migrate(conn: sqlite3.Connection, cfg: Config) -> None:
    """Bring a single-satellite (v0.1/v0.2) database up to multi-satellite form, once.
    Existing rows belong to the satellite in config.toml."""
    s = cfg["satellite"]
    norad = int(s["norad"])
    for t in ("frames", "points", "observations", "fetches"):
        if "norad" not in {r[1] for r in conn.execute(f"PRAGMA table_info({t})")}:
            conn.execute(f"ALTER TABLE {t} ADD COLUMN norad INTEGER")
            conn.execute(f"UPDATE {t} SET norad=?", (norad,))
    conn.execute("CREATE INDEX IF NOT EXISTS frames_sat_ts ON frames (norad, ts_ms)")
    conn.execute("CREATE INDEX IF NOT EXISTS points_sat_ts ON points (norad, ts_ms)")
    conn.execute("CREATE INDEX IF NOT EXISTS obs_sat_end ON observations (norad, end_ms)")
    # tiny index over frames still waiting for an orbit position (usually none)
    conn.execute("CREATE INDEX IF NOT EXISTS frames_nophase ON frames (norad) WHERE phase_min IS NULL")
    if not conn.execute("SELECT 1 FROM satellites LIMIT 1").fetchone():
        conn.execute("INSERT INTO satellites(norad,name,decoder,channels,enabled,added_ms) VALUES(?,?,?,?,1,?)",
                     (norad, s["name"], s["decoder"], s.get("channels", ""), now_ms()))
    for k in PER_SAT_META:
        old = conn.execute("SELECT value FROM meta WHERE key=?", (k,)).fetchone()
        if old and not conn.execute("SELECT 1 FROM meta WHERE key=?", (f"{k}:{norad}",)).fetchone():
            conn.execute("INSERT INTO meta(key,value) VALUES(?,?)", (f"{k}:{norad}", old["value"]))
            conn.execute("DELETE FROM meta WHERE key=?", (k,))
    conn.commit()
    if not meta_get(conn, "deduped_v1"):
        n = dedupe_frames(conn)
        meta_set(conn, "deduped_v1", {"t": now_ms(), "removed": n})


def satellites(conn: sqlite3.Connection, enabled_only: bool=True) -> list[JSON]:
    q = "SELECT * FROM satellites" + (" WHERE enabled=1" if enabled_only else "") + " ORDER BY added_ms"
    return [dict(r) for r in conn.execute(q)]


def smeta_get(conn: sqlite3.Connection, norad: int, key: str, default: Any=None) -> Any:
    return meta_get(conn, f"{key}:{norad}", default)


def smeta_set(conn: sqlite3.Connection, norad: int, key: str, value: Any) -> None:
    meta_set(conn, f"{key}:{norad}", value)


def meta_get(conn: sqlite3.Connection, key: str, default: Any=None) -> Any:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    if row is None:
        return default
    try:
        return json.loads(row["value"])
    except ValueError:
        return default


def meta_set(conn: sqlite3.Connection, key: str, value: Any) -> None:
    conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, json.dumps(value)))
    conn.commit()


def record_fetch(conn: sqlite3.Connection, ok: bool, status: int | None, seen: int, new: int, message: str, norad: int | None=None) -> None:
    conn.execute("INSERT INTO fetches(t_ms,ok,http_status,frames_seen,frames_new,message,norad) VALUES(?,?,?,?,?,?,?)",
                 (now_ms(), 1 if ok else 0, status, seen, new, message[:500], norad))
    conn.execute("DELETE FROM fetches WHERE id NOT IN (SELECT id FROM fetches ORDER BY id DESC LIMIT 500)")
    conn.commit()


def connect_ro(path: Path) -> sqlite3.Connection:
    """A light read-only connection for the web server (no schema work, no writes)."""
    conn = sqlite3.connect(str(path), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def open_db(cfg: Config) -> sqlite3.Connection:
    conn = connect(cfg.db_path)
    migrate(conn, cfg)
    return conn


def storage(conn: sqlite3.Connection, db_path: Path) -> JSON:
    """SD card size and use, the database's size, and how fast it's growing."""
    import shutil
    out: JSON = {}
    try:
        du = shutil.disk_usage(db_path.parent)
        out.update(disk_total=du.total, disk_used=du.used, disk_free=du.free)
    except OSError:
        pass
    size = 0
    for suffix in ("", "-wal"):
        try:
            size += db_path.with_name(db_path.name + suffix).stat().st_size
        except OSError:
            pass
    out["db_bytes"] = size
    n, week = conn.execute("SELECT COUNT(*), SUM(CASE WHEN ts_ms>? THEN 1 ELSE 0 END) FROM frames",
                           (now_ms() - 7 * 86_400_000,)).fetchone()
    if n and size:
        per_day = size / n * (week or 0) / 7
        out["db_bytes_per_day"] = round(per_day)
        if per_day > 0 and "disk_free" in out:
            out["days_to_full"] = round(out["disk_free"] / per_day)
    if "disk_total" in out:
        frac = out["disk_free"] / out["disk_total"]
        out["level"] = "crit" if frac < 0.03 or out["disk_free"] < 300e6 else "warn" if frac < 0.10 or out["disk_free"] < 1e9 else "ok"
    return out
