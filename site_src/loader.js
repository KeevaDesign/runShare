/* Hosted page loader. Reads the dropped file (the Garmin export zip, or a
   dashboard-data.json), starts the dashboard, and keeps a copy in this browser
   for 3 days so a refresh doesn't ask for the file again. Nothing leaves the browser. */
(function () {
  "use strict";
  const KEEP_MS = 3 * 24 * 60 * 60 * 1000;
  const DB_NAME = "runshare";
  const STORE = "kv";
  const KEY = "dashboard";

  const drop = document.getElementById("dropzone");
  const pick = document.getElementById("pick");
  const dropText = document.getElementById("dropText");
  const defaultText = dropText.textContent;

  // ---- Saved copy in this browser (IndexedDB). If storage is unavailable, the page still works.
  function openDb() {
    return new Promise((resolve, reject) => {
      const req = indexedDB.open(DB_NAME, 1);
      req.onupgradeneeded = () => req.result.createObjectStore(STORE);
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    });
  }

  async function dbRun(mode, action) {
    const db = await openDb();
    return new Promise((resolve, reject) => {
      const tx = db.transaction(STORE, mode);
      const req = action(tx.objectStore(STORE));
      tx.oncomplete = () => { db.close(); resolve(req ? req.result : undefined); };
      tx.onerror = () => reject(tx.error);
      tx.onabort = () => reject(tx.error);
    });
  }

  const loadSaved = () => dbRun("readonly", (s) => s.get(KEY));
  const saveData = (value) => dbRun("readwrite", (s) => s.put(value, KEY));
  const forgetData = () => dbRun("readwrite", (s) => s.delete(KEY));

  // ---- Start the dashboard with the data (same steps as before).
  function start(data) {
    if (!data || !Array.isArray(data.runs) || !data.year || !Array.isArray(data.years)) {
      alert("That file is not a dashboard-data.json from this tool.");
      return false;
    }
    window.__DASH__ = data;
    const year = String(data.year);
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    const nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    nodes.forEach((n) => { if (n.nodeValue.includes("__YEAR__")) n.nodeValue = n.nodeValue.replaceAll("__YEAR__", year); });
    document.title = document.title.replaceAll("__YEAR__", year);
    drop.remove();
    document.body.classList.remove("needs-data");
    const app = document.createElement("script");
    app.textContent = document.getElementById("app-src").textContent;
    document.body.appendChild(app);
    return true;
  }

  // A small line at the end of the page: when the copy expires, and a way to delete it now.
  function showNotice(savedAt) {
    const until = new Date(savedAt + KEEP_MS).toLocaleDateString(undefined, { day: "numeric", month: "short" });
    const bar = document.createElement("div");
    bar.style.cssText = "display:flex;gap:12px;align-items:center;justify-content:center;flex-wrap:wrap;" +
      "margin:28px 16px 36px;font:13px/1.4 -apple-system,system-ui,sans-serif;color:#9fb3a3";
    const text = document.createElement("span");
    text.textContent = "Saved in this browser until " + until + ".";
    const btn = document.createElement("button");
    btn.textContent = "Forget my data";
    btn.style.cssText = "padding:6px 14px;border-radius:999px;border:1px solid #3a4a3e;background:transparent;" +
      "color:#e8f0e8;font:inherit;cursor:pointer";
    btn.onclick = async () => {
      try { await forgetData(); } catch (e) { /* nothing saved, nothing to forget */ }
      location.reload();
    };
    bar.append(text, btn);
    document.body.appendChild(bar);
  }

  // Start with new data and keep a copy for 3 days.
  async function useNewData(data) {
    if (!start(data)) return;
    const savedAt = Date.now();
    try {
      await saveData({ savedAt, data });
      showNotice(savedAt);
    } catch (e) {
      // Storage unavailable (for example, some private browsing windows): the dashboard still works.
    }
  }

  async function readFile(file) {
    if (!file) return;
    try {
      let data;
      if (/\.zip$/i.test(file.name)) {
        const bytes = new Uint8Array(await file.arrayBuffer());
        data = await GarminConvert.convertGarminExport(bytes, { onProgress: (t) => { dropText.textContent = t; } });
      } else {
        data = JSON.parse(await file.text());
      }
      await useNewData(data);
    } catch (err) {
      dropText.textContent = defaultText;
      alert("Could not read that file. Use the zip Garmin emailed you, unchanged. (" + (err && err.message ? err.message : "unknown error") + ")");
    }
  }

  // On load: reuse a copy saved in the last 3 days, and delete an expired one.
  async function restoreSaved() {
    let saved = null;
    try { saved = await loadSaved(); } catch (e) { return; }
    if (!saved) return;
    if (Date.now() - saved.savedAt < KEEP_MS) {
      dropText.textContent = "Loading your saved data...";
      if (start(saved.data)) showNotice(saved.savedAt);
    } else {
      try { await forgetData(); } catch (e) { /* ignore */ }
    }
  }

  pick.addEventListener("change", () => readFile(pick.files[0]));
  drop.addEventListener("dragover", (e) => { e.preventDefault(); drop.classList.add("over"); });
  drop.addEventListener("dragleave", () => drop.classList.remove("over"));
  drop.addEventListener("drop", (e) => { e.preventDefault(); drop.classList.remove("over"); readFile(e.dataTransfer.files[0]); });
  restoreSaved();
})();
