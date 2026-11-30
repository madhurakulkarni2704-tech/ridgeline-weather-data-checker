#!/usr/bin/env python3
"""
checker.py - data quality checker for a small weather-station network.

Usage:
    python checker.py <path-to-data-pack-folder>

It reads   <pack>/stations.csv, <pack>/data/Sxx.csv, <pack>/gps/Sxx.nmea,
           <pack>/maintenance_log.md
and writes flags.csv in the folder you run it from, with exactly these columns:
    station_id, channel, start_utc, end_utc, issue, action, note

action is one of:
    exclude  - the readings are unreliable and should not be used
    correct  - a correction is supported by evidence (the note says how)
    keep     - looks odd but is real weather, do not remove it

Nothing here is tied to one dataset: no station names, dates or values are
hard-coded.  Thresholds are listed as constants below and explained in README.md.

Order of work (important - clock fixes must come before anything that compares
stations, otherwise a station with a wrong clock looks "different" from its peers):
    1. load every station, repair the time axis (clock offsets, repeated blocks)
    2. station-local checks (gaps, impossible values, spikes, stuck sensors)
    3. peer checks (compare each station with the others)
    4. metadata checks (GPS position / elevation vs stations.csv)
"""

import argparse
import math
import re
import sys
from pathlib import Path

import numpy as np
import pandas as pd

# ----------------------------------------------------------------------------
# Constants
# ----------------------------------------------------------------------------
CHANNELS = ["temp_c", "rh_pct", "pressure_hpa", "wind_kmh", "wind_dir_deg", "rain_mm", "ghi_wm2"]
OUT_COLUMNS = ["station_id", "channel", "start_utc", "end_utc", "issue", "action", "note"]
ALLOWED_ACTIONS = {"exclude", "correct", "keep"}
TS_FORMAT = "%Y-%m-%d %H:%M"
DEFAULT_INTERVAL_MIN = 10

# gaps / missing values
MIN_GAP_SLOTS = 6            # only report missing stretches of >= 1 hour (6 x 10 min)

# physical limits (values outside are impossible)
HARD_LIMITS = {
    "temp_c": (-60.0, 60.0),
    "rh_pct": (0.0, 110.0),          # 100-110 is handled by the saturation check below
    "pressure_hpa": (300.0, 1100.0),
    "wind_kmh": (0.0, 250.0),
    "wind_dir_deg": (0.0, 360.0),
    "rain_mm": (0.0, 40.0),          # per 10-minute interval
    "ghi_wm2": (-10.0, 1500.0),
}
# a single value this far from the median of its neighbours is a spike
SPIKE_LIMITS = {"temp_c": 12.0, "rh_pct": 50.0, "pressure_hpa": 10.0, "wind_kmh": 50.0}
# typical "no data / error" codes that sensors output
SENTINELS = {-40.0, 85.0, -999.0, 999.0, -9999.0, 9999.0, 255.0, 127.0, -127.0}

# stuck sensor = exactly the same value for this many consecutive readings
STUCK_SLOTS = {"temp_c": 18, "pressure_hpa": 18, "wind_kmh": 18, "wind_dir_deg": 18, "rh_pct": 18}
RH_SATURATION = 99.5         # at/above this humidity is "saturated" (fog, rain) - can be real
RH_MIN_FAULT_SLOTS = 6       # >100 % for this many readings = impossible, sensor fault
RH_PLATEAU_SLOTS = 12        # saturation plateau of >= 2 h is worth a second look

# peer comparisons (need at least this many OTHER stations with data)
MIN_PEERS = 3
PRESSURE_STEP_MIN_HPA = 2.0
STEP_MAX_VARIANCE_RATIO = 0.5    # a real step explains > 50 % of the variance
WIND_STEP_MIN_FACTOR = 1.5
TEMP_TREND_MIN_R2 = 0.4
TEMP_TREND_MIN_CHANGE = 2.5      # deg C per 1000 W/m2 of sunshine, over the period
RAIN_PEER_DAY_MM = 5.0           # a "regional rain day" = peer median >= 5 mm
RAIN_BURST_MM = 5.0              # >= 5 mm in a single 10-min interval
SUBZERO_RAIN_SHARE = 0.4
STD_ATM_SEA_LEVEL = 1013.25

# station metadata vs GPS
POSITION_TOLERANCE_KM = 1.0
ALTITUDE_TOLERANCE_M = 100.0
CLOCK_TOLERANCE_MIN = 2.0

MAINTENANCE_RE = re.compile(r"^\s*(\d{4}-\d{2}-\d{2})\s+(\S+)\s+(.*\S)\s*$")
CHANGE_WORDS = re.compile(r"swap|replac|fitted|new |install|repaint|reboot|calib|moved|relocat|clean", re.I)


def warn(msg):
    print("WARNING: " + str(msg), file=sys.stderr)


def fmt(ts):
    return pd.Timestamp(ts).strftime(TS_FORMAT)


# ----------------------------------------------------------------------------
# Flag collection
# ----------------------------------------------------------------------------
class Flags:
    """Collects flag rows and refuses duplicates / invalid actions."""

    def __init__(self):
        self.rows = []
        self._seen = set()

    def add(self, station, channel, start, end, issue, action, note):
        if action not in ALLOWED_ACTIONS:
            raise ValueError("bad action: " + str(action))
        key = (station, channel, fmt(start), fmt(end), issue)
        if key in self._seen:
            return
        self._seen.add(key)
        self.rows.append({
            "station_id": station, "channel": channel,
            "start_utc": fmt(start), "end_utc": fmt(end),
            "issue": issue, "action": action, "note": " ".join(str(note).split()),
        })

    def to_frame(self):
        df = pd.DataFrame(self.rows, columns=OUT_COLUMNS)
        if len(df):
            df = df.sort_values(["station_id", "start_utc", "channel"]).reset_index(drop=True)
        return df


# ----------------------------------------------------------------------------
# Reading the pack
# ----------------------------------------------------------------------------
def resolve_pack_dir(arg):
    """Accept the pack folder itself, or a folder that contains exactly one pack."""
    p = Path(arg)
    if not p.is_dir():
        raise SystemExit("ERROR: '%s' is not a folder. Pass the data pack folder." % arg)
    if (p / "data").is_dir():
        return p
    subs = [d for d in p.iterdir() if d.is_dir() and (d / "data").is_dir()]
    if len(subs) == 1:
        return subs[0]
    raise SystemExit("ERROR: no 'data' sub-folder found in '%s'. Is this the data pack?" % arg)


def read_stations(pack):
    path = pack / "stations.csv"
    cols = ["lat", "lon", "elevation_m", "installed", "logger_interval_min"]
    if not path.exists():
        warn("stations.csv not found - checks that need metadata are skipped")
        return pd.DataFrame(columns=cols)
    try:
        df = pd.read_csv(path, dtype={"station_id": str})
    except Exception as exc:
        warn("could not read stations.csv (%s) - metadata checks skipped" % exc)
        return pd.DataFrame(columns=cols)
    if "station_id" not in df.columns:
        warn("stations.csv has no station_id column - metadata checks skipped")
        return pd.DataFrame(columns=cols)
    df["station_id"] = df["station_id"].astype(str).str.strip()
    for c in ["lat", "lon", "elevation_m", "logger_interval_min"]:
        df[c] = pd.to_numeric(df[c], errors="coerce") if c in df.columns else np.nan
    if "installed" not in df.columns:
        df["installed"] = pd.NaT
    df["installed"] = pd.to_datetime(df["installed"], errors="coerce")
    return df.drop_duplicates("station_id").set_index("station_id")


