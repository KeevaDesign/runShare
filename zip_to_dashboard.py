"""Build dashboard-data.json from a Garmin account data export.

Request the export in Garmin Connect (Account > Export Your Data) and unzip it.
Point this script at the folder that contains DI_CONNECT, for example:

    .venv/bin/python zip_to_dashboard.py --export-dir path/to/unzipped_export

It includes every year in the export (add --year 2026 to limit it). It writes garmin-runs-<latest year>/dashboard-data.json, the same file make_dashboard.py
writes, so the hosted page accepts it. No Garmin key is needed for this step.
"""

from __future__ import annotations

import argparse
import bisect
import io
import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from fitparse import FitFile

import make_dashboard as md

RUN_TYPES = {"running", "treadmill_running"}
MATCH_SECONDS = 60  # a summary and its FIT file start within a minute of each other


def find_one(root: Path, pattern: str) -> Path:
    hits = sorted(root.rglob(pattern))
    if not hits:
        raise SystemExit(f"Could not find '{pattern}' under {root}. Unzip the Garmin export first.")
    return hits[0]


def load_summaries(fitness_dir: Path) -> list[dict]:
    items = []
    for path in sorted(fitness_dir.glob("*_summarizedActivities.json")):
        for wrapper in json.loads(path.read_text(encoding="utf-8")):
            items.extend(wrapper.get("summarizedActivitiesExport", []))
    return items


def local_time(ms: float) -> datetime:
    # Garmin's startTimeLocal is epoch milliseconds shifted to local wall-clock time.
    return datetime.fromtimestamp(ms / 1000, timezone.utc)


def index_fit_files(uploads_dir: Path) -> list[tuple[int, Path, str]]:
    """(start epoch seconds in UTC, zip path, member name) for every running FIT file."""
    index = []
    for zip_path in sorted(uploads_dir.glob("*.zip")):
        with zipfile.ZipFile(zip_path) as z:
            for name in z.namelist():
                if not name.lower().endswith(".fit"):
                    continue
                for msg in FitFile(io.BytesIO(z.read(name))).get_messages("session"):
                    v = {f.name: f.value for f in msg}
                    start = v.get("start_time")
                    if start is not None and str(v.get("sport")) == "running":
                        index.append((int(start.replace(tzinfo=timezone.utc).timestamp()), zip_path, name))
                    break
    index.sort()
    return index


def fit_route(data: bytes) -> list[tuple[float, float, float | None]]:
    pts = []
    for msg in FitFile(io.BytesIO(data)).get_messages("record"):
        v = {f.name: f.value for f in msg}
        lat, lon = v.get("position_lat"), v.get("position_long")
        if lat is None or lon is None:
            continue
        pts.append((lat * (180 / 2**31), lon * (180 / 2**31), v.get("enhanced_altitude", v.get("altitude"))))
    return pts


def main() -> None:
    parser = argparse.ArgumentParser(description="Build dashboard-data.json from a Garmin data export.")
    parser.add_argument("--year", type=int, help="only this year (default: every year in the export)")
    parser.add_argument("--export-dir", type=Path, required=True, help="the unzipped Garmin export folder")
    parser.add_argument("--out", type=Path, help="output file (default: garmin-runs-<year>/dashboard-data.json)")
    args = parser.parse_args()

    fitness_dir = find_one(args.export_dir, "DI-Connect-Fitness")
    uploads_dir = find_one(args.export_dir, "DI-Connect-Uploaded-Files")

    summaries = [
        s for s in load_summaries(fitness_dir)
        if s.get("activityType") in RUN_TYPES
        and (args.year is None or local_time(s["startTimeLocal"]).year == args.year)
    ]
    if not summaries:
        raise SystemExit("No running activities found for that year.")
    print(f"{len(summaries)} running activities")

    fit_index = index_fit_files(uploads_dir)
    starts = [entry[0] for entry in fit_index]
    print(f"{len(fit_index)} running FIT files indexed")

    runs, no_fit = [], 0
    for s in summaries:
        when = local_time(s["startTimeLocal"])
        utc_start = s["beginTimestamp"] // 1000
        track, series = [], None

        k = bisect.bisect_left(starts, utc_start)
        candidates = [i for i in (k - 1, k) if 0 <= i < len(fit_index)]
        best = min(candidates, key=lambda i: abs(starts[i] - utc_start), default=None)
        if best is not None and abs(starts[best] - utc_start) <= MATCH_SECONDS:
            _, zip_path, name = fit_index[best]
            with zipfile.ZipFile(zip_path) as z:
                data = z.read(name)
            track = fit_route(data)
            series = md.series_from_fit(data)
        else:
            no_fit += 1

        runs.append({
            "id": str(s["activityId"]),
            "date": when.strftime("%Y-%m-%d"),
            "start": when.strftime("%Y-%m-%d %H:%M:%S"),
            "name": s.get("name") or "",
            "km": round(float(s["distance"]) / 100000, 3),     # Garmin stores centimetres
            "seconds": round(float(s["duration"]) / 1000),       # and milliseconds
            "gain": round(md.elevation_gain(track)) if track else 0,
            "route": md.downsample(track) if track else [],
            "series": series,
        })

    runs.sort(key=lambda r: r["start"], reverse=True)
    latest = int(runs[0]["date"][:4])
    earliest = min(int(r["date"][:4]) for r in runs)
    years = list(range(latest, earliest - 1, -1))   # every year in between, so gaps show as disabled
    out = args.out or Path(f"garmin-runs-{latest}") / "dashboard-data.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"year": latest, "years": years, "runs": runs}, ensure_ascii=False),
                   encoding="utf-8")

    total_km = sum(r["km"] for r in runs)
    by_year = {y: sum(1 for r in runs if r["date"].startswith(str(y))) for y in years}
    print(f"Wrote {out.resolve()}")
    print(f"  runs: {len(runs)}, total: {total_km:.1f} km, by year: {by_year}")
    print(f"  without a matching FIT file (no route): {no_fit}")


if __name__ == "__main__":
    main()
