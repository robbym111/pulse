#!/usr/bin/env python3
"""
app.py — local-first web UI for reddit-pulse.

    python3 app.py            # then open http://127.0.0.1:8000

Type an artist, it runs a full pulse in the background and renders the
time-bucketed reception dashboard when it's done. Everything stays on this
machine: your API keys, your X/TikTok sessions, your residential IP. Nothing
is exposed to the network — the server binds to 127.0.0.1 only.

Why stdlib and not a framework: the whole app is a handful of JSON endpoints
plus static dashboard files, and the project's rule is stdlib where practical,
no build step. One background worker runs one pulse at a time, so parallel
requests don't fight over Reddit's rate limit or the single X session.
"""

import glob
import json
import os
import queue
import re
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from query_utils import safe_filename

ROOT = os.path.dirname(os.path.abspath(__file__))
HISTORY_DB = os.path.join(ROOT, "pulse_history.db")
HOST, PORT = "127.0.0.1", 8000

# A full pulse spans a month so every time bucket (this week / 1–2 wk / 2–4 wk)
# has content; tune these if you want faster, shallower runs.
PULSE_ARGS = ["--since", "30d", "--time", "month",
              "--post-limit", "50", "--tweet-limit", "600", "--skip-tiktok"]

JOBS = {}                       # job_id -> {artist, status, created, ...}
JOBS_LOCK = threading.Lock()
WORK = queue.Queue()

_DASH_RE = re.compile(r"Dashboard:\s+(\S+_dashboard\.html)")
_PULLING_RE = re.compile(r"PULLING:\s+(\w+)")
_BATCH_RE = re.compile(r"Scoring batch (\d+)/(\d+)")
_SAFE_FILE = re.compile(r"pulse_.+_dashboard\.html")


# --- job running ------------------------------------------------------------

def _run_pulse(job_id):
    with JOBS_LOCK:
        job = JOBS[job_id]
        artist = job["artist"]
        job["status"] = "running"
        job["started"] = time.time()
    log_path = os.path.join(ROOT, f".job_{job_id}.log")
    with JOBS_LOCK:
        JOBS[job_id]["log_path"] = log_path

    # -u: unbuffered, so the log (and the live progress line in the UI) updates
    # as the pulse runs instead of only flushing at the end.
    cmd = [sys.executable, "-u", "combined_report.py", artist] + PULSE_ARGS
    with open(log_path, "w", encoding="utf-8") as lf:
        proc = subprocess.Popen(cmd, cwd=ROOT, stdout=lf, stderr=subprocess.STDOUT)
        with JOBS_LOCK:
            JOBS[job_id]["pid"] = proc.pid
        proc.wait()

    dash = None
    try:
        text = open(log_path, encoding="utf-8", errors="replace").read()
        m = _DASH_RE.search(text)
        if m and os.path.exists(os.path.join(ROOT, m.group(1))):
            dash = m.group(1)
    except OSError:
        pass

    with JOBS_LOCK:
        j = JOBS[job_id]
        j["ended"] = time.time()
        if proc.returncode == 0 and dash:
            j["status"] = "done"
            j["dashboard"] = dash
        else:
            j["status"] = "failed"


def _worker():
    while True:
        job_id = WORK.get()
        try:
            _run_pulse(job_id)
        except Exception as e:                       # never let the worker die
            with JOBS_LOCK:
                JOBS[job_id]["status"] = "failed"
                JOBS[job_id]["error"] = str(e)[:200]
        finally:
            WORK.task_done()


def _progress(job):
    """A short human line describing what the running pulse is doing now."""
    lp = job.get("log_path")
    if not lp or not os.path.exists(lp):
        return ""
    try:
        text = open(lp, encoding="utf-8", errors="replace").read()
    except OSError:
        return ""
    for marker in ("Writing combined brief", "Affinity Map", "Creator Discovery"):
        if marker in text:
            return marker
    srcs = _PULLING_RE.findall(text)
    batches = _BATCH_RE.findall(text)
    parts = []
    if srcs:
        parts.append("pulling " + srcs[-1].title())
    if batches:
        parts.append(f"scoring {batches[-1][0]}/{batches[-1][1]}")
    return " · ".join(parts)


