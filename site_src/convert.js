/* Converts a Garmin account data export (the zip Garmin emails you) into the
   dashboard's data file, entirely in the browser. Nothing is uploaded.

   Ported from zip_to_dashboard.py and make_dashboard.py; the constants and
   calculations match those scripts so the results are the same. */
(function (root) {
  "use strict";

  const FIT_EPOCH = 631065600;           // seconds from 1970-01-01 to FIT's 1989-12-31 epoch
  const RUN_TYPES = ["running", "treadmill_running"];
  const MATCH_SECONDS = 60;               // a summary and its FIT file start within a minute
  const SERIES_SAMPLES = 160;
  const MAX_POINTS = 300;
  const SPORT_RUNNING = 1;                // FIT sport enum value for running
  const MSG_SESSION = 18;
  const MSG_RECORD = 20;

  // The only FIT fields we read, by message number and field number.
  const WANTED = {
    [MSG_SESSION]: { 253: "timestamp", 2: "start", 5: "sport" },
    [MSG_RECORD]: { 253: "timestamp", 0: "lat", 1: "lon", 2: "alt", 78: "enhAlt", 3: "hr", 5: "distance" },
  };

  // FIT base types: [size, invalid value or null, reader].
  const TYPES = {
    0: [1, 0xff, "u8"], 1: [1, 0x7f, "i8"], 2: [1, 0xff, "u8"], 3: [2, 0x7fff, "i16"],
    4: [2, 0xffff, "u16"], 5: [4, 0x7fffffff, "i32"], 6: [4, 0xffffffff, "u32"],
    8: [4, null, "f32"], 9: [8, null, "f64"], 10: [1, 0, "u8"], 11: [2, 0, "u16"],
    12: [4, 0, "u32"], 13: [1, null, "u8"], 14: [8, null, "i64"], 15: [8, null, "u64"], 16: [8, 0, "u64"],
  };

  function readValue(dv, off, size, type, little) {
    const t = TYPES[type & 0x1f];
    if (!t || t[0] !== size) return null;
    let v;
    switch (t[2]) {
      case "u8": v = dv.getUint8(off); break;
      case "i8": v = dv.getInt8(off); break;
      case "u16": v = dv.getUint16(off, little); break;
      case "i16": v = dv.getInt16(off, little); break;
      case "u32": v = dv.getUint32(off, little); break;
      case "i32": v = dv.getInt32(off, little); break;
      case "f32": v = dv.getFloat32(off, little); break;
      case "f64": v = dv.getFloat64(off, little); break;
      case "i64": v = Number(dv.getBigInt64(off, little)); break;
      case "u64": v = Number(dv.getBigUint64(off, little)); break;
      default: return null;
    }
    return v === t[1] ? null : v;
  }

  // Walks the messages of a FIT file and calls visit(messageNumber, values) for the
  // messages we read. Returning false from visit stops the walk.
  function walkFit(bytes, visit) {
    if (bytes.length < 14) return;
    const dv = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    const headerSize = bytes[0];
    const dataSize = dv.getUint32(4, true);
    const end = dataSize > 0 ? Math.min(bytes.length, headerSize + dataSize) : bytes.length - 2;
    let pos = headerSize;
    const defs = [];
    let lastTs = 0;
    while (pos < end) {
      const h = bytes[pos++];
      let local;
      let stamp = null;
      if (h & 0x80) {                                   // compressed timestamp header
        local = (h >> 5) & 0x03;
        const offset = h & 0x1f;
        let ts = (lastTs & ~0x1f) + offset;
        if (offset < (lastTs & 0x1f)) ts += 0x20;
        lastTs = ts;
        stamp = ts;
      } else if (h & 0x40) {                            // definition message
        const hasDev = (h & 0x20) !== 0;
        local = h & 0x0f;
        const little = bytes[pos + 1] === 0;
        const num = dv.getUint16(pos + 2, little);
        const nFields = bytes[pos + 4];
        pos += 5;
        const fields = [];
        let size = 0;
        let tsOff = -1;
        for (let i = 0; i < nFields; i++, pos += 3) {
          const f = { num: bytes[pos], size: bytes[pos + 1], type: bytes[pos + 2], off: size };
          if (f.num === 253 && f.size === 4) tsOff = size;
          fields.push(f);
          size += f.size;
        }
        if (hasDev) {
          const nDev = bytes[pos++];
          for (let i = 0; i < nDev; i++, pos += 3) size += bytes[pos + 1];
        }
        defs[local] = { num, little, fields, size, tsOff };
        continue;
      } else {                                          // data message
        local = h & 0x0f;
      }
      const def = defs[local];
      if (!def) return;                                 // corrupt file: stop here
      const start = pos;
      if (stamp === null && def.tsOff >= 0) lastTs = dv.getUint32(start + def.tsOff, def.little);
      const wanted = WANTED[def.num];
      if (wanted) {
        const vals = {};
        for (const f of def.fields) {
          const name = wanted[f.num];
          if (name) vals[name] = readValue(dv, start + f.off, f.size, f.type, def.little);
        }
        if (stamp !== null) vals.timestamp = stamp;
        if (visit(def.num, vals) === false) return;
      }
      pos = start + def.size;
    }
  }

  const scaleAlt = (x) => (x == null ? null : x / 5 - 500);

  function toRecord(v) {
    return {
      lat: v.lat == null ? null : v.lat * (180 / 2 ** 31),
      lon: v.lon == null ? null : v.lon * (180 / 2 ** 31),
      alt: "enhAlt" in v ? scaleAlt(v.enhAlt) : scaleAlt(v.alt),
      d: v.distance == null ? null : v.distance / 100,
      t: v.timestamp == null ? null : v.timestamp + FIT_EPOCH,
      hr: v.hr == null ? null : v.hr,
    };
  }

  // Rounds on the exact binary value, like Python's round(), so results match the scripts.
  function round(x, places) {
    return Number(x.toFixed(places));
  }

  // Altitude along the run, heart rate and pace, sampled evenly by distance.
  function seriesFromRecords(recs) {
    if (recs.length < 2) return null;
    recs.sort((a, b) => a.d - b.d);
    const dists = recs.map((r) => r.d);
    const total = dists[dists.length - 1];
    if (total <= 0) return null;
    const n = SERIES_SAMPLES;
    const targets = [];
    for (let i = 0; i < n; i++) targets.push((total * i) / (n - 1));
    const idx = targets.map((t) => Math.min(lowerBound(dists, t), recs.length - 1));

    const smooth = (vals) => vals.map((_, i) => {
      const near = vals.slice(Math.max(0, i - 1), i + 2).filter((v) => v != null);
      return near.length ? near.reduce((a, b) => a + b, 0) / near.length : null;
    });

    const alt = smooth(idx.map((i) => recs[i].alt));
    const hr = idx.map((i) => (recs[i].hr != null ? recs[i].hr : null));
    const times = idx.map((i) => recs[i].t);
    const W = 5;
    const pace = [];
    for (let i = 0; i < n; i++) {
      const a = Math.max(0, i - W);
      const b = Math.min(n - 1, i + W);
      const dd = targets[b] - targets[a];
      const dt = times[b] - times[a];
      if (dd <= 0 || dt <= 0) { pace.push(null); continue; }
      const secPerKm = (dt / dd) * 1000;
      pace.push(secPerKm >= 150 && secPerKm <= 720 ? Math.round(secPerKm) : null);
    }
    return {
      km: targets.map((t) => round(t / 1000, 3)),
      alt: smooth(alt).map((a) => (a != null ? round(a, 1) : null)),
      hr,
      pace,
    };
  }

  // Index of the first value >= x (like Python's bisect_left).
  function lowerBound(arr, x) {
    let lo = 0;
    let hi = arr.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (arr[mid] < x) lo = mid + 1; else hi = mid;
    }
    return lo;
  }

  function elevationGain(track) {
    const eles = track.map((p) => p[2]).filter((e) => e != null);
    if (eles.length < 5) return 0;
    const smooth = eles.map((_, i) => {
      const win = eles.slice(Math.max(0, i - 2), i + 3);
      return win.reduce((a, b) => a + b, 0) / win.length;
    });
    let gain = 0;
    for (let i = 1; i < smooth.length; i++) gain += Math.max(0, smooth[i] - smooth[i - 1]);
    return gain;
  }

  function downsample(track) {
    let pts = track;
    if (pts.length > MAX_POINTS) {
      const step = pts.length / MAX_POINTS;
      const picked = [];
      for (let i = 0; i < MAX_POINTS; i++) picked.push(pts[Math.floor(i * step)]);
      picked.push(pts[pts.length - 1]);
      pts = picked;
    }
    return pts.map((p) => [round(p[0], 5), round(p[1], 5)]);
  }

  // Route, altitude and series for one run, from its FIT bytes.
  function detailsFromFit(bytes) {
    const recs = [];
    walkFit(bytes, (num, v) => { if (num === MSG_RECORD) recs.push(toRecord(v)); });
    const track = recs.filter((r) => r.lat != null && r.lon != null).map((r) => [r.lat, r.lon, r.alt]);
    const series = seriesFromRecords(
      recs.filter((r) => r.d != null && r.t != null).map((r) => ({ d: r.d, t: r.t, alt: r.alt, hr: r.hr }))
    );
    return { track, series };
  }

  function sessionOf(bytes) {
    let found = null;
    walkFit(bytes, (num, v) => {
      if (num === MSG_SESSION) { found = v; return false; }
      return true;
    });
    return found;
  }

  // Calls onEntry(name, bytes) for each entry of a zip whose name passes `wanted`.
  // The zip's directory is read first, so archives written in any style work. Entries
  // are decompressed in batches, so the whole archive is never expanded at once.
  function forEachEntry(fflate, zipBytes, wanted, onEntry) {
    const names = [];
    fflate.unzipSync(zipBytes, {
      filter: (f) => { if (wanted(f.name)) names.push(f.name); return false; },
    });
    const BATCH = 300;
    for (let i = 0; i < names.length; i += BATCH) {
      const batch = new Set(names.slice(i, i + BATCH));
      const files = fflate.unzipSync(zipBytes, { filter: (f) => batch.has(f.name) });
      for (const name of batch) onEntry(name, files[name]);
    }
  }

  const pause = () => new Promise((resolve) => setTimeout(resolve, 0));
  const yearOf = (s) => new Date(s.startTimeLocal).getUTCFullYear();

  function makeRun(s, details) {
    const iso = new Date(s.startTimeLocal).toISOString();
    return {
      id: String(s.activityId),
      date: iso.slice(0, 10),                          // local date
      start: iso.slice(0, 19).replace("T", " "),       // local start time
      name: s.name || "",
      km: round(s.distance / 100000, 3),               // Garmin stores centimetres
      seconds: Math.round(s.duration / 1000),          // and milliseconds
      gain: details && details.track.length ? Math.round(elevationGain(details.track)) : 0,
      route: details && details.track.length ? downsample(details.track) : [],
      series: details ? details.series : null,
    };
  }

  // Converts the zip bytes of a Garmin account data export into the dashboard's data.
  // options.year limits the output to one year; options.onProgress(text) reports progress.
  async function convertGarminExport(zipBytes, options) {
    const opts = options || {};
    const report = opts.onProgress || (() => {});
    const fflate = root.fflate || (typeof require === "function" ? require("fflate") : null);
    if (!fflate) throw new Error("The zip reader did not load.");

    report("Reading the export...");
    const summaries = [];
    const innerZips = [];
    const isSummary = (n) => /DI-Connect-Fitness\/[^/]*_summarizedActivities\.json$/.test(n);
    const isInner = (n) => /DI-Connect-Uploaded-Files\/[^/]*\.zip$/.test(n);
    forEachEntry(fflate, zipBytes, (n) => isSummary(n) || isInner(n), (name, bytes) => {
      if (isSummary(name)) {
        for (const wrapper of JSON.parse(new TextDecoder().decode(bytes))) {
          summaries.push(...(wrapper.summarizedActivitiesExport || []));
        }
      } else if (isInner(name)) {
        innerZips.push({ name, bytes });
      }
    });

    const runSummaries = summaries
      .filter((s) => RUN_TYPES.includes(s.activityType) && (!opts.year || yearOf(s) === opts.year))
      .sort((a, b) => a.beginTimestamp - b.beginTimestamp);
    if (!runSummaries.length) throw new Error("No running activities found in this export.");
    const summaryStarts = runSummaries.map((s) => Math.floor(s.beginTimestamp / 1000));

    // Match each running FIT file to the summary that starts at the same time.
    const best = new Array(runSummaries.length).fill(null);   // {diff, details}
    let fitCount = 0;
    for (let z = 0; z < innerZips.length; z++) {
      report(`Reading activity files (${z + 1} of ${innerZips.length})...`);
      await pause();
      forEachEntry(fflate, innerZips[z].bytes, (n) => n.toLowerCase().endsWith(".fit"), (name, bytes) => {
        fitCount++;
        const session = sessionOf(bytes);
        if (!session || session.sport !== SPORT_RUNNING || session.start == null) return;
        const utc = session.start + FIT_EPOCH;
        const k = lowerBound(summaryStarts, utc);
        for (const i of [k - 1, k]) {
          if (i < 0 || i >= runSummaries.length) continue;
          const diff = Math.abs(summaryStarts[i] - utc);
          if (diff > MATCH_SECONDS) continue;
          if (best[i] && best[i].diff <= diff) continue;
          best[i] = { diff, details: detailsFromFit(bytes) };
        }
      });
    }

    report("Building the dashboard data...");
    const runs = runSummaries.map((s, i) => makeRun(s, best[i] ? best[i].details : null));
    runs.sort((a, b) => (a.start < b.start ? 1 : a.start > b.start ? -1 : 0));

    const latest = Number(runs[0].date.slice(0, 4));
    const earliest = Math.min(...runs.map((r) => Number(r.date.slice(0, 4))));
    const years = [];
    for (let y = latest; y >= earliest; y--) years.push(y);   // gaps show as disabled

    report(`Done: ${runs.length} runs.`);
    return { year: latest, years, runs, stats: { fitFiles: fitCount, matched: best.filter(Boolean).length } };
  }

  const api = { convertGarminExport };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.GarminConvert = api;
})(typeof self !== "undefined" ? self : globalThis);
