#!/usr/bin/env python3
"""Build a local dashboard (dashboard.html) from one year of run export.

Usage: python make_dashboard.py --year 2026   (defaults to this year)

Reads garmin-runs-<year>/runs_<year>.csv and gps/*.gpx and writes one
self-contained HTML file with the data embedded. Open it in a browser.
Nothing is uploaded anywhere.
"""

from __future__ import annotations

import csv
import json
import re
import argparse
import bisect
import io
import xml.etree.ElementTree as ET
import zipfile
from datetime import date
from pathlib import Path

from fitparse import FitFile

SERIES_SAMPLES = 160

# Lucide icons (ISC licence, see icons/lucide/LICENSE). Each icon is read from its SVG file.
ICON_DIR = Path(__file__).resolve().parent / "icons" / "lucide"
SVG_NS = "{http://www.w3.org/2000/svg}"

def _shape_d(tag: str, a: dict) -> str | None:
    f = lambda k, d=0.0: float(a.get(k, d))
    if tag == "path":
        return a.get("d")
    if tag == "circle":
        cx, cy, r = f("cx"), f("cy"), f("r")
        return f"M{cx - r} {cy}a{r} {r} 0 1 0 {2 * r} 0a{r} {r} 0 1 0 {-2 * r} 0"
    if tag == "line":
        return f"M{f('x1')} {f('y1')}L{f('x2')} {f('y2')}"
    if tag in ("polyline", "polygon"):
        pts = a.get("points", "").split()
        return "M" + " L".join(pts) + (" Z" if tag == "polygon" else "")
    if tag == "rect":
        x, y, w, h = f("x"), f("y"), f("width"), f("height")
        r = f("rx", f("ry", 0.0))
        if r <= 0:
            return f"M{x} {y}H{x + w}V{y + h}H{x}Z"
        return (f"M{x + r} {y}H{x + w - r}A{r} {r} 0 0 1 {x + w} {y + r}V{y + h - r}"
                f"A{r} {r} 0 0 1 {x + w - r} {y + h}H{x + r}A{r} {r} 0 0 1 {x} {y + h - r}"
                f"V{y + r}A{r} {r} 0 0 1 {x + r} {y}Z")
    return None

def lucide(name: str):
    """Return (inner SVG markup, list of path data for the canvas) for one Lucide icon."""
    root = ET.parse(ICON_DIR / f"{name}.svg").getroot()
    inner, shapes = [], []
    for el in root:
        tag = el.tag.replace(SVG_NS, "")
        attrs = {k: v for k, v in el.attrib.items() if k != "class"}
        inner.append("<%s %s/>" % (tag, " ".join(f'{k}="{v}"' for k, v in attrs.items())))
        d = _shape_d(tag, attrs)
        if d:
            shapes.append(d)
    return "".join(inner), shapes