# --- past runs --------------------------------------------------------------

def _dashboard_for(query):
    """Newest dashboard HTML on disk for a query, or '' if none."""
    cands = sorted(glob.glob(os.path.join(ROOT, f"pulse_{safe_filename(query)}_*_dashboard.html")),
                   key=os.path.getmtime)
    return os.path.basename(cands[-1]) if cands else ""


def _past_runs():
    if not os.path.exists(HISTORY_DB):
        return []
    con = sqlite3.connect(HISTORY_DB)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT query, generated_utc, n_items, avg_sentiment "
            "FROM runs ORDER BY generated_utc DESC LIMIT 50").fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()
    out, seen = [], set()
    for r in rows:
        q = r["query"]
        dash = _dashboard_for(q)
        if not dash or dash in seen:
            continue
        seen.add(dash)
        out.append({"query": q, "when": (r["generated_utc"] or "")[:16],
                    "items": r["n_items"], "sentiment": round(r["avg_sentiment"] or 0, 2),
                    "dashboard": dash})
    return out


# --- http -------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._send(200, INDEX_HTML, "text/html; charset=utf-8")
        if path == "/api/jobs":
            with JOBS_LOCK:
                js = [{"id": k, "artist": v["artist"], "status": v["status"],
                       "dashboard": v.get("dashboard", ""), "progress": _progress(v),
                       "started": v.get("started"), "error": v.get("error", "")}
                      for k, v in sorted(JOBS.items(), key=lambda kv: kv[1]["created"], reverse=True)]
            return self._send(200, json.dumps(js))
        if path == "/api/runs":
            return self._send(200, json.dumps(_past_runs()))
        if path.startswith("/runs/"):
            fn = os.path.basename(path[len("/runs/"):])
            fp = os.path.join(ROOT, fn)
            if not _SAFE_FILE.fullmatch(fn) or not os.path.exists(fp):
                return self._send(404, "not found", "text/plain")
            with open(fp, "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        return self._send(404, "not found", "text/plain")

    def do_POST(self):
        if urlparse(self.path).path != "/api/pulse":
            return self._send(404, "not found", "text/plain")
        n = int(self.headers.get("Content-Length") or 0)
        try:
            data = json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError:
            data = {}
        artist = (data.get("artist") or "").strip()
        if not artist:
            return self._send(400, json.dumps({"error": "artist required"}))
        job_id = str(int(time.time() * 1000))
        with JOBS_LOCK:
            JOBS[job_id] = {"artist": artist, "status": "queued", "created": time.time()}
        WORK.put(job_id)
        return self._send(200, json.dumps({"job_id": job_id}))


def main():
    threading.Thread(target=_worker, daemon=True).start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"\n  reddit-pulse  →  http://{HOST}:{PORT}   (Ctrl-C to stop)\n")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n  stopped.\n")


INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>reddit-pulse</title>
<style>
:root { color-scheme: light dark;
  --page:#f9f9f7; --surface:#fcfcfb; --ink:#0b0b0b; --ink-2:#52514e; --muted:#898781;
  --border:#e7e6e2; --accent:#2f6f4f; --pos:#2f8f5b; --bad:#c0392b; --chip:#efeee9; }
@media (prefers-color-scheme: dark) { :root:not([data-theme=light]) {
  --page:#111210; --surface:#191a17; --ink:#f3f2ee; --ink-2:#c7c6c0; --muted:#8f8e88;
  --border:#2b2c28; --accent:#6fcf97; --pos:#6fcf97; --bad:#e2756a; --chip:#23241f; } }
* { box-sizing:border-box; }
body { margin:0; background:var(--page); color:var(--ink);
  font:16px/1.5 ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; }
.wrap { max-width:860px; margin:0 auto; padding:40px 16px 80px; }
.eyebrow { text-transform:uppercase; letter-spacing:.08em; font-size:12px; color:var(--muted); }
h1 { font-size:34px; margin:4px 0 6px; letter-spacing:-.02em; }
.sub { color:var(--ink-2); margin:0 0 24px; }
form { display:flex; gap:10px; margin:0 0 10px; flex-wrap:wrap; }
input[type=text] { flex:1; min-width:220px; font-size:17px; padding:13px 15px; border-radius:12px;
  border:1px solid var(--border); background:var(--surface); color:var(--ink); }
input[type=text]:focus { outline:2px solid var(--accent); outline-offset:1px; }
button { font-size:16px; font-weight:600; padding:13px 20px; border-radius:12px; cursor:pointer;
  border:1px solid var(--accent); background:var(--accent); color:#fff; }
button:disabled { opacity:.5; cursor:default; }
.hint { color:var(--muted); font-size:13px; margin:0 0 30px; }
h2 { font-size:15px; text-transform:uppercase; letter-spacing:.06em; color:var(--muted); margin:28px 0 10px; }
.card { background:var(--surface); border:1px solid var(--border); border-radius:14px;
  padding:14px 16px; margin-bottom:10px; display:flex; align-items:center; gap:14px; }
.card .main { flex:1; min-width:0; }
.card .name { font-weight:600; font-size:17px; }
.card .meta { color:var(--muted); font-size:13px; margin-top:2px; }
.dot { width:9px; height:9px; border-radius:50%; flex:none; }
.d-running { background:#e0a800; } .d-queued { background:var(--muted); }
.d-done { background:var(--pos); } .d-failed { background:var(--bad); }
.spin { animation:sp 1s linear infinite; } @keyframes sp { to { transform:rotate(360deg); } }
a.btn { text-decoration:none; font-size:14px; font-weight:600; padding:8px 14px; border-radius:10px;
  border:1px solid var(--border); background:var(--chip); color:var(--ink); white-space:nowrap; }
a.btn:hover { border-color:var(--accent); }
.empty { color:var(--muted); font-size:14px; padding:6px 2px; }
.viewer { margin-top:28px; }
.viewer iframe { width:100%; height:78vh; border:1px solid var(--border); border-radius:14px; background:var(--surface); }
.viewer .bar { display:flex; justify-content:space-between; align-items:center; margin-bottom:8px; }
.closex { cursor:pointer; color:var(--muted); font-size:14px; background:none; border:none; }
footer { color:var(--muted); font-size:13px; margin-top:50px; }
</style>
</head>
<body>
<div class="wrap">
  <div class="eyebrow">reddit-pulse</div>
  <h1>Audience reception</h1>
  <p class="sub">What fans are saying right now — across Reddit, YouTube and X, bucketed by recent time so new talk never gets buried under old.</p>

  <form id="f">
    <input type="text" id="artist" placeholder='Search an artist, song, or album — e.g.  phoebe bridgers "lost boys"' autocomplete="off" autofocus>
    <button type="submit" id="go">Run pulse</button>
  </form>
  <p class="hint">A full pulse takes ~20–40 min (it scrapes and scores thousands of posts). It runs in the background — leave this open and the dashboard appears below when it's ready.</p>

  <h2>Running now</h2>
  <div id="jobs"><div class="empty">Nothing running. Search an artist above to start.</div></div>

  <h2>Recent reports</h2>
  <div id="runs"><div class="empty">No past runs yet.</div></div>

  <div class="viewer" id="viewer" hidden>
    <div class="bar"><h2 id="vTitle" style="margin:0"></h2><button class="closex" id="vClose">✕ close</button></div>
    <iframe id="vFrame" title="dashboard"></iframe>
  </div>

  <footer>Local only — nothing leaves this machine. Sentiment &amp; synthesis by Claude; data from public posts.</footer>
</div>

<script>
const $ = (id) => document.getElementById(id);
const esc = (s) => { const d = document.createElement("div"); d.textContent = s == null ? "" : String(s); return d.innerHTML; };

function sentWord(s) { return s >= 0.3 ? "warm" : s <= -0.2 ? "sour" : "mixed"; }

function openDash(file, title) {
  $("vTitle").textContent = title;
  $("vFrame").src = "/runs/" + encodeURIComponent(file);
  $("viewer").hidden = false;
  $("viewer").scrollIntoView({ behavior: "smooth" });
}
$("vClose").onclick = () => { $("viewer").hidden = true; $("vFrame").src = "about:blank"; };

async function refresh() {
  try {
    const [jobs, runs] = await Promise.all([
      fetch("/api/jobs").then(r => r.json()),
      fetch("/api/runs").then(r => r.json()),
    ]);
    renderJobs(jobs);
    renderRuns(runs);
  } catch (e) { /* server restarting; ignore */ }
}

function renderJobs(jobs) {
  const active = jobs.filter(j => j.status === "running" || j.status === "queued");
  const recent = jobs.filter(j => j.status === "done" || j.status === "failed").slice(0, 4);
  const host = $("jobs");
  if (!active.length && !recent.length) {
    host.innerHTML = '<div class="empty">Nothing running. Search an artist above to start.</div>';
    return;
  }
  host.innerHTML = "";
  [...active, ...recent].forEach(j => {
    const row = document.createElement("div");
    row.className = "card";
    const cls = "d-" + j.status;
    const spin = j.status === "running" ? " spin" : "";
    let meta = j.status === "queued" ? "waiting for the current pulse to finish"
      : j.status === "running" ? (j.progress || "starting…")
      : j.status === "failed" ? "failed — check the terminal log"
      : "ready";
    row.innerHTML =
      '<span class="dot ' + cls + spin + '"></span>' +
      '<div class="main"><div class="name">' + esc(j.artist) + '</div>' +
      '<div class="meta">' + esc(j.status) + ' · ' + esc(meta) + '</div></div>';
    if (j.status === "done" && j.dashboard) {
      const a = document.createElement("a");
      a.className = "btn"; a.textContent = "Open";
      a.href = "#"; a.onclick = (e) => { e.preventDefault(); openDash(j.dashboard, j.artist); };
      row.appendChild(a);
    }
    host.appendChild(row);
  });
}

function renderRuns(runs) {
  const host = $("runs");
  if (!runs.length) { host.innerHTML = '<div class="empty">No past runs yet.</div>'; return; }
  host.innerHTML = "";
  runs.forEach(r => {
    const row = document.createElement("div");
    row.className = "card";
    row.innerHTML =
      '<div class="main"><div class="name">' + esc(r.query) + '</div>' +
      '<div class="meta">' + esc(r.when) + ' · ' + esc(r.items) + ' posts · ' +
      (r.sentiment >= 0 ? "+" : "") + esc(r.sentiment) + ' ' + sentWord(r.sentiment) + '</div></div>';
    if (r.dashboard) {
      const a = document.createElement("a");
      a.className = "btn"; a.textContent = "Open";
      a.href = "#"; a.onclick = (e) => { e.preventDefault(); openDash(r.dashboard, r.query); };
      row.appendChild(a);
    }
    host.appendChild(row);
  });
}

$("f").onsubmit = async (e) => {
  e.preventDefault();
  const artist = $("artist").value.trim();
  if (!artist) return;
  $("go").disabled = true;
  try {
    await fetch("/api/pulse", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ artist }) });
    $("artist").value = "";
  } finally { $("go").disabled = false; }
  refresh();
};

refresh();
setInterval(refresh, 3000);
</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
