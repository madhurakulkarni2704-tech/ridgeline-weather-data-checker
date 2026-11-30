"""Tests for checker.py. Run from the project root:  python tests/test_checker.py
Uses only the standard library + pandas. Prints PASS/FAIL per test and exits non-zero on failure."""
import os, shutil, subprocess, sys, tempfile
from pathlib import Path
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
CHECKER = ROOT / "checker.py"
COLS = ["station_id", "channel", "start_utc", "end_utc", "issue", "action", "note"]
results = []


def check(name, ok, detail=""):
    results.append(ok)
    print(("PASS  " if ok else "FAIL  ") + name + ("" if ok else "  -> " + detail))


def run(pack, cwd):
    return subprocess.run([sys.executable, str(CHECKER), str(pack)], cwd=cwd, capture_output=True, text=True)


def has(df, sid, channel, action, start, end):
    """A flag exists for station/channel/action overlapping [start, end]."""
    x = df[(df.station_id == sid) & (df.channel == channel) & (df.action == action)]
    return ((x.start_utc <= end) & (x.end_utc >= start)).any()


def format_ok(df):
    import re
    pat = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")
    return df.start_utc.map(lambda s: bool(pat.match(s))).all() and df.end_utc.map(lambda s: bool(pat.match(s))).all()


tmp = Path(tempfile.mkdtemp())
try:
    # ---- synthetic pack ----
    pack = tmp / "pack"; work = tmp / "work"; work.mkdir()
    subprocess.run([sys.executable, str(ROOT / "tests" / "make_synthetic_pack.py"), str(pack)], check=True)
    r = run(pack, work)
    check("synthetic: runs with exit code 0", r.returncode == 0, r.stderr[-300:])
    fp = work / "flags.csv"
    check("synthetic: flags.csv written in the folder the command was run from", fp.exists())
    df = pd.read_csv(fp, dtype=str, keep_default_na=False)
    check("synthetic: exact column names and order", list(df.columns) == COLS, str(list(df.columns)))
    check("synthetic: actions only exclude/correct/keep", set(df.action) <= {"exclude", "correct", "keep"})
    check("synthetic: timestamps are YYYY-MM-DD HH:MM", format_ok(df))
    check("synthetic: no empty notes", (df.note.str.len() > 10).all())
    check("synthetic: all 6 stations processed (stdout lists them)", all(("T%d" % i) in r.stdout for i in range(1, 7)))
    check("synthetic: no flags with start after end", (df.start_utc <= df.end_utc).all())
    check("synthetic: stuck temperature found (T2)", has(df, "T2", "temp_c", "exclude", "2024-10-09 06:00", "2024-10-10 00:00"))
    check("synthetic: pressure step found and corrected (T4)", has(df, "T4", "pressure_hpa", "correct", "2024-10-08 12:00", "2024-10-19 00:00"))
    check("synthetic: 9 h gap found (T5)", has(df, "T5", "all", "exclude", "2024-10-07 00:00", "2024-10-07 09:00"))
    check("synthetic: humidity > 100 found (T6)", has(df, "T6", "rh_pct", "exclude", "2024-10-06 12:00", "2024-10-07 12:00"))
    check("synthetic: sentinel 85 C spike found (T1)", df[(df.station_id == "T1") & (df.channel == "temp_c") & (df.action == "exclude")].shape[0] >= 1)
    check("synthetic: clock offset found and corrected (T3)", has(df, "T3", "all", "correct", "2024-10-10 06:00", "2024-10-18 00:00"))
    check("synthetic: duplicated day found (T1)", has(df, "T1", "all", "correct", "2024-10-08 00:00", "2024-10-08 23:50"))
    check("synthetic: coordinate typo found (T2)", ((df.station_id == "T2") & (df.channel == "metadata")).any())
    check("synthetic: healthy station T6 has no flag outside its injected humidity fault",
          df[(df.station_id == "T6") & (df.channel != "rh_pct")].empty,
          df[(df.station_id == "T6")].to_string())
    check("synthetic: no duplicate rows", not df.duplicated(subset=["station_id", "channel", "start_utc", "end_utc", "issue"]).any())
    check("synthetic: no real-pack dates leaked into output", not df.start_utc.str.startswith("2025").any())

    # ---- malformed / missing inputs ----
    def variant(name, mutate, expect_ok=True, expect_text=None):
        p = tmp / name; shutil.copytree(pack, p); mutate(p)
        w = tmp / ("w_" + name); w.mkdir()
        r = run(p, w)
        ok = (r.returncode == 0) if expect_ok else (r.returncode != 0)
        if expect_text:
            ok = ok and expect_text in (r.stderr + r.stdout)
        check("malformed: " + name, ok, r.stderr[-300:])
        return w, r

    variant("missing_gps_folder", lambda p: shutil.rmtree(p / "gps"))
    w, _ = variant("missing_stations_csv", lambda p: (p / "stations.csv").unlink())
    check("malformed: missing stations.csv still gives flags.csv", (w / "flags.csv").exists())
    variant("missing_maintenance_log", lambda p: (p / "maintenance_log.md").unlink())
    variant("missing_one_station_file", lambda p: (p / "data" / "T3.csv").unlink())
    variant("empty_station_file", lambda p: (p / "data" / "T3.csv").write_text(""))
    variant("garbage_station_file", lambda p: (p / "data" / "T3.csv").write_text("hello\n1,2,3\n"))
    variant("garbage_gps_file", lambda p: (p / "gps" / "T3.nmea").write_text("not nmea\n,,\n$GPRMC,broken\n"))
    variant("bad_timestamps_rows",
            lambda p: (p / "data" / "T3.csv").write_text(
                (p / "data" / "T3.csv").read_text().replace("2024-10-07 12:00", "yesterday noon")))
    variant("non_numeric_values",
            lambda p: (p / "data" / "T3.csv").write_text(
                (p / "data" / "T3.csv").read_text().replace(",8.", ",ERR.", 5)))
    variant("nonexistent_folder_exits_cleanly", lambda p: None, expect_ok=True)  # replaced below
    r = run(tmp / "does_not_exist", tmp)
    check("malformed: non-existent folder -> clear error, non-zero exit, no traceback",
          r.returncode != 0 and "Traceback" not in r.stderr and "ERROR" in r.stderr, r.stderr[-300:])
    r = run(tmp, tmp)
    check("malformed: folder without data/ -> clear error", r.returncode != 0 and "ERROR" in r.stderr and "Traceback" not in r.stderr)

    # ---- real pack, if available ----
    real = os.environ.get("RIDGELINE_PACK")
    if real and Path(real).exists():
        w = tmp / "w_real"; w.mkdir(); r = run(real, w)
        d2 = pd.read_csv(w / "flags.csv", dtype=str, keep_default_na=False)
        check("real pack: runs", r.returncode == 0, r.stderr[-300:])
        check("real pack: columns exact", list(d2.columns) == COLS)
        check("real pack: all 8 stations processed", all(("S0%d" % i) in r.stdout for i in range(1, 9)))
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print("\n%d/%d checks passed" % (sum(results), len(results)))
sys.exit(0 if all(results) else 1)
