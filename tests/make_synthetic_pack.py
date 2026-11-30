"""Builds a small synthetic data pack (same format as the real one) with KNOWN faults.
Different station ids, dates and coordinates from the real pack, so nothing in checker.py can rely on them.
Usage: python make_synthetic_pack.py <output_folder>
"""
import sys
from pathlib import Path
import numpy as np
import pandas as pd

rng = np.random.default_rng(7)
START, DAYS = pd.Timestamp("2024-10-05 00:00"), 14
IDX = pd.date_range(START + pd.Timedelta(minutes=10), periods=DAYS * 144, freq="10min")  # interval ends
STATIONS = {  # id: (lat, lon, elevation)
    "T1": (46.50, 8.20, 1200), "T2": (46.80, 8.50, 1500), "T3": (47.00, 9.00, 900),
    "T4": (46.20, 7.90, 1800), "T5": (46.60, 8.80, 1100), "T6": (46.90, 8.10, 1350),
}


def solar_curve(ts, lon):
    t = ts - pd.Timedelta(minutes=5)
    h = (t.hour + t.minute / 60 + lon / 15) % 24
    return np.clip(np.sin((h - 6) / 12 * np.pi), 0, None)


def nmea(body):
    x = 0
    for ch in body:
        x ^= ord(ch)
    return "$%s*%02X" % (body, x)


def dm(v, hemi_pos, hemi_neg, width):
    hemi = hemi_pos if v >= 0 else hemi_neg
    v = abs(v)
    d = int(v)
    return ("%0*d%07.4f" % (width, d, (v - d) * 60)), hemi


def make(out):
    out = Path(out)
    (out / "data").mkdir(parents=True, exist_ok=True)
    (out / "gps").mkdir(exist_ok=True)
    day = np.arange(len(IDX)) / 144.0
    regional_p = 1.0 * np.sin(day / 3.0) * 4 + rng.normal(0, .2, len(IDX)).cumsum() * .05
    regional_wind = 8 + 4 * np.sin(day * 1.3) + rng.normal(0, 1, len(IDX))
    regional_wind = np.clip(regional_wind, 0.5, None)
    rain_event = (np.abs(day - 6.4) < 0.3) * 0.8  # same storm for all
    rows = []
    for sid, (lat, lon, elev) in STATIONS.items():
        sun = solar_curve(IDX, lon)
        p0 = 1013.25 * (1 - 2.25577e-5 * elev) ** 5.25588
        df = pd.DataFrame({
            "timestamp_utc": IDX,
            "temp_c": 8 + 7 * (sun - .4) + rng.normal(0, .3, len(IDX)) + np.sin(day) * 2,
            "rh_pct": np.clip(70 - 30 * sun + rng.normal(0, 3, len(IDX)), 20, 97),
            "pressure_hpa": p0 + regional_p + rng.normal(0, .1, len(IDX)),
            "wind_kmh": np.clip(regional_wind * (0.9 + 0.2 * rng.random()) + rng.normal(0, 1, len(IDX)), 0, None),
            "wind_dir_deg": (rng.normal(250, 20, len(IDX)) % 360).round(),
            "rain_mm": np.where(rng.random(len(IDX)) < rain_event, 0.2, 0.0),
            "ghi_wm2": (850 * sun * (0.9 + 0.1 * rng.random(len(IDX)))).round(),
        })
        df["temp_c"] = df.temp_c.round(1); df["rh_pct"] = df.rh_pct.round(); df["pressure_hpa"] = df.pressure_hpa.round(1)
        df["wind_kmh"] = df.wind_kmh.round(1)
        rows.append((sid, df))
    data = dict(rows)

    # ---- injected faults (the test checks these are found) ----
    d = data["T2"]; m = (d.timestamp_utc >= "2024-10-09 03:00") & (d.timestamp_utc <= "2024-10-10 03:00")
    d.loc[m, "temp_c"] = 3.3                                              # stuck temperature (24 h)
    d = data["T4"]; m = d.timestamp_utc >= "2024-10-08 12:00"
    d.loc[m, "pressure_hpa"] += 5.0                                       # pressure step +5 hPa
    d = data["T5"]; m = (d.timestamp_utc >= "2024-10-07 00:00") & (d.timestamp_utc < "2024-10-07 09:00")
    data["T5"] = d[~m].reset_index(drop=True)                             # 9 h gap
    d = data["T6"]; m = (d.timestamp_utc >= "2024-10-06 12:00") & (d.timestamp_utc <= "2024-10-07 12:00")
    d.loc[m, "rh_pct"] = np.linspace(100, 104, m.sum()).round()           # humidity > 100
    d = data["T1"]; d.loc[d.index[300], "temp_c"] = 85.0                  # sentinel spike
    # T3: logger clock set 3 h behind from 2024-10-10 06:00 on (timestamps jump back)
    d = data["T3"]; k = d.index[d.timestamp_utc >= "2024-10-10 06:00"][0]
    d.loc[k:, "timestamp_utc"] = d.loc[k:, "timestamp_utc"] - pd.Timedelta(hours=3)
    # T1: duplicated day appended at end
    d = data["T1"]; dup = d[(d.timestamp_utc >= "2024-10-08 00:00") & (d.timestamp_utc < "2024-10-09 00:00")]
    data["T1"] = pd.concat([d, dup]).reset_index(drop=True)

    for sid, df in data.items():
        df = df.copy()
        df["timestamp_utc"] = pd.to_datetime(df["timestamp_utc"]).dt.strftime("%Y-%m-%d %H:%M")
        df.to_csv(out / "data" / (sid + ".csv"), index=False)

    # GPS files: hourly RMC with logger timestamp = data clock (so T3 shows the 3 h offset)
    for sid, (lat, lon, elev) in STATIONS.items():
        lines = []
        for t in pd.date_range(START, periods=DAYS * 24, freq="h"):
            logger = t
            if sid == "T3" and t >= pd.Timestamp("2024-10-10 06:00"):
                logger = t - pd.Timedelta(hours=3)
            la, ns = dm(lat, "N", "S", 2); lo, ew = dm(lon, "E", "W", 3)
            body = "GPRMC,%s.00,A,%s,%s,%s,%s,0.0,0.0,%s,,,A" % (t.strftime("%H%M%S"), la, ns, lo, ew, t.strftime("%d%m%y"))
            lines.append("%s,%s" % (logger.strftime("%Y-%m-%d %H:%M:%S"), nmea(body)))
            if t.hour % 6 == 0:
                body = "GPGGA,%s.00,%s,%s,%s,%s,1,8,1.2,%.1f,M,-17.0,M,," % (t.strftime("%H%M%S"), la, ns, lo, ew, elev)
                lines.append("%s,%s" % (logger.strftime("%Y-%m-%d %H:%M:%S"), nmea(body)))
        (out / "gps" / (sid + ".nmea")).write_text("\n".join(lines) + "\n")
    # T2 metadata error: stations.csv latitude typo
    meta = ["station_id,name,lat,lon,elevation_m,installed,logger_interval_min"]
    for sid, (lat, lon, elev) in STATIONS.items():
        shown = lat + 0.25 if sid == "T2" else lat
        meta.append("%s,Test %s,%.4f,%.4f,%d,2023-01-01,10" % (sid, sid, shown, lon, elev))
    (out / "stations.csv").write_text("\n".join(meta) + "\n")
    (out / "maintenance_log.md").write_text("# log\n\n2024-10-08  T4  Swapped the barometer board.\n")


if __name__ == "__main__":
    make(sys.argv[1] if len(sys.argv) > 1 else "synthetic_pack")