def icon_svg(name: str, cls: str = "") -> str:
    inner, _ = lucide(name)
    return (f'<svg class="li {cls}" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            f'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{inner}</svg>')

CANVAS_ICONS = ["flag-triangle-right", "person-running", "timer"]

YEAR = date.today().year
EXPORT = Path(f"garmin-runs-{YEAR}")
MAX_POINTS = 300  # downsample each drawn route to this many points
GPX_NS = "{http://www.topografix.com/GPX/1/1}"


def read_track(gpx_path: Path) -> list[tuple[float, float, float | None]]:
    root = ET.parse(gpx_path).getroot()
    pts = []
    for p in root.iter(GPX_NS + "trkpt"):
        ele = p.find(GPX_NS + "ele")
        pts.append((float(p.get("lat")), float(p.get("lon")),
                    float(ele.text) if ele is not None else None))
    return pts


def elevation_gain(pts: list[tuple[float, float, float | None]]) -> float:
    """Sum of rises in altitude, after a 5-point moving average to damp GPS noise."""
    eles = [e for _, _, e in pts if e is not None]
    if len(eles) < 5:
        return 0.0
    smooth = []
    for i in range(len(eles)):
        window = eles[max(0, i - 2):i + 3]
        smooth.append(sum(window) / len(window))
    return sum(max(0.0, b - a) for a, b in zip(smooth, smooth[1:]))


def downsample(pts: list[tuple[float, float, float | None]]) -> list[list[float]]:
    if len(pts) > MAX_POINTS:
        step = len(pts) / MAX_POINTS
        pts = [pts[int(i * step)] for i in range(MAX_POINTS)] + [pts[-1]]
    return [[round(lat, 5), round(lon, 5)] for lat, lon, _ in pts]


def read_series(run_id: str):
    """Altitude, heart rate and pace along the run, resampled evenly by distance."""
    zp = EXPORT / "original" / f"{run_id}.zip"
    if not zp.exists():
        return None
    with zipfile.ZipFile(zp) as z:
        name = next((n for n in z.namelist() if n.lower().endswith(".fit")), None)
        if name is None:
            return None
        data = z.read(name)
    return series_from_fit(data)


def series_from_fit(data: bytes):
    """Same as read_series, for FIT bytes already read from a zip."""
    recs = []  # (distance m, time s, altitude, heart rate)
    for msg in FitFile(io.BytesIO(data)).get_messages("record"):
        v = {f.name: f.value for f in msg}
        d, t = v.get("distance"), v.get("timestamp")
        if d is None or t is None:
            continue
        recs.append((float(d), t.timestamp(), v.get("enhanced_altitude", v.get("altitude")), v.get("heart_rate")))
    if len(recs) < 2:
        return None
    recs.sort(key=lambda r: r[0])
    dists = [r[0] for r in recs]
    total = dists[-1]
    if total <= 0:
        return None
    n = SERIES_SAMPLES
    targets = [total * i / (n - 1) for i in range(n)]
    idx = [min(bisect.bisect_left(dists, t), len(recs) - 1) for t in targets]

    def smooth(vals):
        out = []
        for i in range(len(vals)):
            near = [v for v in vals[max(0, i - 1):i + 2] if v is not None]
            out.append(sum(near) / len(near) if near else None)
        return out

    alt = smooth([recs[i][2] for i in idx])
    hr = [int(recs[i][3]) if recs[i][3] is not None else None for i in idx]
    times = [recs[i][1] for i in idx]
    W = 5  # pace over +/- 5 samples, so 1-second GPS timing does not make it jump
    pace = []
    for i in range(n):
        a, b = max(0, i - W), min(n - 1, i + W)
        dd, dt = targets[b] - targets[a], times[b] - times[a]
        if dd <= 0 or dt <= 0:
            pace.append(None)
            continue
        sec_per_km = dt / dd * 1000
        pace.append(round(sec_per_km) if 150 <= sec_per_km <= 720 else None)
    return {
        "km": [round(t / 1000, 3) for t in targets],
        "alt": [round(a, 1) if a is not None else None for a in smooth(alt)],
        "hr": hr,
        "pace": pace,
    }


def load_runs() -> list[dict]:
    runs = []
    with (EXPORT / f"runs_{YEAR}.csv").open(encoding="utf-8") as f:
        for row in csv.DictReader(f):
            run_id = row["activityId"]
            gpx = EXPORT / "gps" / f"{run_id}.gpx"
            track = read_track(gpx) if gpx.exists() else []
            runs.append({
                "id": run_id,
                "date": row["date"],              # local date, YYYY-MM-DD
                "start": row["startTimeLocal"],   # local start time
                "name": row["name"],
                "km": round(float(row["distanceM"] or 0) / 1000, 3),
                "seconds": round(float(row["durationS"] or 0)),
                "gain": round(elevation_gain(track)),
                "route": downsample(track) if track else [],
                "series": read_series(run_id),
            })
    runs.sort(key=lambda r: r["start"], reverse=True)
    return runs


HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__YEAR__ in Running</title>
<style>
  :root {
    --lime: #c8f03c;
    --card: #0d0d0d;
    --line: #2a2a2a;
    --muted: #8a8a8a;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: #000; color: #fff;
    font-family: -apple-system, BlinkMacSystemFont, "Helvetica Neue", Arial, sans-serif;
  }
  .wrap { max-width: 760px; margin: 0 auto; padding: 28px 16px 60px; }
  h1 { font-size: 34px; margin: 8px 4px 22px; letter-spacing: .5px; font-weight: 800; }
  .card {
    background: var(--card); border: 1.5px solid var(--line);
    border-radius: 24px; padding: 20px; margin-bottom: 16px;
  }
  .hero {
    border-color: #7d8f2c; cursor: pointer;
    background: linear-gradient(120deg, #2c3614 0%, #3f4d18 55%, #1a2108 100%);
    box-shadow: 0 0 40px rgba(200,240,60,.12);
  }
  .hero:hover { border-color: var(--lime); }
  .label { font-size: 22px; font-weight: 800; letter-spacing: .3px; }
  .muted { color: var(--muted); }
  .mono { font-family: ui-monospace, "SF Mono", Menlo, monospace; font-weight: 700; }
  .big { font-size: 52px; line-height: 1; }
  .unit { font-size: 18px; color: var(--lime); font-weight: 800; margin-left: 6px; }
  .hero-row { display: flex; justify-content: space-between; align-items: flex-end; margin-top: 26px; }
  .hero-year { font-size: 64px; font-weight: 900; color: var(--lime); letter-spacing: -1px; }
  .head { display: flex; align-items: center; gap: 14px; }
  .icon {
    width: 62px; height: 62px; border-radius: 16px; background: #1f2a0b;
    display: flex; align-items: center; justify-content: center; flex: none;
    color: var(--lime); font-size: 26px; font-weight: 800;
  }
  .sub { font-size: 17px; color: var(--muted); margin-top: 4px; }
  .routes { display: grid; grid-template-columns: repeat(auto-fill, minmax(120px, 1fr)); gap: 10px; margin-top: 18px; }
  .thumb {
    background: #111; border: 1.5px solid #222; border-radius: 14px; padding: 8px; cursor: pointer;
  }
  .thumb.on { border-color: var(--lime); }
  .thumb svg { width: 100%; height: 90px; display: block; }
  .thumb .d { font-size: 12px; color: var(--muted); margin-top: 4px; }
  .thumb .k { font-size: 13px; font-weight: 700; }
  .recap-preview {
    background: #0a0a0a; border: 1.5px solid #222; border-radius: 16px;
    margin-top: 18px; padding: 10px; height: 220px;
  }
  .recap-preview svg { width: 100%; height: 100%; }
  .recap-stats { display: flex; gap: 22px; margin-top: 12px; flex-wrap: wrap; }
  .tools { display: flex; gap: 10px; margin-top: 14px; flex-wrap: wrap; }
  .pill {
    background: #151515; border: 1.5px solid #333; color: #ddd; border-radius: 999px;
    padding: 8px 14px; font-size: 14px; cursor: pointer;
  }
  .pill:hover { border-color: var(--lime); color: #fff; }
  .pill.on { border-color: var(--lime); color: var(--lime); }
  .pill:disabled { opacity: .35; cursor: default; border-color: #333; }
  .latest { display: flex; gap: 16px; align-items: center; }
  .latest .thumbbox {
    width: 120px; height: 120px; flex: none; background: #111;
    border: 1.5px solid #222; border-radius: 18px; padding: 10px;
  }
  .latest .thumbbox svg { width: 100%; height: 100%; }
  .grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
  .grid2 .card { margin-bottom: 0; }
  .stat .big { font-size: 46px; }
  .stat .foot { display: flex; justify-content: space-between; align-items: center; margin-top: 22px; color: var(--muted); font-size: 16px; }
  .ico { width: 48px; height: 48px; border-radius: 14px; background: #1f2a0b; color: var(--lime);
    display: flex; align-items: center; justify-content: center; font-size: 22px; }
  .stathead { display: flex; align-items: center; gap: 12px; }
  .empty { color: var(--muted); padding: 20px 0; }

  /* Year-in-sport selection sheet */
  .overlay {
    position: fixed; inset: 0; background: rgba(0,0,0,.6); display: none;
    align-items: flex-end; justify-content: center; z-index: 10;
  }
  .overlay.open { display: flex; }
  .sheet {
    background: #0b0b0b; border: 1.5px solid #2a2a2a; border-radius: 30px 30px 0 0;
    width: 100%; max-width: 760px; max-height: 88vh; overflow: auto; padding: 14px 20px 22px;
  }
  .grab { width: 70px; height: 5px; border-radius: 3px; background: #444; margin: 0 auto 18px; }
  .sheet-head { display: flex; justify-content: space-between; align-items: flex-start; }
  .sheet-title { font-size: 26px; font-weight: 900; letter-spacing: 1px; }
  .close {
    width: 52px; height: 52px; border-radius: 50%; background: #1a1a1a; border: none;
    color: #ddd; font-size: 22px; cursor: pointer; flex: none;
  }
  .years { display: flex; gap: 10px; overflow-x: auto; margin: 22px 0 18px; padding-bottom: 4px; }
  .year {
    flex: none; background: #141414; border: 1.5px solid #222; color: #777;
    border-radius: 16px; padding: 14px 20px; font-family: ui-monospace, Menlo, monospace;
    font-weight: 700; font-size: 17px;
  }
  .year.active { color: var(--lime); border-color: #3d4a1a; background: #1a2108; }
  .year:disabled { opacity: .4; cursor: default; }
  .sport {
    display: flex; align-items: center; gap: 16px; background: #141f08;
    border: 1.5px solid var(--lime); border-radius: 24px; padding: 16px 18px; cursor: pointer;
  }
  .sport.off { background: #111; border-color: #2a2a2a; }
  .sport .ico { width: 56px; height: 56px; }
  .sport .name { font-size: 20px; font-weight: 700; }
  .sport .sum { margin-left: auto; font-family: ui-monospace, Menlo, monospace; font-weight: 700; color: var(--lime); font-size: 20px; }
  .check {
    width: 46px; height: 46px; border-radius: 50%; background: var(--lime); color: #000;
    display: flex; align-items: center; justify-content: center; font-size: 22px; font-weight: 800;
  }
  .sport.off .check { background: #222; color: #555; }
  .sheet-foot { display: flex; gap: 12px; margin-top: 22px; align-items: stretch; }
  .count-box {
    background: #151515; border-radius: 18px; padding: 12px 16px; min-width: 150px;
    font-family: ui-monospace, Menlo, monospace; cursor: pointer; border: none; color: #fff; text-align: left;
  }
  .count-box .n { font-size: 20px; font-weight: 700; }
  .count-box .n span { color: #777; }
  .count-box .t { color: var(--lime); font-size: 14px; font-weight: 800; margin-top: 4px; letter-spacing: .5px; }
  .go {
    flex: 1; background: var(--lime); color: #000; border: none; border-radius: 18px;
    font-size: 19px; font-weight: 900; letter-spacing: .5px; cursor: pointer; padding: 18px;
  }
  .go:disabled { opacity: .35; cursor: default; }

  /* Preview / video screen */
  #preview { align-items: stretch; background: #000; }
  #preview.open { display: flex; }
  .pv {
    width: 100%; max-width: 760px; margin: 0 auto; padding: 14px 16px 24px;
    display: flex; flex-direction: column; gap: 14px; overflow: auto;
  }
  .pv-top { display: flex; align-items: center; justify-content: space-between; }
  .pv > * { flex-shrink: 0; }
  .pv canvas {
    width: min(100%, calc(64vh / 2)); height: auto; display: block; margin: 0 auto;
    border-radius: 22px; background: #111;
  }
  .pv-actions { display: flex; gap: 12px; }
  .pv-actions .go { font-size: 17px; }
  .ghost {
    background: #151515; border: 1.5px solid #333; color: #ddd; border-radius: 18px;
    padding: 18px 20px; font-size: 16px; cursor: pointer; font-weight: 700;
  }
  .ghost:disabled { opacity: .35; cursor: default; }
  [hidden] { display: none !important; }
  .icon-btn {
    width: 56px; height: 56px; border-radius: 18px; background: #151515; border: 1.5px solid #333;
    color: #ddd; display: flex; align-items: center; justify-content: center; cursor: pointer; flex: none;
  }
  .icon-btn svg { width: 26px; height: 26px; }
  .icon-btn.on { border-color: var(--lime); color: var(--lime); }
  .panel { background: #0d0d0d; border: 1.5px solid #222; border-radius: 18px; padding: 12px;
    height: 92px; display: flex; align-items: center; justify-content: center; }
  .panel-row { display: flex; gap: 10px; width: 100%; }
  .panel-row .ghost { flex: 1; height: 56px; display: flex; align-items: center; justify-content: center; padding: 0 16px; cursor: pointer; }
  .fopt {
    flex: 1; height: 64px; border-radius: 14px; border: 1.5px solid #2a2a2a; background: #141414;
    color: #ddd; display: flex; flex-direction: column; align-items: center; justify-content: center;
    gap: 2px; cursor: pointer; padding: 0;
  }
  .fopt .aa { font-size: 24px; line-height: 1; }
  .fopt .nm { font-size: 12px; color: #999; }
  .fopt.on { border-color: var(--lime); color: #fff; }
  .swatches { display: flex; gap: 8px; justify-content: center; flex-wrap: wrap; padding: 2px; }
  .sw {
    flex: none; width: 64px; height: 36px; border-radius: 12px; border: 2px solid #222;
    display: flex; overflow: hidden; cursor: pointer; padding: 0; background: none;
  }
  .sw span { flex: 1; }
  .sw.on { border-color: #fff; }
  #status { color: var(--muted); font-size: 15px; text-align: center; min-height: 20px; }
  #download { color: var(--lime); font-weight: 800; text-align: center; display: none; font-size: 17px; }
  @media (max-width: 560px) {
    .big { font-size: 42px; }
    .hero-year { font-size: 46px; }
    .grid2 { grid-template-columns: 1fr; }
  }
  .li { width: 1em; height: 1em; display: inline-block; vertical-align: -0.15em; flex-shrink: 0; }
  .chev .li { width: 22px; height: 22px; vertical-align: middle; }
  .ico .li, .icon .li { width: 26px; height: 26px; vertical-align: middle; }
  .sport .ico .li { width: 30px; height: 30px; }
  .check .li { width: 22px; height: 22px; }
  .panel-row .ghost.on { border-color: var(--lime); color: #fff; }
  #partRow .ghost { flex: 1 1 30%; }
  .pv canvas { touch-action: none; }
</style>
</head>
<body>
<div class="wrap">
  <h1>__YEAR__ IN RUNNING</h1>

  <div class="card hero" id="heroCard" role="button" tabindex="0">
    <div class="label">__ICON:sparkles:li__ YEAR IN SPORT</div>
    <div class="hero-row">
      <div>
        <span class="big mono" id="yearKm"></span><span class="unit">KM</span>
        <div class="sub" id="yearCount" style="margin-top:14px"></div>
      </div>
      <div class="hero-year">__YEAR__</div>
    </div>
  </div>

  <div class="card">
    <div class="head" id="recapHead" style="cursor:pointer">
      <div class="icon">__ICON:film__</div>
      <div>
        <div class="label">CREATE RECAP</div>
        <div class="sub">Tap to open and combine runs</div>
      </div>
      <span id="recapChev" class="chev" style="margin-left:auto; color:var(--lime); transition: transform .2s">__ICON:chevron-down__</span>
    </div>
    <div id="recapBody" hidden>
    <div class="recap-preview" id="recapPreview"></div>
    <div class="recap-stats" id="recapStats"></div>
    <div class="tools" id="filterChips">
      <button class="pill on" data-f="all">All runs</button>
      <button class="pill" data-f="week">This week</button>
      <button class="pill" data-f="month">This month</button>
      <button class="pill" id="selectAll" style="margin-left:auto">Select shown</button>
      <button class="pill" id="clearAll">Clear</button>
    </div>
    <div class="routes" id="routeGrid"></div>
    <div style="margin-top:14px"><button class="pill" id="toggleAll"></button></div>
    <button class="go" id="genRecap" style="width:100%; margin-top:16px" disabled>Generate video</button>
    </div>
  </div>

  <div class="card">
    <div class="head" id="latestHead" style="cursor:pointer">
      <div class="latest" style="flex:1">
        <div class="thumbbox" id="latestThumb"></div>
        <div style="flex:1; min-width:0">
          <div class="label">LATEST ACTIVITY</div>
          <div class="sub" id="latestDate"></div>
          <div style="margin-top:12px">
            <span class="mono" style="font-size:36px" id="latestKm"></span><span class="unit">KM</span>
            <span class="muted" style="margin-left:12px" id="latestTime"></span>
          </div>
        </div>
      </div>
      <span id="latestChev" class="chev" style="color:var(--lime); transition: transform .2s; align-self:flex-start">__ICON:chevron-down__</span>
    </div>
    <div id="latestBody" hidden>
      <div class="recap-preview" id="latestPickPreview"></div>
      <div class="recap-stats" id="latestPickStats"></div>
      <div class="tools" id="latestChips">
        <button class="pill on" data-f="all">All runs</button>
        <button class="pill" data-f="week">This week</button>
        <button class="pill" data-f="month">This month</button>
        <button class="pill" id="latestSelectAll" style="margin-left:auto">Select shown</button>
        <button class="pill" id="latestClearAll">Clear</button>
      </div>
      <div class="routes" id="latestGrid"></div>
      <div style="margin-top:14px"><button class="pill" id="latestToggleAll"></button></div>
      <button class="go" id="latestImage" style="width:100%; margin-top:16px" disabled>Generate single image</button>
    </div>
  </div>

  <div class="grid2">
    <div class="card stat">
      <div class="stathead">
        <div class="ico">__ICON:calendar-days__</div>
        <div class="label">WEEKLY</div>
      </div>
      <div style="margin-top:20px"><span class="big mono" id="weekKm"></span><span class="unit">KM</span></div>
      <div class="foot"><span id="weekCount"></span></div>
    </div>
    <div class="card stat">
      <div class="stathead">
        <div class="ico">__ICON:calendar-range__</div>
        <div class="label">MONTHLY</div>
      </div>
      <div style="margin-top:20px"><span class="big mono" id="monthKm"></span><span class="unit">KM</span></div>
      <div class="foot"><span id="monthCount"></span></div>
    </div>
  </div>
  <div class="muted" style="font-size:13px; margin-top:16px; text-align:center" id="footNote"></div>
</div>

<!-- Choose activities (bottom sheet) -->
<div class="overlay" id="sheet">
  <div class="sheet">
    <div class="grab"></div>
    <div class="sheet-head">
      <div>
        <div class="sheet-title">YEAR IN SPORT</div>
        <div class="sub" style="font-size:19px">Choose activities to include</div>
      </div>
      <button class="close" id="sheetClose" aria-label="Close">__ICON:x__</button>
    </div>
    <div class="years" id="yearChips"></div>
    <div class="sport" id="sportRow">
      <div class="ico">__ICON:footprints__</div>
      <div>
        <div class="name">Running</div>
        <div class="muted" id="sportCount"></div>
      </div>
      <div class="sum" id="sportKm"></div>
      <div class="check" id="sportCheck">__ICON:check__</div>
    </div>
    <div class="sheet-foot">
      <button class="count-box" id="countBox">
        <div class="n"><span id="pickedN"></span> / <span id="totalN"></span></div>
        <div class="t" id="pickToggle"></div>
      </button>
      <button class="go" id="createVideo">__ICON:sparkles:li__ CREATE VIDEO</button>
    </div>
  </div>
</div>

<!-- Preview and video -->
<div class="overlay" id="preview">
  <div class="pv">
    <div class="pv-top">
      <button class="close" id="pvBack" aria-label="Back">__ICON:chevron-left__</button>
      <div class="label" id="pvTitle">YEAR IN SPORT</div>
      <div style="width:52px"></div>
    </div>
    <canvas id="canvas" width="1080" height="2160"></canvas>
    <div class="panel" id="panelPhoto" hidden>
      <div class="panel-row">
        <label class="ghost">Choose photo
          <input type="file" id="bgFile" accept="image/*" hidden>
        </label>
        <button class="ghost" id="bgRemove" disabled>Remove photo</button>
      </div>
    </div>
    <div class="panel" id="panelColor" hidden>
      <div class="swatches" id="swatches"></div>
    </div>
    <div class="panel" id="panelFont" hidden>
      <div class="panel-row" id="fontRow" style="gap:8px"></div>
    </div>
    <div class="panel" id="panelWidget" hidden style="height:auto; padding:12px">
      <div class="panel-row" id="partRow" style="gap:8px; flex-wrap:wrap">
        <button class="ghost on" data-part="title">Title &amp; date</button>
        <button class="ghost on" data-part="map">Route map</button>
        <button class="ghost on" data-part="stats">Run data</button>
        <button class="ghost" data-part="elev">Elevation</button>
        <button class="ghost" data-part="hr">Heart rate</button>
        <button class="ghost" data-part="pace">Pace</button>
        <button class="ghost" id="partReset">Reset layout</button>
      </div>
    </div>
    <div class="pv-actions">
      <button class="icon-btn" id="iconPhoto" title="Background photo" aria-label="Background photo">
        __ICON:image__
      </button>
      <button class="icon-btn" id="iconFont" title="Font" aria-label="Font">
        __ICON:type__
      </button>
      <button class="icon-btn" id="iconColor" title="Colour" aria-label="Colour">
        __ICON:palette__
      </button>
      <button class="icon-btn" id="iconWidget" title="Widgets" aria-label="Widgets">__ICON:layout-dashboard__</button>
      <button class="icon-btn" id="replay" title="Replay" aria-label="Replay">
        __ICON:rotate-ccw__
      </button>
      <button class="go" id="makeVideo">Generate video</button>
    </div>
    <div id="status"></div>
    <a id="download" href="#" download>Download video</a>
  </div>
</div>

<script>
const RUNS = __RUNS_JSON__;
const LUCIDE = __LUCIDE_JSON__;
const YEAR = __YEAR__;
const YEARS = __YEARS__;
const W = 1080, H = 2160;

const $ = (id) => document.getElementById(id);
const runWord = (n) => (n === 1 ? "run" : "runs");
const fmtKm = (k) => k.toFixed(1);
const fmtTime = (s) => {
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  return h ? `${h}h ${m}m` : `${m}m ${String(sec).padStart(2, "0")}s`;
};
const fmtHM = (s) => `${Math.floor(s / 3600)}h ${String(Math.floor((s % 3600) / 60)).padStart(2, "0")}m`;
const fmtInt = (n) => Math.round(n).toLocaleString("en-US");
const pace = (km, s) => {
  if (!km) return "-";
  const p = s / km, m = Math.floor(p / 60), sec = Math.round(p % 60);
  return `${m}:${String(sec).padStart(2, "0")} /km`;
};
const dayOf = (iso) => new Date(iso.slice(0, 10) + "T00:00:00");
const monday = (d) => {
  const x = new Date(d); const dow = (x.getDay() + 6) % 7;
  x.setDate(x.getDate() - dow); x.setHours(0, 0, 0, 0); return x;
};
const sameMonth = (a, b) => a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth();
const sameWeek = (a, b) => monday(a).getTime() === monday(b).getTime();
const sumKm = (rs) => rs.reduce((s, r) => s + r.km, 0);
const clamp01 = (x) => Math.max(0, Math.min(1, x));

// Small inline route drawing for the thumbnails and the recap preview.
function routeSvg(routes, stroke = "#c8f03c", width = 3) {
  const pts = routes.flat();
  if (!pts.length) return `<svg viewBox="0 0 100 100"></svg>`;
  let minLat = Infinity, maxLat = -Infinity, minLon = Infinity, maxLon = -Infinity;
  for (const [lat, lon] of pts) {
    minLat = Math.min(minLat, lat); maxLat = Math.max(maxLat, lat);
    minLon = Math.min(minLon, lon); maxLon = Math.max(maxLon, lon);
  }
  const cos = Math.cos(((minLat + maxLat) / 2) * Math.PI / 180);
  const w = (maxLon - minLon) * cos || 1e-9, h = (maxLat - minLat) || 1e-9;
  const pad = 8, size = 100;
  const scale = Math.min((size - 2 * pad) / w, (size - 2 * pad) / h);
  const ox = (size - w * scale) / 2, oy = (size - h * scale) / 2;
  const proj = ([lat, lon]) => [ox + (lon - minLon) * cos * scale, oy + (maxLat - lat) * scale];
  const paths = routes.filter(r => r.length).map(r => {
    const d = r.map((p, i) => {
      const [x, y] = proj(p);
      return `${i ? "L" : "M"}${x.toFixed(2)} ${y.toFixed(2)}`;
    }).join(" ");
    return `<path d="${d}" fill="none" stroke="${stroke}" stroke-width="${width}" stroke-linecap="round" stroke-linejoin="round"/>`;
  }).join("");
  return `<svg viewBox="0 0 ${size} ${size}" preserveAspectRatio="xMidYMid meet">${paths}</svg>`;
}

// Overview cards
const thisYearRuns = RUNS.filter(r => r.date.startsWith(String(YEAR)));
const totalKm = sumKm(thisYearRuns);
$("yearKm").textContent = fmtKm(totalKm);
$("yearCount").textContent = `${thisYearRuns.length} runs`;

const latest = RUNS[0];
// Latest activity card: shows the newest run in the chosen period.
function renderLatest() {
  const run = RUNS[0];
  if (!run) return;
  $("latestThumb").innerHTML = routeSvg([run.route]);
  $("latestDate").textContent = run.start.replace("T", " ");
  $("latestKm").textContent = fmtKm(run.km);
  $("latestTime").textContent = `${fmtTime(run.seconds)} · ${pace(run.km, run.seconds)}`;
}
$("latestHead").onclick = () => {
  const body = $("latestBody");
  body.hidden = !body.hidden;
  $("latestChev").style.transform = body.hidden ? "" : "rotate(180deg)";
};

const today = latest ? dayOf(latest.date) : new Date();
const weekRuns = RUNS.filter(r => sameWeek(dayOf(r.date), today));
const monthRuns = RUNS.filter(r => sameMonth(dayOf(r.date), today));
$("weekKm").textContent = fmtKm(sumKm(weekRuns));
$("weekCount").textContent = `${weekRuns.length} ${runWord(weekRuns.length)}`;
$("monthKm").textContent = fmtKm(sumKm(monthRuns));
$("monthCount").textContent = `${monthRuns.length} ${runWord(monthRuns.length)}`;
$("footNote").textContent = `Weekly and monthly use the week and month of the latest run (${today.toLocaleString("en", { month: "long" })} ${today.getFullYear()}).`;

// Route pickers: CREATE RECAP and LATEST ACTIVITY share the same selection UI.
const PREVIEW_COUNT = 10;
function makePicker(cfg) {
  const set = new Set();
  let showAll = false, filter = "all";
  const filtered = () => filter === "week" ? weekRuns : filter === "month" ? monthRuns : RUNS;
  const grid = $(cfg.grid);
  function render() {
    const picked = RUNS.filter(r => set.has(r.id));
    $(cfg.preview).innerHTML = picked.length
      ? routeSvg(picked.map(r => r.route), "#c8f03c", 1.6)
      : `<div class="empty" style="text-align:center;padding-top:70px">${cfg.empty}</div>`;
    const km = sumKm(picked), secs = picked.reduce((s, r) => s + r.seconds, 0);
    $(cfg.stats).innerHTML = picked.length
      ? `<div><span class="mono" style="font-size:28px">${fmtKm(km)}</span><span class="unit">KM</span></div>
         <div class="muted" style="align-self:center">${picked.length} ${runWord(picked.length)}</div>
         <div class="muted" style="align-self:center">${fmtTime(secs)}</div>
         <div class="muted" style="align-self:center">${pace(km, secs)}</div>`
      : "";
    grid.querySelectorAll(".thumb").forEach(el => el.classList.toggle("on", set.has(el.dataset.id)));
    $(cfg.go).disabled = set.size === 0;
  }
  function renderGrid() {
    const list = filtered();
    const shown = showAll ? list : list.slice(0, PREVIEW_COUNT);
    grid.innerHTML = shown.map(r => `
      <div class="thumb" data-id="${r.id}">
        ${routeSvg([r.route], "#c8f03c", 3)}
        <div class="k">${fmtKm(r.km)} km</div>
        <div class="d">${r.date}</div>
      </div>`).join("");
    grid.querySelectorAll(".thumb").forEach(el => el.addEventListener("click", () => {
      const id = el.dataset.id;
      set.has(id) ? set.delete(id) : set.add(id);
      render();
    }));
    $(cfg.toggle).textContent = showAll ? "Show fewer" : `Show all ${list.length} runs`;
    render();
  }
  const chips = $(cfg.chips);
  // Only the filter chips carry data-f; the Select shown and Clear buttons are separate.
  chips.querySelectorAll("[data-f]").forEach(chip => chip.onclick = () => {
    filter = chip.dataset.f;
    showAll = false;
    chips.querySelectorAll("[data-f]").forEach(c => c.classList.toggle("on", c === chip));
    renderGrid();
  });
  $(cfg.selectAll).onclick = () => { filtered().forEach(r => set.add(r.id)); render(); };
  $(cfg.clearAll).onclick = () => { set.clear(); render(); };
  $(cfg.toggle).onclick = () => { showAll = !showAll; renderGrid(); };
  return { set, renderGrid };
}

const recapPicker = makePicker({
  preview: "recapPreview", stats: "recapStats", chips: "filterChips", grid: "routeGrid",
  selectAll: "selectAll", clearAll: "clearAll", toggle: "toggleAll", go: "genRecap",
  empty: "Tap runs below to build a recap",
});
const recap = recapPicker.set;
recapPicker.renderGrid();
$("recapHead").onclick = () => {
  const body = $("recapBody");
  body.hidden = !body.hidden;
  $("recapChev").style.transform = body.hidden ? "" : "rotate(180deg)";
};

const latestPicker = makePicker({
  preview: "latestPickPreview", stats: "latestPickStats", chips: "latestChips", grid: "latestGrid",
  selectAll: "latestSelectAll", clearAll: "latestClearAll", toggle: "latestToggleAll", go: "latestImage",
  empty: "Tap runs below to build a single image",
});
renderLatest();
latestPicker.renderGrid();
// Single image: open the video layout with the chosen runs held still.
$("latestImage").onclick = () => {
  if (latestPicker.set.size) openPreview(new Set(latestPicker.set), "YEAR IN SPORT", true);
};

// Year-in-sport selection sheet
let selected = new Set(RUNS.filter(r => r.date.startsWith(String(YEAR))).map(r => r.id));
let chosenYear = YEAR;

function yearRuns() { return RUNS.filter(r => r.date.startsWith(String(chosenYear))); }

function renderSheet() {
  $("yearChips").innerHTML = YEARS.map(y => {
    const hasData = RUNS.some(r => r.date.startsWith(String(y)));
    return `<button class="year ${y === chosenYear ? "active" : ""}" data-y="${y}" ${hasData ? "" : "disabled"}>${y}</button>`;
  }).join("");
  document.querySelectorAll(".year").forEach(b => {
    b.addEventListener("click", () => {
      chosenYear = Number(b.dataset.y);
      selected = new Set(yearRuns().map(r => r.id));
      renderSheet();
    });
  });
  const pool = yearRuns();
  const picked = pool.filter(r => selected.has(r.id));
  const km = sumKm(picked);
  const allOn = pool.length > 0 && picked.length === pool.length;
  $("sportRow").classList.toggle("off", !allOn);
  $("sportCheck").innerHTML = allOn ? `__ICON:check__` : "";
  $("sportCount").textContent = `${pool.length} activities`;
  $("sportKm").textContent = `${fmtKm(sumKm(pool))} KM`;
  $("pickedN").textContent = picked.length;
  $("totalN").textContent = pool.length;
  $("pickToggle").textContent = allOn ? "DESELECT ALL" : "SELECT ALL";
  $("createVideo").disabled = picked.length === 0;
}
function toggleAllInYear() {
  const pool = yearRuns();
  const allOn = pool.every(r => selected.has(r.id));
  selected = allOn ? new Set() : new Set(pool.map(r => r.id));
  renderSheet();
}
$("heroCard").addEventListener("click", () => { renderSheet(); $("sheet").classList.add("open"); });
$("heroCard").addEventListener("keydown", (e) => { if (e.key === "Enter") { renderSheet(); $("sheet").classList.add("open"); } });
$("sheetClose").onclick = () => $("sheet").classList.remove("open");
$("sheet").addEventListener("click", (e) => { if (e.target.id === "sheet") $("sheet").classList.remove("open"); });
$("sportRow").onclick = toggleAllInYear;
$("countBox").onclick = toggleAllInYear;

// Scene: the selected runs in date order, one step per run.
const TARGET_MS = 27500;  // the runs play in about this long
const HOLD_MS = 2500;     // hold on the totals at the end (video total is about 30 s)
let STEP_OVERRIDE = null; // set only by the test hooks
const DIM = "rgba(214,240,120,0.14)";

// Route frame: centre of the container, and the size each run is drawn at.
const ROUTE_CENTER = { x: 540, y: 870 };
const ROUTE_AREA_SIDE = 480;   // typical run: square root of its width x height, in px
const ROUTE_MAX_SIDE = 1000;   // longest side of any run, in px (keeps it inside the canvas)

// Each run is scaled by its own size, so runs look similar, then centred in the frame.
// Nothing is forced to touch the frame's edges, so no route gets a cut-off top or bottom.
function fitRoute(route) {
  let minLat = Infinity, maxLat = -Infinity, minLon = Infinity, maxLon = -Infinity;
  for (const [lat, lon] of route) {
    minLat = Math.min(minLat, lat); maxLat = Math.max(maxLat, lat);
    minLon = Math.min(minLon, lon); maxLon = Math.max(maxLon, lon);
  }
  const cLat = (minLat + maxLat) / 2, cLon = (minLon + maxLon) / 2;
  const cos = Math.cos(cLat * Math.PI / 180);
  const M = 111000;                         // metres per degree
  const wM = Math.max((maxLon - minLon) * cos * M, 1);
  const hM = Math.max((maxLat - minLat) * M, 1);
  const k = Math.min(ROUTE_AREA_SIDE / Math.sqrt(wM * hM), ROUTE_MAX_SIDE / Math.max(wM, hM));
  return route.map(([lat, lon]) => [
    ROUTE_CENTER.x + (lon - cLon) * cos * M * k,
    ROUTE_CENTER.y - (lat - cLat) * M * k,
  ]);
}

function buildScene(source = selected, title = "YEAR IN SPORT") {
  // Oldest first; runs without a GPS route are left out of the video.
  const picked = RUNS.filter(r => source.has(r.id) && r.route.length > 1).reverse();
  const n = picked.length;
  const stepMs = STEP_OVERRIDE || (n ? Math.max(60, Math.min(900, TARGET_MS / n)) : 0);
  let km = 0, seconds = 0, gain = 0;
  const steps = picked.map(run => {
    km += run.km; seconds += run.seconds; gain += run.gain;
    return {
      run,
      pts: run.route.length > 1 ? fitRoute(run.route) : null,
      totals: { km, seconds, gain },       // running totals up to and including this run
    };
  });
  return { n, stepMs, steps, title, totalMs: n ? n * stepMs + HOLD_MS : 0 };
}

function strokePath(ctx, pts, frac, style) {
  if (!pts || frac <= 0) return null;
  const count = Math.max(2, Math.floor(frac * (pts.length - 1)) + 1);
  ctx.beginPath();
  pts.slice(0, count).forEach(([x, y], i) => (i ? ctx.lineTo(x, y) : ctx.moveTo(x, y)));
  ctx.strokeStyle = style.color;
  ctx.lineWidth = style.width;
  ctx.shadowBlur = style.glow || 0;
  ctx.shadowColor = style.glowColor || "rgba(0,0,0,0)";
  ctx.stroke();
  return pts[count - 1];
}

// Colour palettes: the accent colour is used for the route and the figures.
const PALETTES = [
  { name: "Lime",   accent: [200, 240, 60] },
  { name: "Orange", accent: [242, 168, 80] },
  { name: "Sky",    accent: [100, 200, 255] },
  { name: "Blue",   accent: [70, 130, 255] },
  { name: "Mint",   accent: [80, 200, 160] },
  { name: "Gold",   accent: [230, 190, 80] },
  { name: "Pink",   accent: [240, 90, 170] },
  { name: "Red",    accent: [240, 90, 80] },
  { name: "Purple", accent: [150, 110, 255] },
];
let palette = PALETTES[0];

// Font styles for the text in the video.
const FONTS = [
  { name: "Modern",    family: '-apple-system, Helvetica, Arial, sans-serif' },
  { name: "Serif",     family: 'Georgia, "Times New Roman", serif' },
  { name: "Mono",      family: 'Menlo, Consolas, "Courier New", monospace' },
  { name: "Rounded",   family: '"Arial Rounded MT Bold", "Avenir Next", Arial, sans-serif' },
  { name: "Condensed", family: '"Arial Narrow", "Helvetica Neue", Impact, sans-serif' },
];
let videoFont = FONTS[0];
const rgb = (c) => `rgb(${c[0]},${c[1]},${c[2]})`;
const scaleC = (c, f) => c.map(v => Math.round(v * f));
const lightenC = (c, f) => c.map(v => Math.round(v + (255 - v) * f));

// One frame at `ms` milliseconds into the sequence.
function drawFrame(ctx, ms, scene) {
  const bg = ctx.createRadialGradient(W / 2, 700, 80, W / 2, 900, 1300);
  bg.addColorStop(0, rgb(scaleC(palette.accent, 0.28)));
  bg.addColorStop(1, rgb(scaleC(palette.accent, 0.07)));
  ctx.globalAlpha = 1;
  if (bgImage) {
    // Cover the whole frame, then darken so the route and the stats stay readable.
    const sc = Math.max(W / bgImage.width, H / bgImage.height);
    const dw = bgImage.width * sc, dh = bgImage.height * sc;
    ctx.drawImage(bgImage, (W - dw) / 2, (H - dh) / 2, dw, dh);
    ctx.fillStyle = "rgba(12,16,4,0.55)";
    ctx.fillRect(0, 0, W, H);
  } else {
    ctx.fillStyle = bg;
    ctx.fillRect(0, 0, W, H);
  }


  if (!scene.n) {
    ctx.fillStyle = "#fff"; ctx.font = `bold 60px ${videoFont.family}`;
    ctx.textAlign = "center"; ctx.fillText("No runs with GPS selected", W / 2, 1000);
    ctx.textAlign = "left";
    return;
  }

  ms = Math.max(0, ms);
  const idx = Math.max(0, Math.min(scene.n - 1, Math.floor(ms / scene.stepMs)));
  const local = clamp01((ms - idx * scene.stepMs) / scene.stepMs);
  const cur = scene.steps[idx];

  ctx.lineCap = "round"; ctx.lineJoin = "round";
  // Each run starts drawing in its own slot. Once the next run starts, the previous
  // one fades to a dim trace over the next half-slot, so runs hand over smoothly.
  const DRAW = 0.55 * scene.stepMs;
  const FADE = 0.6 * scene.stepMs;
  for (let j = 0; j <= idx; j++) {
    const pts = scene.steps[j].pts;
    const age = ms - j * scene.stepMs;
    const drawn = clamp01(age / DRAW);
    if (!pts || drawn <= 0) continue;
    const fade = scene.still ? 0 : clamp01((age - scene.stepMs) / FADE);
    ctx.globalAlpha = 1 - (1 - 0.14) * fade;
    const tip = strokePath(ctx, pts, drawn, {
      color: rgb(lightenC(palette.accent, 0.2)),
      width: 7 - 4 * fade,
      glow: 24 * (1 - fade),
      glowColor: rgb(palette.accent),
    });
    ctx.shadowBlur = 0;
    if (j === idx && tip && drawn < 1) {
      ctx.fillStyle = "rgba(255,255,255,0.35)";
      ctx.beginPath(); ctx.arc(tip[0], tip[1], 26, 0, Math.PI * 2); ctx.fill();
      ctx.fillStyle = "#fff";
      ctx.beginPath(); ctx.arc(tip[0], tip[1], 11, 0, Math.PI * 2); ctx.fill();
    }
  }
  ctx.globalAlpha = 1;

  // Stats: everything up to the run on screen, so they add up as the runs play.
  // Numbers roll up to the new run's totals over the first part of its slot.
  const easeOut = (x) => 1 - (1 - x) * (1 - x);
  const roll = easeOut(clamp01(local / 0.6));
  const prevT = idx > 0 ? scene.steps[idx - 1].totals : { km: 0, seconds: 0, gain: 0 };
  const t = {
    km: prevT.km + (cur.totals.km - prevT.km) * roll,
    seconds: prevT.seconds + (cur.totals.seconds - prevT.seconds) * roll,
    gain: prevT.gain + (cur.totals.gain - prevT.gain) * roll,
  };
  const count = Math.floor(idx + roll);
  const dateLabel = dayOf(cur.run.date)
    .toLocaleString("en", { month: "short", day: "numeric" }).toUpperCase();

  ctx.fillStyle = rgb(palette.accent);
  ctx.font = `bold 44px ${videoFont.family}`;
  ctx.fillText(scene.title, 120, 1660);
  ctx.fillStyle = "#f7f7f2";
  ctx.font = `900 200px ${videoFont.family}`;
  ctx.fillText(String(scene.steps[0].run.date.slice(0, 4)), 112, 1820);

  ctx.fillStyle = rgb(palette.accent);
  ctx.font = `bold 96px ${videoFont.family}`;
  ctx.fillText(String(count), 760, 1720);
  ctx.fillStyle = "#f2f2f2";
  ctx.font = `bold 32px ${videoFont.family}`;
  ctx.fillText(count === 1 ? "ACTIVITY" : "ACTIVITIES", 760, 1768);
  ctx.fillStyle = "#9a9a9a";
  ctx.font = `30px ${videoFont.family}`;
  ctx.fillText(dateLabel, 760, 1815);

  ctx.fillStyle = "rgba(255,255,255,0.35)";
  ctx.fillRect(120, 1870, 840, 2);

  const cols = [
    { x: 120, label: "TOTAL DISTANCE", value: `${fmtKm(t.km)} km`, color: rgb(palette.accent) },
    { x: 420, label: "DURATION", value: fmtHM(t.seconds), color: "#f7f7f2" },
    { x: 700, label: "ELEVATION GAIN", value: `${fmtInt(t.gain)} m`, color: "#f7f7f2" },
  ];
  for (const c of cols) {
    ctx.fillStyle = "#b5b5b5";
    ctx.font = `26px ${videoFont.family}`;
    ctx.fillText(c.label, c.x, 1940);
    ctx.fillStyle = c.color;
    ctx.font = `bold 58px ${videoFont.family}`;
    ctx.fillText(c.value, c.x, 2020);
  }
}

// Preview
const canvas = $("canvas");
const ctx = canvas.getContext("2d");
let scene = null;
let rafId = null;
let lastMs = 0;
let bgImage = null;   // optional background photo, kept in the browser only

function widgetBox(key) {
  const L = widgetLayout[key], A = WIDGET_BOX[key];
  return { x: L.x, y: L.y, w: A.w * L.s, h: A.h * L.s };
}
function clampWidget(key) {
  const L = widgetLayout[key], b = widgetBox(key);
  L.x = Math.max(0, Math.min(W - b.w, L.x));
  L.y = Math.max(0, Math.min(SINGLE_H - b.h, L.y));
}
function cardPoint(e) {
  const r = canvas.getBoundingClientRect();
  return { x: (e.clientX - r.left) * canvas.width / r.width, y: (e.clientY - r.top) * canvas.height / r.height };
}
function widgetAt(p) {
  // Topmost first: later widgets are drawn over earlier ones.
  return Object.keys(WIDGET_BOX).filter(k => cardParts[k]).reverse().find(k => {
    const b = widgetBox(k);
    return p.x >= b.x - 20 && p.x <= b.x + b.w + 20 && p.y >= b.y - 20 && p.y <= b.y + b.h + 20;
  }) || null;
}

// Redraw the current preview after a photo, colour or font change.
function redraw() {
  if (staticMs !== null) drawSingle(ctx, scene, true);
  else drawFrame(ctx, lastMs, scene);
}
let staticMs = null;   // set for single images: one fixed frame, no animation
// Single image: the RunCut-style card (title and date top-left, stats panel bottom-left,
// route map bottom-right). It is 1080 x 1920, like a phone story.
const SINGLE_H = 1920;
function roundRect(ctx, x, y, w, h, r) {
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.arcTo(x + w, y, x + w, y + h, r);
  ctx.arcTo(x + w, y + h, x, y + h, r);
  ctx.arcTo(x, y + h, x, y, r);
  ctx.arcTo(x, y, x + w, y, r);
  ctx.closePath();
}
// Fit every route into one box with a single shared scale, keeping their shape.
function fitRoutesInBox(routes, x, y, w, h) {
  let minLat = 90, maxLat = -90, minLon = 180, maxLon = -180;
  routes.forEach(r => r.forEach(([la, lo]) => {
    minLat = Math.min(minLat, la); maxLat = Math.max(maxLat, la);
    minLon = Math.min(minLon, lo); maxLon = Math.max(maxLon, lo);
  }));
  const cos = Math.cos(((minLat + maxLat) / 2) * Math.PI / 180);
  const ww = Math.max((maxLon - minLon) * cos, 1e-6), hh = Math.max(maxLat - minLat, 1e-6);
  const k = Math.min(w / ww, h / hh);
  const ox = x + (w - ww * k) / 2, oy = y + (h - hh * k) / 2;
  return routes.map(r => r.map(([la, lo]) => [ox + (lo - minLon) * cos * k, oy + (maxLat - la) * k]));
}
const monthDay = (d) => `${d.toLocaleString("en-US", { month: "short" }).toUpperCase()} ${d.getDate()}`;
// Draw one Lucide icon (24-unit grid) centred on (cx, cy) at `size` pixels.
function drawLucide(ctx, name, cx, cy, size, color) {
  ctx.save();
  ctx.translate(cx - size / 2, cy - size / 2);
  ctx.scale(size / 24, size / 24);
  ctx.strokeStyle = color; ctx.lineWidth = 2; ctx.lineCap = "round"; ctx.lineJoin = "round";
  LUCIDE[name].forEach(d => ctx.stroke(new Path2D(d)));
  ctx.restore();
}
// Card layout: each widget has a top-left position and a scale; WIDGET_BOX is its natural size.
const WIDGET_BOX = {
  title: { x: 60, y: 60, w: 760, h: 150 },
  stats: { x: 40, y: 1262, w: 430, h: 448 },
  map: { x: 490, y: 1285, w: 522, h: 480 },
  elev: { x: 65, y: 300, w: 950, h: 170 },
  hr: { x: 65, y: 520, w: 950, h: 170 },
  pace: { x: 65, y: 740, w: 950, h: 170 },
};
const widgetLayout = {};
function resetLayout() {
  for (const k in WIDGET_BOX) widgetLayout[k] = { x: WIDGET_BOX[k].x, y: WIDGET_BOX[k].y, s: 1 };
}
resetLayout();
let selectedWidget = null, dragState = null;
const MIN_SCALE = 0.5, MAX_SCALE = 2.5;

function drawSingle(ctx, scene, guides = false) {
  const n = scene.n;
  // Draw one widget with its own position and scale. Its code keeps the natural card coordinates.
  const drawWidget = (key, fn) => {
    const L = widgetLayout[key], A = WIDGET_BOX[key];
    ctx.save();
    ctx.translate(L.x, L.y);
    ctx.scale(L.s, L.s);
    ctx.translate(-A.x, -A.y);
    fn();
    ctx.restore();
  };
  // Background: same palette and photo options as the video.
  ctx.globalAlpha = 1;
  if (bgImage) {
    const sc = Math.max(W / bgImage.width, SINGLE_H / bgImage.height);
    const dw = bgImage.width * sc, dh = bgImage.height * sc;
    ctx.drawImage(bgImage, (W - dw) / 2, (SINGLE_H - dh) / 2, dw, dh);
    ctx.fillStyle = "rgba(12,16,4,0.55)";
    ctx.fillRect(0, 0, W, SINGLE_H);
  } else {
    const bg = ctx.createRadialGradient(W / 2, 600, 80, W / 2, 800, 1300);
    bg.addColorStop(0, rgb(scaleC(palette.accent, 0.28)));
    bg.addColorStop(1, rgb(scaleC(palette.accent, 0.07)));
    ctx.fillStyle = bg;
    ctx.fillRect(0, 0, W, SINGLE_H);
  }
  if (!n) return;

  const runs = scene.steps.map(st => st.run);
  const first = runs[0], newest = runs[n - 1];
  const t = scene.steps[n - 1].totals;
  const km = t.km, seconds = t.seconds, gain = t.gain;
  const accent = rgb(lightenC(palette.accent, 0.35));
  const font = videoFont.family;

  ctx.textAlign = "left"; ctx.textBaseline = "alphabetic";
  // Title and date
  if (cardParts.title) drawWidget("title", () => {
  ctx.fillStyle = accent;
  ctx.font = `bold 74px ${font}`;
  ctx.fillText(n === 1 && first.name ? first.name.toUpperCase() : "RUNNING", 65, 128);
  const when = n === 1
    ? (() => {
        const d = dayOf(first.date);
        const wd = d.toLocaleString("en-US", { weekday: "short" }).toUpperCase();
        return `${wd}, ${d.getDate()} ${d.toLocaleString("en-US", { month: "short" }).toUpperCase()} • ${first.start.split(/[T ]/)[1].slice(0, 5)}`;
      })()
    : `${monthDay(dayOf(first.date))} – ${monthDay(dayOf(newest.date))} • ${n} RUNS`;
  ctx.fillStyle = "rgba(255,255,255,0.85)";
  ctx.font = `36px ${font}`;
  ctx.fillText(when, 65, 184);

  });
  // Stats panel, bottom-left
  if (cardParts.stats) drawWidget("stats", () => {
  ctx.fillStyle = "rgba(0,0,0,0.25)";
  roundRect(ctx, 40, 1262, 430, 448, 28); ctx.fill();
  const p = seconds / km, pm = Math.floor(p / 60), ps = String(Math.round(p % 60)).padStart(2, "0");
  const hasHours = seconds >= 3600;
  const timeVal = hasHours
    ? `${Math.floor(seconds / 3600)}h ${String(Math.floor((seconds % 3600) / 60)).padStart(2, "0")}m`
    : `${Math.floor(seconds / 60)}:${String(Math.round(seconds % 60)).padStart(2, "0")}`;
  const rows = [
    { icon: "flag-triangle-right", value: km.toFixed(2), unit: "KM", label: "DISTANCE", y: 1380 },
    { icon: "person-running", value: `${pm}:${ps}`, unit: "/KM", label: "PACE", y: 1510 },
    { icon: "timer", value: timeVal, unit: hasHours ? "" : "MIN", label: "TIME", y: 1640 },
  ];
  rows.forEach(row => {
    drawLucide(ctx, row.icon, 100, row.y - 30, 56, accent);
    ctx.fillStyle = "#fff";
    ctx.font = `bold 72px ${font}`;
    ctx.fillText(row.value, 160, row.y);
    const vw = ctx.measureText(row.value).width;
    ctx.fillStyle = accent;
    ctx.font = `bold 30px ${font}`;
    ctx.fillText(row.unit, 160 + vw + 10, row.y);
    ctx.fillStyle = "rgba(255,255,255,0.75)";
    ctx.font = `30px ${font}`;
    ctx.fillText(row.label, 160, row.y - 68);
  });

  });
  // Route, bottom-right: drawn on the background with no map panel or grid behind it.
  if (cardParts.map) drawWidget("map", () => {
  ctx.save();
  const fitted = fitRoutesInBox(runs.map(r => r.route), 515, 1305, 470, 440);
  fitted.forEach(pts => {
    const path = () => { ctx.beginPath(); pts.forEach(([x, y], i) => (i ? ctx.lineTo(x, y) : ctx.moveTo(x, y))); };
    ctx.lineCap = "round"; ctx.lineJoin = "round";
    path(); ctx.strokeStyle = "rgba(255,255,255,0.18)"; ctx.lineWidth = 18; ctx.stroke();
    path(); ctx.strokeStyle = accent; ctx.lineWidth = 7; ctx.stroke();
  });
  const lastPts = fitted[fitted.length - 1];
  const [ex, ey] = lastPts[lastPts.length - 1];
  ctx.fillStyle = accent;
  ctx.beginPath(); ctx.arc(ex, ey, 26, 0, Math.PI * 2); ctx.fill();
  ctx.strokeStyle = "#fff"; ctx.lineWidth = 6;
  ctx.beginPath(); ctx.arc(ex, ey, 14, 0, Math.PI * 2); ctx.stroke();
  ctx.restore();
  });
  // Graphs: one run, or the selected runs laid end to end.
  const picked = scene.steps.map(st => st.run);
  if (cardParts.elev || cardParts.hr || cardParts.pace) {
    const ser = combinedSeries(picked);
    const avgOf = (arr) => { const v = arr.filter(x => x != null); return v.length ? v.reduce((a, b) => a + b, 0) / v.length : null; };
    if (cardParts.elev) {
      drawWidget("elev", () => drawGraphBlock(ctx, 300, "ELEVATION", ser.km, ser.alt, rgb(lightenC(palette.accent, 0.35)), false,
        `${fmtInt(gain)} m gain`));
    }
    if (cardParts.hr) {
      const hrAvg = avgOf(ser.hr);
      drawWidget("hr", () => drawGraphBlock(ctx, 520, "HEART RATE", ser.km, ser.hr, rgb(lightenC(palette.accent, 0.35)), false,
        hrAvg ? `avg ${Math.round(hrAvg)} bpm` : "no heart rate"));
    }
    if (cardParts.pace) {
      const avgPace = seconds / km;
      const pm = Math.floor(avgPace / 60), ps = String(Math.round(avgPace % 60)).padStart(2, "0");
      drawWidget("pace", () => drawGraphBlock(ctx, 740, "PACE", ser.km, ser.pace, rgb(lightenC(palette.accent, 0.35)), true,
        `avg ${pm}:${ps} /km`));
    }
  }
  ctx.textAlign = "left";
  if (guides && selectedWidget && cardParts[selectedWidget]) {
    const b = widgetBox(selectedWidget);
    ctx.save();
    ctx.setLineDash([14, 10]); ctx.strokeStyle = "rgba(255,255,255,0.85)"; ctx.lineWidth = 3;
    roundRect(ctx, b.x - 12, b.y - 12, b.w + 24, b.h + 24, 18); ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = rgb(palette.accent);
    ctx.beginPath(); ctx.arc(b.x + b.w, b.y + b.h, 18, 0, Math.PI * 2); ctx.fill();
    ctx.strokeStyle = "#fff"; ctx.lineWidth = 4; ctx.stroke();
    ctx.restore();
  }
}

// Join the selected runs end to end; x is cumulative km.
function combinedSeries(runs) {
  const out = { km: [], alt: [], hr: [], pace: [] };
  let offset = 0;
  runs.forEach(r => {
    if (r.series) {
      r.series.km.forEach((k, i) => {
        out.km.push(offset + k);
        out.alt.push(r.series.alt[i]);
        out.hr.push(r.series.hr[i]);
        out.pace.push(r.series.pace[i]);
      });
    }
    offset += r.km;
  });
  return out;
}

// One graph: caption and a value on the right, then the plot with a soft fill.
// invert: for pace, faster (smaller) values sit higher.
function drawGraphBlock(ctx, top, title, xs, ys, color, invert, rightText) {
  const font = videoFont.family;
  ctx.textAlign = "left";
  ctx.fillStyle = "rgba(255,255,255,0.85)";
  ctx.font = `bold 30px ${font}`;
  ctx.fillText(title, 65, top + 26);
  ctx.textAlign = "right";
  ctx.fillStyle = color;
  ctx.font = `bold 30px ${font}`;
  ctx.fillText(rightText, 1015, top + 26);
  ctx.textAlign = "left";

  const box = { x: 65, y: top + 50, w: 950, h: 120 };
  const pts = xs.map((x, i) => [x, ys[i]]).filter(p => p[1] != null);
  if (pts.length < 2) {
    ctx.fillStyle = "rgba(255,255,255,0.5)";
    ctx.font = `26px ${font}`;
    ctx.fillText("No data for this run", box.x, box.y + box.h / 2);
    return;
  }
  const vals = pts.map(p => p[1]);
  const vmin = Math.min(...vals), vmax = Math.max(...vals);
  const span = vmax - vmin || 1;
  const xmax = Math.max(...xs) || 1;
  const X = (x) => box.x + (x / xmax) * box.w;
  const Y = (v) => invert
    ? box.y + ((v - vmin) / span) * box.h
    : box.y + box.h - ((v - vmin) / span) * box.h;

  const g = ctx.createLinearGradient(0, box.y, 0, box.y + box.h);
  g.addColorStop(0, rgb(scaleC(palette.accent, 0.9)).replace("rgb", "rgba").replace(")", ",0.35)"));
  g.addColorStop(1, "rgba(0,0,0,0)");
  ctx.beginPath();
  ctx.moveTo(X(pts[0][0]), box.y + box.h);
  pts.forEach(([x, v]) => ctx.lineTo(X(x), Y(v)));
  ctx.lineTo(X(pts[pts.length - 1][0]), box.y + box.h);
  ctx.closePath();
  ctx.fillStyle = g;
  ctx.fill();

  ctx.beginPath();
  pts.forEach(([x, v], i) => (i ? ctx.lineTo(X(x), Y(v)) : ctx.moveTo(X(x), Y(v))));
  ctx.strokeStyle = color; ctx.lineWidth = 5; ctx.lineJoin = "round"; ctx.lineCap = "round";
  ctx.stroke();
}
function playPreview() {
  if (rafId) cancelAnimationFrame(rafId);
  if (staticMs !== null) {
    drawSingle(ctx, scene, true);
    rafId = null;
    return;
  }
  const start = performance.now();
  const step = (now) => {
    const ms = Math.min(now - start, scene.totalMs);
    lastMs = ms;
    drawFrame(ctx, ms, scene);
    rafId = ms < scene.totalMs ? requestAnimationFrame(step) : null;
  };
  rafId = requestAnimationFrame(step);
}
function openPreview(source = selected, title = "YEAR IN SPORT", still = false) {
  scene = buildScene(source, title);
  scene.still = still;
  // Last run fully drawn and totals rolled up; earlier runs stay bright in a still.
  staticMs = still && scene.n ? 0 : null;
  selectedWidget = null;
  canvas.height = staticMs !== null ? SINGLE_H : H;
  $("sheet").classList.remove("open");
  $("preview").classList.add("open");
  $("download").style.display = "none";
  $("status").textContent = "";
  $("makeVideo").disabled = !scene.n;
  $("makeVideo").textContent = staticMs !== null ? "Download image" : "Generate video";
  $("pvTitle").textContent = staticMs !== null ? "Share Run" : "YEAR IN SPORT";
  $("iconWidget").style.display = staticMs !== null ? "" : "none";
  if (staticMs === null && openPanel === "widget") setPanel("widget");
  $("replay").style.display = staticMs !== null ? "none" : "";
  playPreview();
}
function closePreview() {
  if (rafId) cancelAnimationFrame(rafId);
  rafId = null;
  $("preview").classList.remove("open");
}
$("createVideo").onclick = () => openPreview();
$("genRecap").onclick = () => openPreview(new Set(recap), "RECAP");
$("pvBack").onclick = closePreview;
$("replay").onclick = playPreview;

// Video: record the canvas animation with MediaRecorder and offer a download.
function pickMime() {
  const options = [
    ["video/mp4;codecs=avc1.42E01E", "mp4"],
    ["video/webm;codecs=vp9", "webm"],
    ["video/webm", "webm"],
  ];
  for (const [mime, ext] of options) {
    if (window.MediaRecorder && MediaRecorder.isTypeSupported(mime)) return { mime, ext };
  }
  return null;
}
function makeVideo() {
  const pick = pickMime();
  if (!pick) {
    $("status").textContent = "This browser cannot record video. Try Chrome, Edge or Safari.";
    return;
  }
  if (rafId) cancelAnimationFrame(rafId);
  rafId = null;
  $("makeVideo").disabled = true;
  $("replay").disabled = true;
  $("download").style.display = "none";
  $("status").textContent = "Recording…";

  const stream = canvas.captureStream(30);
  const rec = new MediaRecorder(stream, { mimeType: pick.mime, videoBitsPerSecond: 3000000 });
  const chunks = [];
  rec.ondataavailable = (e) => { if (e.data && e.data.size) chunks.push(e.data); };
  rec.onstop = () => {
    const blob = new Blob(chunks, { type: pick.mime.split(";")[0] });
    const url = URL.createObjectURL(blob);
    const link = $("download");
    link.href = url;
    link.download = `running-${YEAR}.${pick.ext}`;
    link.textContent = `Download video (.${pick.ext}, ${(blob.size / 1e6).toFixed(1)} MB)`;
    link.style.display = "block";
    $("status").textContent = "Done.";
    $("makeVideo").disabled = false;
    $("replay").disabled = false;
    document.title = "VIDEO_DONE";
  };
  rec.start(250);
  const start = performance.now();
  const step = (now) => {
    const ms = Math.min(now - start, scene.totalMs);
    lastMs = ms;
    drawFrame(ctx, ms, scene);
    if (ms < scene.totalMs) requestAnimationFrame(step);
    else rec.stop();
  };
  requestAnimationFrame(step);
}
// Download the still frame as a PNG (single-image mode).
function showImageForSave(blob) {
  // iPhone can't save a web-made file straight to Photos, but it can save a picture
  // that is shown on the page: long-press the image and choose Save to Photos.
  const url = URL.createObjectURL(blob);
  const box = document.createElement("div");
  box.style.cssText = "position:fixed;inset:0;z-index:10000;background:#000;display:flex;flex-direction:column;align-items:center;justify-content:center;padding:16px;box-sizing:border-box";
  const img = document.createElement("img");
  img.src = url;
  img.style.cssText = "max-width:100%;max-height:calc(100% - 120px);object-fit:contain;-webkit-touch-callout:default";
  const hint = document.createElement("div");
  hint.textContent = "Press and hold the image, then choose Save to Photos.";
  hint.style.cssText = "color:#e8f0e8;font:15px/1.4 -apple-system,system-ui,sans-serif;text-align:center;margin:12px 0";
  const close = document.createElement("button");
  close.textContent = "Done";
  close.style.cssText = "padding:10px 24px;border-radius:999px;border:0;background:#c6f432;color:#0b0d0c;font:600 16px -apple-system,system-ui,sans-serif";
  close.onclick = () => { box.remove(); URL.revokeObjectURL(url); };
  box.append(img, hint, close);
  document.body.appendChild(box);
  $("status").textContent = "Press and hold the image to save it to Photos.";
}

function saveImage() {
  const off = document.createElement("canvas");
  off.width = W; off.height = SINGLE_H;
  drawSingle(off.getContext("2d"), scene, false);
  const name = `run-${scene.steps[0].run.date.slice(0, 10)}.png`;
  off.toBlob((blob) => {
    if (matchMedia("(pointer: coarse)").matches) {   // phone or tablet
      showImageForSave(blob);
      return;
    }
    // Desktop: download the file.
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = name;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 2000);
    $("status").textContent = "Image saved.";
  }, "image/png");
}
$("makeVideo").onclick = () => (staticMs !== null ? saveImage() : makeVideo());

$("bgFile").addEventListener("change", (e) => {
  const file = e.target.files[0];
  e.target.value = "";
  if (!file) return;
  const img = new Image();
  img.onload = () => {
    bgImage = img;
    $("bgRemove").disabled = false;
    if (scene) redraw();
  };
  img.src = URL.createObjectURL(file);
});
$("bgRemove").onclick = () => {
  bgImage = null;
  $("bgRemove").disabled = true;
  if (scene) redraw();
};

// Test hooks: short sequences so the build can be checked in headless Chrome.
if (location.hash === "#autovideo") {
  STEP_OVERRIDE = 40;
  renderSheet();
  openPreview();
  setTimeout(makeVideo, 300);
}
if (location.hash === "#sheet") { renderSheet(); $("sheet").classList.add("open"); }
if (location.hash === "#preview") { STEP_OVERRIDE = 1; renderSheet(); openPreview(); }

function renderSwatches() {
  $("swatches").innerHTML = PALETTES.map((pal, i) => `
    <button class="sw ${pal === palette ? "on" : ""}" data-i="${i}" title="${pal.name}">
      <span style="background:${rgb(scaleC(pal.accent, 0.07))}"></span>
      <span style="background:${rgb(pal.accent)}"></span>
    </button>`).join("");
  document.querySelectorAll(".sw").forEach(b => {
    b.onclick = () => {
      palette = PALETTES[Number(b.dataset.i)];
      renderSwatches();
      if (scene) redraw();
    };
  });
}
let openPanel = null;
const PANELS = ["photo", "color", "font", "widget"];
const cardParts = { title: true, map: true, stats: true, elev: false, hr: false, pace: false };
function setPanel(name) {
  openPanel = openPanel === name ? null : name;
  for (const k of PANELS) {
    $("panel" + k[0].toUpperCase() + k.slice(1)).hidden = openPanel !== k;
    $("icon" + k[0].toUpperCase() + k.slice(1)).classList.toggle("on", openPanel === k);
  }
}
$("iconPhoto").onclick = () => setPanel("photo");
$("iconColor").onclick = () => setPanel("color");
$("iconFont").onclick = () => setPanel("font");
$("iconWidget").onclick = () => setPanel("widget");
canvas.addEventListener("pointerdown", (e) => {
  if (staticMs === null) return;
  const p = cardPoint(e);
  const k = widgetAt(p);
  selectedWidget = k;
  if (k) {
    const L = widgetLayout[k], b = widgetBox(k);
    const onCorner = Math.hypot(p.x - (b.x + b.w), p.y - (b.y + b.h)) < 40;
    dragState = onCorner
      ? { k, mode: "resize", s0: L.s, d0: Math.max(1, Math.hypot(p.x - L.x, p.y - L.y)) }
      : { k, mode: "move", dx: p.x - L.x, dy: p.y - L.y };
    canvas.setPointerCapture(e.pointerId);
  }
  redraw();
});
canvas.addEventListener("pointermove", (e) => {
  if (!dragState) return;
  const p = cardPoint(e), L = widgetLayout[dragState.k];
  if (dragState.mode === "move") {
    L.x = p.x - dragState.dx;
    L.y = p.y - dragState.dy;
  } else {
    // Resize from the top-left corner: scale follows how far the pointer is from it.
    const d = Math.hypot(p.x - L.x, p.y - L.y);
    const A = WIDGET_BOX[dragState.k];
    const fit = Math.min(MAX_SCALE, W / A.w, SINGLE_H / A.h);  // never bigger than the card
    L.s = Math.max(MIN_SCALE, Math.min(fit, dragState.s0 * d / dragState.d0));
  }
  clampWidget(dragState.k);
  redraw();
});
const endDrag = () => { dragState = null; };
canvas.addEventListener("pointerup", endDrag);
canvas.addEventListener("pointercancel", endDrag);
$("partReset").onclick = () => { resetLayout(); selectedWidget = null; if (scene) redraw(); };
document.querySelectorAll("#partRow .ghost").forEach(b => b.onclick = () => {
  const k = b.dataset.part;
  cardParts[k] = !cardParts[k];
  b.classList.toggle("on", cardParts[k]);
  if (scene) redraw();
});

function renderFonts() {
  $("fontRow").innerHTML = FONTS.map((f, i) => `
    <button class="fopt ${f === videoFont ? "on" : ""}" data-i="${i}">
      <span class="aa" style="font-family:${f.family}; font-weight:700">Aa</span>
      <span class="nm">${f.name}</span>
    </button>`).join("");
  document.querySelectorAll("#fontRow .fopt").forEach(b => {
    b.onclick = () => {
      videoFont = FONTS[Number(b.dataset.i)];
      renderFonts();
      if (scene) redraw();
    };
  });
}
renderFonts();
renderSwatches();
</script>
</body>
</html>
"""


def fill(page: str, runs_js: str, year_js: str, years_js: str, year_text: str) -> str:
    """Fill the page template. Code lines are replaced first, then the plain text tokens."""
    page = page.replace("const RUNS = __RUNS_JSON__;", f"const RUNS = {runs_js};", 1)
    page = page.replace("const YEAR = __YEAR__;", f"const YEAR = {year_js};", 1)
    page = page.replace("const YEARS = __YEARS__;", f"const YEARS = {years_js};", 1)
    page = page.replace("__YEAR__", year_text)
    page = page.replace("__LUCIDE_JSON__", json.dumps({n: lucide(n)[1] for n in CANVAS_ICONS}))
    return re.sub(r"__ICON:([a-z0-9-]+)(?::([a-z0-9-]+))?__",
                  lambda m: icon_svg(m.group(1), m.group(2) or ""), page)


# Shown on the hosted page until a dashboard-data.json file is dropped in.
SITE_TOP = """<style>
  body.needs-data > *:not(#dropzone) { display: none !important; }
  #dropzone { position: fixed; inset: 0; z-index: 9999; display: flex; align-items: center;
    justify-content: center; padding: 24px; background: #0b0d0c; color: #e8f0e8;
    font: 16px/1.5 -apple-system, system-ui, sans-serif; text-align: center; }
  #dropzone.over { background: #17201a; }
  #dropzone h1 { font-size: 26px; margin: 0 0 12px; }
  #dropzone p { max-width: 460px; margin: 0 auto 18px; color: #9fb3a3; }
  #dropzone label { display: inline-block; padding: 10px 18px; border-radius: 999px;
    background: #c6f432; color: #0b0d0c; font-weight: 600; cursor: pointer; }
  #dropzone input { display: none; }
</style>
<script>document.body.classList.add('needs-data');</script>
<div id="dropzone">
  <div>
    <h1>Running dashboard</h1>
    <p id="dropText">Drop your Garmin export (.zip) or <code>dashboard-data.json</code> here. It is read in this browser only and is never uploaded.</p>
    <label>Choose file<input id="pick" type="file" accept=".zip,.json,application/zip,application/json"></label>
  </div>
</div>
"""

SITE_BOTTOM = """<script>
(function () {
  const drop = document.getElementById('dropzone');
  const pick = document.getElementById('pick');

  function start(data) {
    if (!data || !Array.isArray(data.runs) || !data.year || !Array.isArray(data.years)) {
      alert('That file is not a dashboard-data.json from this tool.');
      return;
    }
    window.__DASH__ = data;
    const year = String(data.year);
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    const nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    nodes.forEach(n => { if (n.nodeValue.includes('__YEAR__')) n.nodeValue = n.nodeValue.replaceAll('__YEAR__', year); });
    document.title = document.title.replaceAll('__YEAR__', year);
    drop.remove();
    document.body.classList.remove('needs-data');
    const app = document.createElement('script');
    app.textContent = document.getElementById('app-src').textContent;
    document.body.appendChild(app);
  }

  const dropText = document.getElementById('dropText');
  const defaultText = dropText.textContent;
  async function readFile(file) {
    if (!file) return;
    try {
      if (/\\.zip$/i.test(file.name)) {
        const bytes = new Uint8Array(await file.arrayBuffer());
        const data = await GarminConvert.convertGarminExport(bytes, { onProgress: (t) => { dropText.textContent = t; } });
        start(data);
      } else {
        start(JSON.parse(await file.text()));
      }
    } catch (err) {
      dropText.textContent = defaultText;
      alert('Could not read that file. Use the zip Garmin emailed you, unchanged. (' + (err && err.message ? err.message : 'unknown error') + ')');
    }
  }

  pick.addEventListener('change', () => readFile(pick.files[0]));
  drop.addEventListener('dragover', e => { e.preventDefault(); drop.classList.add('over'); });
  drop.addEventListener('dragleave', () => drop.classList.remove('over'));
  drop.addEventListener('drop', e => { e.preventDefault(); drop.classList.remove('over'); readFile(e.dataTransfer.files[0]); });
})();
</script>
"""


def build_site() -> Path:
    """Write site/index.html: the same dashboard with no data, which loads a dropped JSON file in the browser."""
    page = fill(HTML, "window.__DASH__.runs", "window.__DASH__.year", "window.__DASH__.years", "__YEAR__")
    head, rest = page.split("<script>", 1)
    script, tail = rest.split("</script>", 1)
    if "</script" in script or "<!--" in script:
        raise SystemExit("Dashboard script contains text that would break the embedded copy.")
    site = head + '<script type="text/plain" id="app-src">' + script + "</script>" + tail
    site = re.sub(r"<body[^>]*>", lambda m: m.group(0) + "\n" + SITE_TOP, site, count=1)
    here = Path(__file__).resolve().parent / "site_src"
    vendor = (here / "vendor" / "fflate.js").read_text(encoding="utf-8")
    convert = (here / "convert.js").read_text(encoding="utf-8")
    for src in (vendor, convert):
        if "</script" in src or "<!--" in src:
            raise SystemExit("A site script contains text that would break the embedded copy.")
    site = site.replace("</body>", "<script>" + vendor + "</script>\n<script>" + convert + "</script>\n" + SITE_BOTTOM + "</body>", 1)
    out = Path(__file__).resolve().parent / "site" / "index.html"
    out.parent.mkdir(exist_ok=True)
    out.write_text(site, encoding="utf-8")
    return out


def main() -> None:
    global YEAR, EXPORT
    parser = argparse.ArgumentParser(description="Build the running dashboard for one year.")
    parser.add_argument("--year", type=int, default=date.today().year, help="year to show (default: this year)")
    parser.add_argument("--site", action="store_true",
                        help="also write site/index.html, the hosted version that loads a dashboard-data.json file")
    args = parser.parse_args()
    YEAR = args.year
    EXPORT = Path(f"garmin-runs-{YEAR}")
    if not (EXPORT / f"runs_{YEAR}.csv").exists():
        raise SystemExit(f"No export for {YEAR} found in {EXPORT}/. Run: python export_runs.py --year {YEAR}")
    runs = load_runs()
    years = [YEAR - i for i in range(6)]

    payload = json.dumps(runs, ensure_ascii=False).replace("</", "<\\/")
    out = EXPORT / "dashboard.html"
    page = fill(HTML, payload, str(YEAR), json.dumps(years), str(YEAR))
    out.write_text(page, encoding="utf-8")
    print(f"Wrote {out.resolve()} ({len(runs)} runs)")

    if args.site:
        print(f"Wrote {build_site()}")


if __name__ == "__main__":
    main()
