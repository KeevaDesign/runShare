#!/usr/bin/env python3
"""Export running activities from Garmin for one year: date and GPS track per run.

Usage: python export_runs.py --year 2026   (defaults to this year)

Output (in ./garmin-runs-<year>/):
  runs_<year>.csv              one row per run: id, date, start time, name, distance, duration
  gps/<id>.gpx               GPS track for each run (GPX, opens in most mapping apps)
  gps/<id>_points.csv        the same track as rows: time, latitude, longitude, altitude
  original/<id>.zip          Garmin's original download for each run

Key: ~/.config/garmin/connect-personal-api-key (or GARMIN_PERSONAL_API_KEY).
"""

from __future__ import annotations

import argparse
import csv
import io
import sys
import time
import zipfile
from datetime import date
from pathlib import Path
from xml.sax.saxutils import escape

from fitparse import FitFile
from garmin_personal_api import (
    GarminPersonalApiClient,
    HttpError,
    PersonalApiAuthenticator,
    resolve_api_key,
)

YEAR = date.today().year
START = f"{YEAR}-01-01"
END = f"{YEAR}-12-31"
OUT = Path(f"garmin-runs-{YEAR}")
PAUSE = 0.5  # seconds between requests, to stay under Garmin's rate limit
SEMICIRCLE = 180.0 / 2**31


def call(fn, *args, retries: int = 5, **kwargs):
    """Call a client method, backing off on rate limits and server errors."""
    for attempt in range(1, retries + 1):
        time.sleep(PAUSE)
        try:
            return fn(*args, **kwargs)
        except HttpError as exc:
            if exc.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                wait = 2**attempt
                print(f"  HTTP {exc.status_code}, retrying in {wait}s", file=sys.stderr)
                time.sleep(wait)
                continue
            raise
    return None


def list_running(client: GarminPersonalApiClient) -> list[dict]:
    runs: list[dict] = []
    offset = 0
    while True:
        page = call(
            client.search_activities,
            start=offset,
            limit=100,
            start_date=START,
            end_date=END,
            activity_type="running",
        )
        if not page:
            break
        runs.extend(page)
        offset += len(page)
        if len(page) < 100:
            break
    # Keep only runs that actually started in the target year.
    return [r for r in runs if str(r.get("startTimeLocal", "")).startswith(str(YEAR))]


def fit_gps_points(fit_bytes: bytes) -> list[tuple]:
    """Return (time, lat, lon, altitude) for each FIT record that has a GPS position."""
    points = []
    fit = FitFile(io.BytesIO(fit_bytes))
    for msg in fit.get_messages("record"):
        vals = {f.name: f.value for f in msg}
        lat, lon = vals.get("position_lat"), vals.get("position_long")
        if lat is None or lon is None:
            continue
        points.append((
            vals.get("timestamp"),
            lat * SEMICIRCLE,
            lon * SEMICIRCLE,
            vals.get("enhanced_altitude", vals.get("altitude")),
        ))
    return points


def extract_fit(zip_bytes: bytes) -> bytes | None:
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        for name in zf.namelist():
            if name.lower().endswith(".fit"):
                return zf.read(name)
    return None


def write_gpx(path: Path, run_id, name: str, points: list[tuple]) -> None:
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<gpx version="1.1" creator="export_runs" xmlns="http://www.topografix.com/GPX/1/1">',
        f"<trk><name>{escape(str(name or run_id))}</name><trkseg>",
    ]
    for t, lat, lon, alt in points:
        ele = f"<ele>{alt}</ele>" if alt is not None else ""
        time_tag = f"<time>{t.isoformat()}</time>" if t is not None else ""
        lines.append(f'<trkpt lat="{lat:.7f}" lon="{lon:.7f}">{ele}{time_tag}</trkpt>')
    lines.append("</trkseg></trk></gpx>")
    path.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    global YEAR, START, END, OUT
    parser = argparse.ArgumentParser(description="Export one year of Garmin running activities.")
    parser.add_argument("--year", type=int, default=date.today().year, help="year to export (default: this year)")
    args = parser.parse_args()
    YEAR = args.year
    START, END = f"{YEAR}-01-01", f"{YEAR}-12-31"
    OUT = Path(f"garmin-runs-{YEAR}")

    try:
        api_key = resolve_api_key()
    except Exception as exc:
        print(f"No API key found: {exc}", file=sys.stderr)
        return 1

    authenticator = PersonalApiAuthenticator()
    token = authenticator.obtain_token(api_key)
    client = GarminPersonalApiClient(token.access_token)

    OUT.mkdir(exist_ok=True)
    (OUT / "gps").mkdir(exist_ok=True)
    (OUT / "original").mkdir(exist_ok=True)

    runs = list_running(client)
    print(f"Found {len(runs)} running activities in {YEAR}")

    summary_fields = ["activityId", "activityName", "startTimeLocal", "distance", "duration"]
    with (OUT / f"runs_{YEAR}.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["activityId", "date", "startTimeLocal", "name", "distanceM",
                         "durationS", "gpsPoints", "note"])
        for i, run in enumerate(runs, 1):
            run_id = run.get("activityId")
            start_local = str(run.get("startTimeLocal", ""))
            name = run.get("activityName", "")
            print(f"[{i}/{len(runs)}] {run_id} {start_local}")

            note, n_points = "", 0
            try:
                zip_bytes = call(client.download_activity, run_id)
                if zip_bytes:
                    (OUT / "original" / f"{run_id}.zip").write_bytes(zip_bytes)
                    fit_bytes = extract_fit(zip_bytes)
                    if fit_bytes is None:
                        note = "no FIT file in download"
                    else:
                        points = fit_gps_points(fit_bytes)
                        n_points = len(points)
                        if points:
                            write_gpx(OUT / "gps" / f"{run_id}.gpx", run_id, name, points)
                            with (OUT / "gps" / f"{run_id}_points.csv").open(
                                    "w", newline="", encoding="utf-8") as pf:
                                pw = csv.writer(pf)
                                pw.writerow(["time", "latitude", "longitude", "altitude"])
                                for t, lat, lon, alt in points:
                                    pw.writerow([t.isoformat() if t else "", f"{lat:.7f}",
                                                 f"{lon:.7f}", alt if alt is not None else ""])
                        else:
                            note = "no GPS data (indoor or treadmill)"
                else:
                    note = "empty download"
            except Exception as exc:  # keep going if one run fails
                note = f"error: {exc!r}"
                print(f"  {note}", file=sys.stderr)

            writer.writerow([run_id, start_local[:10], start_local, name,
                             run.get("distance", ""), run.get("duration", ""),
                             n_points, note])
            f.flush()

    print(f"\nDone. Output in {OUT.resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