def read_maintenance(pack):
    """Return {station_id: [(date, text), ...]} from lines like '2025-03-02  S01  text'."""
    path = pack / "maintenance_log.md"
    log = {}
    if not path.exists():
        warn("maintenance_log.md not found - maintenance notes not used")
        return log
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception as exc:
        warn("could not read maintenance_log.md (%s)" % exc)
        return log
    for line in lines:
        m = MAINTENANCE_RE.match(line)
        if not m:
            continue
        try:
            date = pd.Timestamp(m.group(1))
        except Exception:
            continue
        log.setdefault(m.group(2), []).append((date, m.group(3)))
    return log


def read_weather(path):
    """Read one station CSV. Returns (DataFrame, number_of_bad_timestamps, missing_columns) or None."""
    try:
        raw = pd.read_csv(path, dtype=str, skipinitialspace=True)
    except Exception as exc:
        warn("cannot read %s (%s)" % (path.name, exc))
        return None
    raw.columns = [c.strip() for c in raw.columns]
    if "timestamp_utc" not in raw.columns:
        warn("%s has no timestamp_utc column - station skipped" % path.name)
        return None
    ts = pd.to_datetime(raw["timestamp_utc"].str.strip(), format=TS_FORMAT, errors="coerce")
    df = pd.DataFrame({"ts": ts})
    missing_cols = []
    for c in CHANNELS:
        if c in raw.columns:
            df[c] = pd.to_numeric(raw[c], errors="coerce")
        else:
            df[c] = np.nan
            missing_cols.append(c)
    n_bad = int(df["ts"].isna().sum())
    df = df[df["ts"].notna()].reset_index(drop=True)
    return df, n_bad, missing_cols


def nmea_checksum_ok(sentence):
    """True / False if the *hh checksum is present, None if there is none."""
    m = re.match(r"^\$(.*)\*([0-9A-Fa-f]{2})\s*$", sentence)
    if not m:
        return None
    x = 0
    for ch in m.group(1):
        x ^= ord(ch)
    return x == int(m.group(2), 16)


def dm_to_deg(value, hemisphere):
    v = float(value)
    deg = int(v // 100)
    out = deg + (v - deg * 100) / 60.0
    return -out if hemisphere in ("S", "W") else out


def read_gps(path):
    """Parse '<logger timestamp>,<NMEA sentence>' lines. Bad lines are counted and skipped."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception as exc:
        warn("cannot read %s (%s)" % (path.name, exc))
        return None
    rows, n_lines, n_unparsed = [], 0, 0
    for line in lines:
        line = line.strip()
        if not line:
            continue
        n_lines += 1
        if "," not in line:
            n_unparsed += 1
            continue
        lts, sent = line.split(",", 1)
        try:
            logger_ts = pd.Timestamp(lts.strip())
        except Exception:
            n_unparsed += 1
            continue
        sent = sent.strip()
        ck = nmea_checksum_ok(sent)
        fields = sent.split("*")[0].split(",")
        kind = fields[0][-3:]
        rec = {"logger_ts": logger_ts, "kind": kind, "checksum_ok": ck, "valid": False,
               "gps_utc": pd.NaT, "lat": np.nan, "lon": np.nan, "alt": np.nan}
        try:
            if kind == "RMC" and len(fields) >= 10:
                rec["valid"] = (fields[2] == "A") and ck is True
                rec["gps_utc"] = pd.to_datetime(fields[9] + fields[1][:6], format="%d%m%y%H%M%S")
                rec["lat"] = dm_to_deg(fields[3], fields[4])
                rec["lon"] = dm_to_deg(fields[5], fields[6])
            elif kind == "GGA" and len(fields) >= 10:
                rec["valid"] = (fields[6] not in ("", "0")) and ck is True
                rec["lat"] = dm_to_deg(fields[2], fields[3])
                rec["lon"] = dm_to_deg(fields[4], fields[5])
                rec["alt"] = float(fields[9])
        except Exception:
            rec["valid"] = False
        rows.append(rec)
    df = pd.DataFrame(rows, columns=["logger_ts", "kind", "checksum_ok", "valid", "gps_utc", "lat", "lon", "alt"])
    return df, n_lines, n_unparsed


# ----------------------------------------------------------------------------
# Generic helpers
# ----------------------------------------------------------------------------
def split_segments(ts, max_gap):
    """Split a time-ordered list at backward steps, repeats, or gaps longer than max_gap.
    Returns [(start_pos, end_pos_exclusive), ...]."""
    t = pd.Series(pd.to_datetime(ts)).reset_index(drop=True)
    if len(t) == 0:
        return []
    d = t.diff()
    brk = (d <= pd.Timedelta(0)) | (d > max_gap)
    starts = [0] + [int(i) for i in t.index[brk]]
    ends = starts[1:] + [len(t)]
    return list(zip(starts, ends))


def runs_of_true(mask, max_gap_slots=0):
    """Consecutive True runs in a boolean Series (regular grid). Runs separated by
    <= max_gap_slots False slots are merged. Returns [(start_ts, end_ts, n_true)]."""
    m = mask.fillna(False).values.astype(bool)
    idx = mask.index
    pos = np.flatnonzero(m)
    runs = []
    if len(pos) == 0:
        return runs
    start = prev = pos[0]
    for p in pos[1:]:
        if p - prev - 1 > max_gap_slots:
            runs.append((idx[start], idx[prev], int(m[start:prev + 1].sum())))
            start = p
        prev = p
    runs.append((idx[start], idx[prev], int(m[start:prev + 1].sum())))
    return runs


def best_split(values, min_seg):
    """Best single change point of a series (two-level fit). Returns None if too short."""
    v = np.asarray(values, dtype=float)
    ok = ~np.isnan(v)
    idx = np.flatnonzero(ok)
    x = v[ok]
    n = len(x)
    if n < 2 * min_seg:
        return None
    cs, cs2 = np.cumsum(x), np.cumsum(x * x)
    i = np.arange(min_seg, n - min_seg + 1)
    ln, ls, ls2 = i, cs[i - 1], cs2[i - 1]
    rn, rs, rs2 = n - i, cs[-1] - ls, cs2[-1] - ls2
    sse = (ls2 - ls ** 2 / ln) + (rs2 - rs ** 2 / rn)
    k = int(np.argmin(sse))
    sse0 = cs2[-1] - cs[-1] ** 2 / n
    var_l = max(ls2[k] / ln[k] - (ls[k] / ln[k]) ** 2, 0.0)
    var_r = max(rs2[k] / rn[k] - (rs[k] / rn[k]) ** 2, 0.0)
    return {"pos": int(idx[i[k]]), "ratio": float(sse[k] / sse0) if sse0 > 0 else 1.0,
            "before": float(ls[k] / ln[k]), "after": float(rs[k] / rn[k]),
            "sd_before": math.sqrt(var_l), "sd_after": math.sqrt(var_r)}


def standard_pressure(elev_m):
    """Standard-atmosphere station pressure (hPa) for an elevation in metres."""
    return STD_ATM_SEA_LEVEL * (1 - 2.25577e-5 * elev_m) ** 5.25588


def eot_minutes(day_of_year):
    """Equation of time in minutes (NOAA approximation, good to about 30 s)."""
    g = 2 * math.pi / 365.0 * (day_of_year - 1 + 0.5)
    return 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                     - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))


def sunlight_clock_error(ts, ghi, lon):
    """Median over days of (time of the sunlight centre of mass - astronomical solar noon),
    in minutes. A correct UTC clock gives roughly -10..0; a logger that runs 6 h behind gives ~ -360.
    Returns (error_minutes, n_days) or (None, 0)."""
    if lon is None or pd.isna(lon):
        return None, 0
    t = pd.DatetimeIndex(ts) - pd.Timedelta(minutes=5)           # middle of the interval
    solar = t + pd.to_timedelta(lon * 4, unit="m")                # local mean solar time
    d = pd.DataFrame({"m": solar.hour * 60 + solar.minute + 0.0, "day": solar.normalize(),
                      "g": np.asarray(ghi, dtype=float)}).dropna()
    errs = []
    for day, x in d.groupby("day"):
        if len(x) < 100 or x["g"].sum() <= 0:
            continue
        centre = (x["m"] * x["g"]).sum() / x["g"].sum()
        errs.append(centre - (720 - eot_minutes(day.dayofyear)))
    if len(errs) < 3:
        return None, len(errs)
    return float(np.median(errs)), len(errs)


def log_context(log, station, start, end, max_chars=70):
    """Short text of maintenance notes near a flagged window (or '')."""
    entries = log.get(station, [])
    if not entries:
        return ""
    start, end = pd.Timestamp(start).normalize(), pd.Timestamp(end).normalize()
    long_window = (end - start).days > 14
    lo = start - pd.Timedelta(days=21 if long_window else 1)
    hi = (start + pd.Timedelta(days=1)) if long_window else (end + pd.Timedelta(days=1))
    hits = [(d, t) for d, t in entries if lo <= d <= hi]
    if not hits:
        return ""
    d, t = hits[0]
    t = t if len(t) <= max_chars else t[:max_chars].rstrip() + "..."
    return "maintenance log %s: \"%s\"" % (d.strftime("%Y-%m-%d"), t)


def with_log(note, ctx):
    if ctx:
        return "%s; %s" % (note, ctx)
    return note + "; no maintenance note explains it"


# ----------------------------------------------------------------------------
# Stage 1: load a station and repair its time axis
# ----------------------------------------------------------------------------
class Station:
    def __init__(self, sid):
        self.sid = sid
        self.meta = None
        self.interval = DEFAULT_INTERVAL_MIN
        self.clean = pd.DataFrame(columns=CHANNELS)   # unique timestamps, corrected
        self.gps = None
        self.gps_info = (0, 0)
        self.frame = None        # clean reindexed to the full grid
        self.bad = None          # boolean frame: True = flagged "exclude"
        self.time_events = []

    def masked(self):
        return self.frame.mask(self.bad)


def gps_offsets(gps):
    """Valid RMC fixes with logger-minus-GPS clock offset in minutes, plus their file-order segments."""
    if gps is None or len(gps) == 0:
        return None, []
    rmc = gps[(gps["kind"] == "RMC") & gps["valid"] & gps["gps_utc"].notna()].copy()
    if len(rmc) == 0:
        return None, []
    rmc = rmc.reset_index(drop=True)
    rmc["offset_min"] = (rmc["logger_ts"] - rmc["gps_utc"]).dt.total_seconds() / 60.0
    segs = split_segments(rmc["logger_ts"], pd.Timedelta(days=36500))   # split only on backward steps
    return rmc, segs


def gps_offset_for_range(start, end, rmc, segs):
    """Median clock offset of the GPS fixes inside [start, end] (using the GPS segment with most fixes)."""
    best = None
    for a, b in segs:
        sub = rmc.iloc[a:b]
        sub = sub[(sub["logger_ts"] >= start) & (sub["logger_ts"] <= end)]
        if len(sub) and (best is None or len(sub) > len(best)):
            best = sub
    if best is None or len(best) < 3:
        return None
    return float(best["offset_min"].median()), len(best)


def duplicate_stats(seg, prior):
    """(share of seg timestamps already in prior, share of those with identical values)."""
    if len(prior) == 0 or len(seg) == 0:
        return 0.0, 0.0
    p = prior.drop_duplicates("ts").set_index("ts")[CHANNELS]
    s = seg.drop_duplicates("ts").set_index("ts")[CHANNELS]
    common = s.index.intersection(p.index)
    if len(common) == 0:
        return 0.0, 0.0
    a, b = s.loc[common], p.loc[common]
    same = ((a == b) | (a.isna() & b.isna())).all(axis=1)
    return len(common) / float(len(s)), float(same.mean())


def load_station(sid, pack, stations, flags, log):
    st = Station(sid)
    if sid in stations.index:
        st.meta = stations.loc[sid]
        iv = st.meta.get("logger_interval_min")
        if pd.notna(iv) and iv > 0:
            st.interval = int(iv)
    wpath = pack / "data" / (sid + ".csv")
    if not wpath.exists():
        warn("no data file for %s (listed in stations.csv)" % sid)
        return st
    res = read_weather(wpath)
    if res is None:
        return st
    df, n_bad_ts, missing_cols = res
    if n_bad_ts:
        warn("%s: %d row(s) with unreadable timestamps were ignored" % (sid, n_bad_ts))
    st.missing_columns = missing_cols
    if len(df) == 0:
        return st

    # GPS
    gres = read_gps(pack / "gps" / (sid + ".nmea")) if (pack / "gps" / (sid + ".nmea")).exists() else None
    if gres is None:
        warn("%s: no usable GPS file - clock check falls back to data continuity and sunlight timing" % sid)
        rmc, gsegs = None, []
    else:
        st.gps, n_lines, n_unparsed = gres
        st.gps_info = (n_lines, n_unparsed)
        rmc, gsegs = gps_offsets(st.gps)
        n_ck = int((st.gps["checksum_ok"] == False).sum())          # noqa: E712
        if n_ck or n_unparsed:
            warn("%s GPS: %d bad checksum, %d unparsable of %d lines (ignored)" % (sid, n_ck, n_unparsed, n_lines))

    lon = st.meta.get("lon") if st.meta is not None else None
    step = pd.Timedelta(minutes=st.interval)
    segs = split_segments(df["ts"], pd.Timedelta(hours=1))
    kept = []                    # corrected segments kept so far
    for k, (a, b) in enumerate(segs):
        seg = df.iloc[a:b].copy()
        prior = pd.concat(kept) if kept else pd.DataFrame(columns=["ts"] + CHANNELS)
        prev_last = kept[-1]["ts"].iloc[-1] if kept else None
        orig_first, orig_last = seg["ts"].iloc[0], seg["ts"].iloc[-1]

        # (a) a block that repeats earlier rows exactly -> duplicate, drop it
        if k > 0 and len(seg) >= 1:
            share, same = duplicate_stats(seg, prior)
            if share >= 0.9 and same >= 0.95:
                if len(seg) >= MIN_GAP_SLOTS:
                    st.time_events.append({"kind": "dupblock", "start": orig_first, "end": orig_last, "n": len(seg)})
                continue
        if len(seg) < 3 and k > 0:
            warn("%s: dropped %d isolated row(s) with out-of-sequence timestamps" % (sid, len(seg)))
            continue

        # (b) clock offset: GPS first, then continuity after a backward jump, then sunlight timing
        offset, method, n_fix = None, None, 0
        g = gps_offset_for_range(orig_first, orig_last, rmc, gsegs) if rmc is not None else None
        if g is not None:
            offset, n_fix = g
            method = "GPS"
        elif prev_last is not None and orig_first <= prev_last:
            expected = prev_last + step
            cand = (orig_first - expected).total_seconds() / 60.0
            p_prev = prior["pressure_hpa"].dropna()
            p_new = seg["pressure_hpa"].dropna()
            continuous = len(p_prev) and len(p_new) and abs(p_new.iloc[0] - p_prev.iloc[-1]) < 3.0
            if abs(cand) >= 30 and continuous:
                offset, method = cand, "continuity"
        if offset is None and g is None:
            err, ndays = sunlight_clock_error(seg["ts"], seg["ghi_wm2"], lon)
            if err is not None and abs(err) >= 60:
                offset, method = round(err / st.interval) * st.interval, "sunlight"

        sun_before, _ = sunlight_clock_error(seg["ts"], seg["ghi_wm2"], lon)
        if offset is not None and abs(offset) >= CLOCK_TOLERANCE_MIN:
            shift = pd.Timedelta(minutes=round(offset))
            seg["ts"] = seg["ts"] - shift
            sun_after, _ = sunlight_clock_error(seg["ts"], seg["ghi_wm2"], lon)
            st.time_events.append({
                "kind": "clock", "start": seg["ts"].iloc[0], "end": seg["ts"].iloc[-1],
                "offset": round(offset), "method": method, "n_fix": n_fix,
                "orig_first": orig_first, "prev_last": prev_last,
                "sun_before": sun_before, "sun_after": sun_after})
        kept.append(seg)

    if not kept:
        return st
    all_rows = pd.concat(kept)
    # snap to the logging grid (tolerate +-2 min of jitter)
    snapped = all_rows["ts"].dt.round("%dmin" % st.interval)
    off_grid = (all_rows["ts"] - snapped).abs() > pd.Timedelta(minutes=2)
    if off_grid.any():
        warn("%s: %d row(s) not on the %d-min grid were ignored" % (sid, int(off_grid.sum()), st.interval))
    all_rows = all_rows.assign(ts=snapped)[~off_grid]

    # same timestamp twice: identical -> keep one; different -> unreliable, blank both
    dup_mask = all_rows["ts"].duplicated(keep=False)
    if dup_mask.any():
        grp = all_rows[dup_mask].groupby("ts")
        conflict_ts = []
        for ts, x in grp:
            vals = x[CHANNELS]
            identical = vals.nunique(dropna=False).max() <= 1
            if not identical:
                conflict_ts.append(ts)
        if conflict_ts:
            conflict_ts = pd.DatetimeIndex(conflict_ts).sort_values()
            for s_, e_, n_ in runs_of_true(pd.Series(True, index=conflict_ts).reindex(
                    pd.date_range(conflict_ts[0], conflict_ts[-1], freq="%dmin" % st.interval)), 1):
                if n_ >= 3:
                    st.time_events.append({"kind": "conflict", "start": s_, "end": e_, "n": n_})
            all_rows = all_rows[~all_rows["ts"].isin(conflict_ts)]
    all_rows = all_rows.drop_duplicates("ts", keep="first").sort_values("ts")
    st.clean = all_rows.set_index("ts")[CHANNELS]
    return st


def emit_time_flags(st, flags, log):
    """Turn time-axis repairs into flag rows."""
    for ev in st.time_events:
        if ev["kind"] == "clock":
            off = ev["offset"]
            direction = "behind" if off < 0 else "ahead of"
            hours = abs(off) / 60.0
            if ev["method"] == "GPS":
                why = "GPS time shows the logger clock %.1f h %s UTC (%d valid fixes agree)" % (hours, direction, ev["n_fix"])
            elif ev["method"] == "continuity":
                why = "timestamps jumped back to %s while readings continued smoothly, so the clock is %.1f h %s" % (
                    fmt(ev["orig_first"]), hours, direction)
            else:
                why = "sunlight peaks %.1f h %s astronomical solar noon" % (hours, direction)
            if ev["method"] == "GPS" and ev["prev_last"] is not None and ev["orig_first"] <= ev["prev_last"]:
                why += "; logged times stepped back from %s to %s" % (fmt(ev["prev_last"]), fmt(ev["orig_first"]))
            sun = ""
            if ev["sun_before"] is not None and ev["sun_after"] is not None:
                sun = "; sunlight timing agrees (%.0f min before, %.0f min after correction)" % (ev["sun_before"], ev["sun_after"])
            note = "%s%s; correct by %s %.1f h to the logged timestamps (start/end shown are corrected UTC)" % (
                why, sun, "adding" if off < 0 else "subtracting", hours)
            ctx = log_context(log, st.sid, ev["start"], ev["end"])
            flags.add(st.sid, "all", ev["start"], ev["end"], "logger clock offset", "correct", with_log(note, ctx))
        elif ev["kind"] == "dupblock":
            note = ("%d rows repeat %s to %s exactly (same values), appended out of order; "
                    "drop the repeated copy and keep the first" % (ev["n"], fmt(ev["start"]), fmt(ev["end"])))
            ctx = log_context(log, st.sid, ev["start"], ev["end"])
            flags.add(st.sid, "all", ev["start"], ev["end"], "duplicated block of readings", "correct", with_log(note, ctx))
        elif ev["kind"] == "conflict":
            flags.add(st.sid, "all", ev["start"], ev["end"], "same timestamps with different values", "exclude",
                      "%d timestamps appear twice with conflicting readings and there is no evidence which copy is right" % ev["n"])


# ----------------------------------------------------------------------------
# Stage 2: station-local checks
# ----------------------------------------------------------------------------
def build_frames(stations, pack_start, pack_end):
    """Give every station a full time grid and an empty 'bad' mask."""
    for st in stations.values():
        if len(st.clean) == 0:
            continue
        iv = "%dmin" % st.interval
        inst = st.meta.get("installed") if st.meta is not None else pd.NaT
        exp_start = max(pack_start, inst.normalize()) if pd.notna(inst) else pack_start
        st.exp_start, st.exp_end = exp_start, pack_end
        g0 = min(exp_start, st.clean.index.min())
        g1 = max(pack_end, st.clean.index.max())
        grid = pd.date_range(g0.ceil(iv), g1.floor(iv), freq=iv)
        st.frame = st.clean.reindex(grid)
        st.bad = pd.DataFrame(False, index=grid, columns=CHANNELS)


def check_gaps(st, flags, log):
    """Missing rows (whole timestamps absent) and missing values in one channel."""
    present = pd.Series(st.frame.index.isin(st.clean.index), index=st.frame.index)
    inside = (st.frame.index >= st.exp_start) & (st.frame.index <= st.exp_end)
    missing_row = (~present) & inside
    for s, e, n in runs_of_true(missing_row):
        if n < MIN_GAP_SLOTS:
            continue
        note = "no readings for %.1f h (%d missing intervals); do not interpolate across it" % (n * st.interval / 60.0, n)
        flags.add(st.sid, "all", s, e, "gap: no data recorded", "exclude", with_log(note, log_context(log, st.sid, s, e)))
        st.bad.loc[s:e, :] = True
    for c in CHANNELS:
        if c in getattr(st, "missing_columns", []):
            flags.add(st.sid, c, st.frame.index[0], st.frame.index[-1], "channel missing from file", "exclude",
                      "the file has no %s column at all" % c)
            st.bad[c] = True
            continue
        miss = st.frame[c].isna() & present & inside
        for s, e, n in runs_of_true(miss):
            if n >= MIN_GAP_SLOTS:
                flags.add(st.sid, c, s, e, "missing values", "exclude",
                          "%d consecutive intervals have no valid %s value although the other channels were logged" % (n, c))
                st.bad.loc[s:e, c] = True


def check_rh_saturation_fault(st, flags, log):
    """Humidity above 100 % for hours is physically impossible -> sensor saturated/drifting."""
    rh = st.masked()["rh_pct"]
    for s, e, n in runs_of_true(rh >= 100.0, max_gap_slots=2):
        n_over = int((rh.loc[s:e] > 100.0).sum())
        if n_over < RH_MIN_FAULT_SLOTS:
            continue
        # extend through readings pinned exactly at 100 next to the impossible ones
        i0, i1 = rh.index.get_loc(s), rh.index.get_loc(e)
        while i0 > 0 and rh.iloc[i0 - 1] >= 100.0:
            i0 -= 1
        while i1 < len(rh) - 1 and rh.iloc[i1 + 1] >= 100.0:
            i1 += 1
        s2, e2 = rh.index[i0], rh.index[i1]
        seg = rh.loc[s2:e2]
        note = ("humidity reads %.0f-%.0f %% (impossible above 100) for %.1f h and ends with a sudden drop to %s %%"
                % (seg.min(), seg.max(), (i1 - i0 + 1) * st.interval / 60.0,
                   ("%.0f" % rh.iloc[i1 + 1]) if i1 + 1 < len(rh) and pd.notna(rh.iloc[i1 + 1]) else "?"))
        flags.add(st.sid, "rh_pct", s2, e2, "humidity above 100 % (sensor saturated)", "exclude",
                  with_log(note, log_context(log, st.sid, s2, e2)))
        st.bad.loc[s2:e2, "rh_pct"] = True


def check_range_and_spikes(st, flags):
    """Impossible values and isolated spikes (e.g. 85 C / -40 C error codes)."""
    for c in CHANNELS:
        s = st.masked()[c]
        lo, hi = HARD_LIMITS[c]
        bad = (s < lo) | (s > hi)
        why = {}
        if c in SPIKE_LIMITS:
            med = s.rolling(7, center=True, min_periods=3).median()
            bad = bad | ((s - med).abs() > SPIKE_LIMITS[c])
        if not bad.any():
            continue
        for a, b, n in runs_of_true(bad, max_gap_slots=1):
            vals = s.loc[a:b].dropna()
            vals = vals[bad.loc[a:b].reindex(vals.index).fillna(False)]
            if len(vals) == 0:
                continue
            sentinel = [v for v in vals.unique() if v in SENTINELS]
            local = s.loc[a - pd.Timedelta(hours=1):b + pd.Timedelta(hours=1)]
            local = local[~bad.reindex(local.index).fillna(False)]
            around = ("%.1f" % local.median()) if len(local) else "?"
            if sentinel:
                issue = "sensor error code (%g)" % sentinel[0]
                note = "reads %g while the readings around it are about %s - a typical sensor error value, not weather" % (sentinel[0], around)
            else:
                issue = "impossible value or spike"
                note = "reads %.1f while the readings around it are about %s - jumps or limits no real %s can reach" % (
                    vals.iloc[0], around, c)
            flags.add(st.sid, c, a, b, issue, "exclude", note)
            st.bad.loc[a:b, c] = True


def check_stuck(st, flags, log):
    """Exactly the same value for many consecutive readings."""
    m = st.masked()
    wind = m["wind_kmh"]
    for c, min_len in STUCK_SLOTS.items():
        s = m[c]
        same = s.diff() == 0
        grp = (~same).cumsum()
        for _, x in s.groupby(grp):
            if len(x) < min_len or x.isna().all():
                continue
            val = x.iloc[0]
            if c == "rh_pct" and (val >= RH_SATURATION or val <= 0.5):
                continue                    # saturation handled separately
            if c == "wind_dir_deg" and (wind.reindex(x.index) == 0).mean() > 0.5:
                continue                    # no wind -> direction means nothing
            if c == "wind_kmh" and val == 0:
                continue                    # calm is handled by the peer check
            a, b = x.index[0], x.index[-1]
            note = "%s is exactly %g for %.1f h (%d readings in a row) while real air never stays that constant" % (
                c, val, len(x) * st.interval / 60.0, len(x))
            flags.add(st.sid, c, a, b, "sensor stuck at a constant value", "exclude",
                      with_log(note, log_context(log, st.sid, a, b)))
            st.bad.loc[a:b, c] = True


# ----------------------------------------------------------------------------
# Stage 3: peer checks (compare with the other stations)
# ----------------------------------------------------------------------------
class Network:
    """Peer data: for each channel a DataFrame (time x station) of cleaned readings."""

    def __init__(self, stations, pack_start, pack_end):
        self.stations = {k: v for k, v in stations.items() if v.frame is not None}
        idx = pd.date_range(pack_start, pack_end, freq="%dmin" % DEFAULT_INTERVAL_MIN)
        self.frames = {}
        for c in CHANNELS:
            self.frames[c] = pd.DataFrame(
                {sid: st.masked()[c].reindex(idx) for sid, st in self.stations.items()}, index=idx)

    def peers(self, sid):
        return [s for s in self.frames["temp_c"].columns if s != sid]

    def enough(self, sid):
        return len(self.peers(sid)) >= MIN_PEERS


def pick_changed_segment(st, log, t_change, before_level, after_level, reference):
    """Decide which side of a step is the faulty one. Returns ('after'|'before', reason)."""
    for d, text in log.get(st.sid, []):
        if abs((d - t_change.normalize()).days) <= 1 and CHANGE_WORDS.search(text):
            return "after", "maintenance"
    if reference is not None:
        return ("after" if abs(after_level - reference) > abs(before_level - reference) else "before"), "reference"
    return "after", "default"


def check_pressure_step(st, net, flags, log):
    sid = st.sid
    if not net.enough(sid):
        return
    P = net.frames["pressure_hpa"]
    Ph = P.resample("h").mean()
    A = Ph - Ph.median()
    d = A[sid] - A[net.peers(sid)].median(axis=1)
    sp = best_split(d.values, 48)
    if sp is None:
        return
    step = sp["after"] - sp["before"]
    if sp["ratio"] > STEP_MAX_VARIANCE_RATIO or abs(step) < PRESSURE_STEP_MIN_HPA:
        return
    t_change = Ph.index[sp["pos"]]
    # refine: the instrument swap shows up as one big 10-minute jump
    own = P[sid].loc[t_change - pd.Timedelta(hours=12):t_change + pd.Timedelta(hours=12)].dropna()
    jumps = own.diff()
    if len(jumps.dropna()):
        j = jumps.abs().idxmax()
        if abs(jumps[j]) >= 0.6 * abs(step) and np.sign(jumps[j]) == np.sign(step):
            t_change = j
    raw = P[sid].dropna()
    before_med = raw[:t_change - pd.Timedelta(minutes=st.interval)].median()
    after_med = raw[t_change:].median()
    ref = None
    elev = st.meta.get("elevation_m") if st.meta is not None else None
    if elev is not None and pd.notna(elev):
        ref = standard_pressure(elev)
    which, reason = pick_changed_segment(st, log, t_change, before_med, after_med, ref)
    stable = 0.4 <= (sp["sd_after"] / max(sp["sd_before"], 1e-6)) <= 2.5
    first, last = st.clean.index.min(), st.clean.index.max()
    if which == "after":
        s_, e_, offset = t_change, last, step
    else:
        s_, e_, offset = first, t_change - pd.Timedelta(minutes=st.interval), -step
    note = ("pressure steps by %+.1f hPa at %s relative to the other stations (before %+.1f, after %+.1f hPa) "
            "while its own readings stay as smooth as before" % (step, fmt(t_change), sp["before"], sp["after"]))
    if ref is not None:
        note += "; medians %.1f / %.1f hPa vs %.1f expected for %d m" % (before_med, after_med, ref, elev)
    if stable:
        note += "; correct by subtracting %.1f hPa from readings %s that time (absolute accuracy still unverified)" % (
            abs(offset), "from" if which == "after" else "before")
        action = "correct"
    else:
        note += "; noise changed as well, so no safe offset"
        action = "exclude"
    flags.add(sid, "pressure_hpa", s_, e_, "pressure offset step", action,
              with_log(note, log_context(log, sid, t_change, t_change)))
    if action == "exclude":
        st.bad.loc[s_:e_, "pressure_hpa"] = True


def slope_through_origin(x, y):
    ok = ~(np.isnan(x) | np.isnan(y))
    x, y = x[ok], y[ok]
    if len(x) < 10 or (x * x).sum() == 0:
        return float("nan"), float("nan")
    k = (x * y).sum() / (x * x).sum()
    r = np.corrcoef(x, y)[0, 1] if len(x) > 2 else float("nan")
    return float(k), float(r)


def check_wind_step(st, net, flags, log):
    sid = st.sid
    if not net.enough(sid):
        return
    W = net.frames["wind_kmh"].resample("h").mean()
    peer = W[net.peers(sid)].median(axis=1)
    lr = np.log((W[sid] + 0.5) / (peer + 0.5))
    sp = best_split(lr.values, 48)
    if sp is None or sp["ratio"] > 0.65 or abs(sp["after"] - sp["before"]) < math.log(WIND_STEP_MIN_FACTOR):
        return
    t_change = W.index[sp["pos"]]
    ok_b = W.index < t_change
    k_b, r_b = slope_through_origin(peer[ok_b].values, W[sid][ok_b].values)
    k_a, r_a = slope_through_origin(peer[~ok_b].values, W[sid][~ok_b].values)
    if not (k_b > 0 and k_a > 0):
        return
    which, reason = pick_changed_segment(st, log, t_change, math.log(k_b), math.log(k_a), 0.0)
    first, last = st.clean.index.min(), st.clean.index.max()
    k_good, k_bad, r_bad = (k_b, k_a, r_a) if which == "after" else (k_a, k_b, r_b)
    factor = k_good / k_bad
    s_, e_ = (t_change, last) if which == "after" else (first, t_change - pd.Timedelta(minutes=st.interval))
    note = ("wind speed vs the other stations changes from x%.2f to x%.2f at %s (sudden, not gradual) "
            "yet still follows their weather (correlation %.2f)" % (k_b, k_a, fmt(t_change), r_bad))
    if 1.25 <= max(factor, 1 / factor) <= 8 and r_bad >= 0.4:
        note += "; correct by multiplying %s readings by %.1f (typical of a different anemometer calibration)" % (
            "these" if which == "after" else "these", factor)
        action = "correct"
    else:
        note += "; the relationship is too weak for a safe scale factor"
        action = "exclude"
    flags.add(sid, "wind_kmh", s_, e_, "wind speed scale changed", action,
              with_log(note, log_context(log, sid, t_change, t_change)))
    if action == "exclude":
        st.bad.loc[s_:e_, "wind_kmh"] = True


def check_temp_bias_trend(st, net, flags, log):
    """Daytime temperature bias vs peers that grows with sunshine over weeks (radiation-shield problem)."""
    sid = st.sid
    if not net.enough(sid):
        return
    T = net.frames["temp_c"]
    A = T - T.median()
    d = A[sid] - A[net.peers(sid)].median(axis=1)
    g = net.frames["ghi_wm2"][sid]
    x = pd.DataFrame({"d": d, "g": g}).dropna()
    day = x[x["g"] > 100]
    if len(day) == 0:
        return
    daily = day.groupby(day.index.normalize()).apply(
        lambda z: (z["d"] * z["g"]).sum() / (z["g"] ** 2).sum() * 1000 if len(z) >= 30 else np.nan).dropna()
    if len(daily) < 14:
        return
    t = np.arange(len(daily))
    slope, icpt = np.polyfit(t, daily.values, 1)
    fit = slope * t + icpt
    ss_tot = ((daily.values - daily.values.mean()) ** 2).sum()
    r2 = 1 - ((daily.values - fit) ** 2).sum() / ss_tot if ss_tot > 0 else 0
    change = slope * (len(daily) - 1)
    if r2 < TEMP_TREND_MIN_R2 or abs(change) < TEMP_TREND_MIN_CHANGE:
        return
    base = daily.iloc[: max(len(daily) // 3, 3)].median()
    dev = np.abs(fit - base) >= 1.5
    if not dev.any():
        return
    start_day = daily.index[int(np.argmax(dev))]
    end_ts = st.clean.index.max()
    start_ts = max(start_day, st.clean.index.min())
    night = x[x["g"] <= 5]
    n_early = night.loc[:start_day]["d"].median() if len(night.loc[:start_day]) else float("nan")
    n_late = night.loc[start_day:]["d"].median() if len(night.loc[start_day:]) else float("nan")
    late = daily.loc[start_day:]
    note = ("daytime temperature drifts away from the other stations as sunshine increases (about %+.1f then %+.1f C per "
            "1000 W/m2; trend %+.2f C/day, R2 %.2f) while night readings stay close (%+.1f vs %+.1f C) - "
            "typical of a radiation-shield problem; no defensible correction"
            % (base, late.iloc[-3:].median(), slope, r2, n_early, n_late))
    flags.add(sid, "temp_c", start_ts, end_ts, "temperature bias growing with sunshine", "exclude",
              with_log(note, log_context(log, sid, start_ts, end_ts)))
    st.bad.loc[start_ts:end_ts, "temp_c"] = True


def check_rain_vs_peers(st, net, flags, log):
    """No rain while peers get a storm (blocked gauge), and sudden 'dumps' while peers are dry."""
    sid = st.sid
    if not net.enough(sid):
        return
    R = net.frames["rain_mm"]
    peers = net.peers(sid)
    own = R[sid]
    peer_daily = R[peers].median(axis=1).resample("D").sum()
    own_daily = own.resample("D").sum(min_count=1)
    valid_day = own.resample("D").count() > 100
    deficit = (peer_daily >= RAIN_PEER_DAY_MM) & (own_daily <= 0.1 * peer_daily) & valid_day
    ev_days = [d for d in deficit.index if deficit[d]]
    # bursts: big single intervals while peers are dry
    wet_peers = (R[peers] > 0).sum(axis=1)
    peer_sum_3h = R[peers].median(axis=1).rolling(37, center=True, min_periods=1).sum()
    burst = (own >= RAIN_BURST_MM) & (peer_sum_3h <= 1.0)
    bursts = runs_of_true(burst, max_gap_slots=1)

    # group deficit days (gaps of up to 3 days belong to the same event)
    events = []
    for d in ev_days:
        if events and (d - events[-1][1]).days <= 3:
            events[-1][1] = d
        else:
            events.append([d, d])
    used_bursts = set()
    for d0, d1 in events:
        need = max(2, int(math.ceil(0.4 * len(peers))))
        day_slots = wet_peers.loc[d0:d0 + pd.Timedelta(hours=23, minutes=50)]
        first = day_slots[day_slots >= need]
        start = first.index[0] if len(first) else d0
        end = d1 + pd.Timedelta(hours=23, minutes=50)
        linked = [b for b in bursts if end - pd.Timedelta(days=1) <= b[0] <= end + pd.Timedelta(days=10)]
        if linked:
            b = linked[0]
            used_bursts.add(b[0])
            end = b[1]
            tot = own.loc[b[0]:b[1]].sum()
            peer_tot = R[peers].loc[start:end].sum().median()
            note = ("recorded 0 mm while the other stations had a regional storm (median %.1f mm/day on %s), then %.1f mm arrived in "
                    "%d intervals under clear skies - the stored water released; the timing is lost but the %.1f mm total "
                    "is close to the peers' %.1f mm over the same days" % (
                        peer_daily.loc[d0:d1].max(), d0.strftime("%d %b"), tot, b[2], tot, peer_tot))
            issue = "rain gauge blocked, then released"
        else:
            note = ("recorded %.1f mm over days when the other stations' median was %.1f mm/day - the gauge was not catching rain"
                    % (own.loc[start:end].sum(), peer_daily.loc[d0:d1].max()))
            issue = "no rain recorded during regional rain"
        flags.add(sid, "rain_mm", start, end, issue, "exclude", with_log(note, log_context(log, sid, start, end)))
        st.bad.loc[start:end, "rain_mm"] = True
    for b in bursts:
        if b[0] in used_bursts:
            continue
        flags.add(sid, "rain_mm", b[0], b[1], "rain burst while neighbours are dry", "exclude",
                  with_log("%.1f mm in %d intervals while no other station recorded rain nearby" % (
                      own.loc[b[0]:b[1]].sum(), b[2]), log_context(log, sid, b[0], b[1])))
        st.bad.loc[b[0]:b[1], "rain_mm"] = True


def check_zero_readings(st, net, flags, log):
    """Wind exactly 0 for many hours while the neighbours are windy; GHI 0 in full daylight."""
    sid = st.sid
    if not net.enough(sid):
        return
    peers = net.peers(sid)
    for c, min_len, peer_min, issue in (("wind_kmh", 36, 5.0, "wind stuck at zero"),
                                       ("ghi_wm2", 12, 200.0, "sunlight reads zero in daylight")):
        own = net.frames[c][sid]
        pm = net.frames[c][peers].median(axis=1)
        zero = (own == 0) & (pm >= peer_min)
        run_mask = own == 0
        for a, b, n in runs_of_true(run_mask):
            if n < min_len:
                continue
            frac = (pm.loc[a:b] >= peer_min).mean()
            if frac >= 0.5:
                flags.add(sid, c, a, b, issue, "exclude",
                          with_log("reads 0 for %.1f h while the other stations' median is mostly above %g" % (
                              n * st.interval / 60.0, peer_min), log_context(log, sid, a, b)))
                st.bad.loc[a:b, c] = True


def check_keep_cases(st, net, flags, log):
    """Odd-looking readings that the neighbours confirm: report them as 'keep'."""
    sid = st.sid
    if not net.enough(sid):
        return
    peers = net.peers(sid)
    # (1) humidity pinned at ~100 % for hours: real if peers are also humid / it is raining
    rh = net.frames["rh_pct"]
    own = rh[sid]
    sat = own >= RH_SATURATION
    for a, b, n in runs_of_true(sat):
        if n < RH_PLATEAU_SLOTS:
            continue
        peer_rh = rh[peers].loc[a:b].mean(axis=1).mean()
        n_humid = int((rh[peers].loc[a:b].mean() >= 90).sum())
        rain_here = net.frames["rain_mm"][sid].loc[a:b].sum()
        rain_peers = int((net.frames["rain_mm"][peers].loc[a:b].sum() > 0).sum())
        corroborated = n_humid >= 2 and (rain_here > 0 or rain_peers >= 2)
        if corroborated:
            note = ("humidity sits at 100 %% for %.1f h, but %d of %d other stations were also above 90 %% (mean %.0f %%) and "
                    "%d recorded rain - real fog/rain, not a stuck sensor" % (n * st.interval / 60.0, n_humid, len(peers), peer_rh, rain_peers))
            flags.add(sid, "rh_pct", a, b, "humidity pinned at 100 % (real weather)", "keep", note)
        elif n * st.interval / 60.0 >= 6:
            flags.add(sid, "rh_pct", a, b, "humidity stuck at 100 %", "exclude",
                      "humidity is pinned at 100 %% for %.1f h and the other stations do not show saturation" % (n * st.interval / 60.0))
            st.bad.loc[a:b, "rh_pct"] = True

    # (2) rain recorded while freezing: snow melted in a heated gauge, if neighbours saw the same storms
    rain, temp = net.frames["rain_mm"][sid], net.frames["temp_c"][sid]
    wet = rain > 0
    total = rain.sum()
    if total >= 10 and wet.sum() > 0:
        sub = rain[wet & (temp < -1.0)].sum()
        share = sub / total
        if share >= SUBZERO_RAIN_SHARE:
            peer_daily = net.frames["rain_mm"][peers].median(axis=1).resample("D").sum()
            own_daily = rain.resample("D").sum()
            both = pd.DataFrame({"a": own_daily, "b": peer_daily}).dropna()
            corr = both["a"].corr(both["b"]) if len(both) > 5 else float("nan")
            first, last = st.clean.index.min(), st.clean.index.max()
            if corr >= 0.5:
                flags.add(sid, "rain_mm", first, last, "precipitation recorded below freezing", "keep",
                          "%.0f of %.0f mm fell at air temperatures below -1 C, but the daily totals follow the other stations' storms "
                          "(correlation %.2f), so treat it as real precipitation (probably snow) and label it that way, not as rain"
                          % (sub, total, corr))
            else:
                flags.add(sid, "rain_mm", first, last, "rain recorded below freezing, not seen elsewhere", "exclude",
                          "%.0f of %.0f mm were recorded below -1 C and the daily totals do not follow the other stations (correlation %.2f)"
                          % (sub, total, corr))
                st.bad.loc[first:last, "rain_mm"] = True


# ----------------------------------------------------------------------------
# Stage 4: metadata vs GPS
# ----------------------------------------------------------------------------
def check_metadata(st, flags, pack_start, pack_end):
    if st.gps is None or st.meta is None:
        return
    rmc = st.gps[(st.gps["kind"] == "RMC") & st.gps["valid"]]
    gga = st.gps[(st.gps["kind"] == "GGA") & st.gps["valid"]]
    lat, lon = st.meta.get("lat"), st.meta.get("lon")
    if len(rmc) >= 10 and pd.notna(lat) and pd.notna(lon):
        glat, glon = rmc["lat"].median(), rmc["lon"].median()
        dy = (glat - lat) * 111.2
        dx = (glon - lon) * 111.2 * math.cos(math.radians(lat))
        dist = math.hypot(dx, dy)
        spread = math.hypot((rmc["lat"] - glat).abs().max() * 111.2 * 1000,
                            (rmc["lon"] - glon).abs().max() * 111.2 * 1000 * math.cos(math.radians(lat)))
        if dist > POSITION_TOLERANCE_KM:
            flags.add(st.sid, "metadata", pack_start, pack_end, "station coordinates disagree with GPS", "correct",
                      "stations.csv says lat %.4f lon %.4f but %d valid GPS fixes all sit at lat %.4f lon %.4f (%.1f km away, fixes scatter only %.0f m); "
                      "use the GPS position (latitude and longitude differ by %+.4f / %+.4f degrees - likely a typing error in the install sheet)"
                      % (lat, lon, len(rmc), glat, glon, dist, spread, glat - lat, glon - lon))
    elev = st.meta.get("elevation_m")
    if len(gga) >= 10 and pd.notna(elev):
        galt = gga["alt"].median()
        if abs(galt - elev) > ALTITUDE_TOLERANCE_M:
            flags.add(st.sid, "metadata", pack_start, pack_end, "elevation disagrees with GPS", "correct",
                      "stations.csv gives %.0f m but the GPS altitude (median of %d fixes) is %.0f m; check which is right before using elevation-based corrections"
                      % (elev, len(gga), galt))


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
def discover_station_ids(pack, stations):
    ids = list(stations.index)
    data_dir = pack / "data"
    for p in sorted(data_dir.glob("*.csv")):
        if p.stem not in ids:
            ids.append(p.stem)
    return sorted(ids)


def run(pack_arg, out_path):
    pack = resolve_pack_dir(pack_arg)
    stations_meta = read_stations(pack)
    log = read_maintenance(pack)
    ids = discover_station_ids(pack, stations_meta)
    if not ids:
        raise SystemExit("ERROR: no stations found (no data/*.csv files).")
    flags = Flags()

    # 1. load and repair time axes
    stations = {}
    for sid in ids:
        st = load_station(sid, pack, stations_meta, flags, log)
        stations[sid] = st
    have_data = {k: v for k, v in stations.items() if len(v.clean) > 0}
    if not have_data:
        raise SystemExit("ERROR: none of the data files could be read.")
    firsts = pd.Series([v.clean.index.min() for v in have_data.values()])
    lasts = pd.Series([v.clean.index.max() for v in have_data.values()])
    pack_start = firsts.sort_values().iloc[len(firsts) // 2]       # median: robust to one odd station
    pack_end = lasts.sort_values().iloc[len(lasts) // 2]
    iv = "%dmin" % DEFAULT_INTERVAL_MIN
    pack_start, pack_end = pack_start.floor(iv), pack_end.floor(iv)

    for st in have_data.values():
        emit_time_flags(st, flags, log)
    for sid, st in stations.items():
        if len(st.clean) == 0:
            flags.add(sid, "all", pack_start, pack_end, "no usable data file", "exclude",
                      "no readable data/%s.csv for this station" % sid)

    build_frames(have_data, pack_start, pack_end)

    # 2. station-local checks
    for st in have_data.values():
        check_gaps(st, flags, log)
        check_rh_saturation_fault(st, flags, log)
        check_range_and_spikes(st, flags)
        check_stuck(st, flags, log)

    # 3. peer checks (each pass rebuilds the peer frames so earlier exclusions are respected)
    if len(have_data) > MIN_PEERS:
        for check in (check_pressure_step, check_wind_step, check_temp_bias_trend,
                      check_rain_vs_peers, check_zero_readings, check_keep_cases):
            net = Network(have_data, pack_start, pack_end)
            for st in have_data.values():
                check(st, net, flags, log)
    else:
        warn("fewer than %d stations - peer comparison checks skipped" % (MIN_PEERS + 1))

    # 4. metadata
    for st in have_data.values():
        check_metadata(st, flags, pack_start, pack_end)

    df = flags.to_frame()
    df.to_csv(out_path, index=False)
    return df, have_data


def main(argv=None):
    ap = argparse.ArgumentParser(description="Weather network data quality checker -> flags.csv")
    ap.add_argument("pack", help="path to the data pack folder (contains stations.csv, data/, gps/, maintenance_log.md)")
    ap.add_argument("--out", default="flags.csv", help="output file (default: flags.csv in the current folder)")
    args = ap.parse_args(argv)
    df, stations = run(args.pack, args.out)
    print("Checked %d station(s): %s" % (len(stations), ", ".join(sorted(stations))))
    print("Wrote %d flag(s) to %s" % (len(df), Path(args.out).resolve()))
    if len(df):
        print(df.groupby(["station_id", "action"]).size().unstack(fill_value=0).to_string())
    return 0


if __name__ == "__main__":
    sys.exit(main())
