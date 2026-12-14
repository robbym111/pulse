"""
app.py — a local search page for pulse.

    python3 app.py            # then open http://127.0.0.1:8000

Type any artist, song, album or tour (Google-style, quotes for exact phrases),
pick a time window, depth and platforms, and it runs combined_report.py in the
background, shows live progress, and opens the finished dashboard. The landing
page also lists every earlier run (from pulse_history.db plus any dashboards in
this folder), searchable by query, date or platform.

Runs are queued and go one at a time, so parallel searches don't fight over
Reddit's rate limit or the single X session. The default window is 30 days so
every time bucket on the dashboard (this week / 1-2 wk / 2-4 wk) has content.

Stdlib only. It binds to 127.0.0.1, so only this computer can open it (and your
keys, X/TikTok sessions and residential IP stay where scraping works). The query
goes to combined_report.py as a plain argument, never through a shell. Runs
write to this folder exactly as when you run combined_report.py by hand; their
logs go to runs/.
"""

import argparse
import glob
import html
import json
import os
import queue
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
RUN_DIR = os.path.join(HERE, "runs")
DB = os.path.join(HERE, "pulse_history.db")

WINDOWS = {  # label -> (--since, --time)
    "24h": ("1d", "day"), "3d": ("3d", "week"), "7d": ("7d", "week"), "30d": ("30d", "month"),
}
DEPTHS = {  # label -> limits (quick ≈ 5 min, standard ≈ 20, deep ≈ 45+)
    "quick": ["--post-limit", "5", "--comments-per-post", "10", "--tweet-limit", "50",
              "--tiktok-videos", "5", "--tiktok-comments", "10", "--tiktok-max-sounds", "1"],
    "standard": ["--post-limit", "25", "--comments-per-post", "30", "--tweet-limit", "200",
                 "--tiktok-videos", "20", "--tiktok-comments", "30"],
    "deep": ["--post-limit", "50", "--comments-per-post", "50", "--tweet-limit", "400",
             "--tiktok-videos", "30", "--tiktok-comments", "40", "--editorial-articles", "40"],
}
PLATFORMS = [("reddit", "Reddit"), ("youtube", "YouTube"), ("twitter", "X"),
             ("tiktok", "TikTok"), ("editorial", "Music press")]
DEFAULT_SUBS = "indieheads,popheads,LetsTalkMusic,indie_rock,Music"

RUNS = {}            # run id -> dict(cmd, proc, query, log, queued, started, ...)
LOCK = threading.Lock()
WORK = queue.Queue()  # one worker drains it, so pulses run one at a time


# --------------------------------------------------------------------------
# Runs
# --------------------------------------------------------------------------

def start_run(form):
    query = (form.get("q") or "").strip()[:200]
    if not query:
        raise ValueError("Type an artist, song, album or tour.")
    since, time_filter = WINDOWS.get(form.get("window"), WINDOWS["30d"])
    depth = form.get("depth") if form.get("depth") in DEPTHS else "standard"
    chosen = {p for p, _ in PLATFORMS if form.get("p_" + p)}
    if not chosen:
        raise ValueError("Pick at least one platform.")
    subs = re.sub(r"[^A-Za-z0-9_,]", "", form.get("subs") or "") or DEFAULT_SUBS

    cmd = [sys.executable, "-u", os.path.join(HERE, "combined_report.py"), query,
           "--since", since, "--time", time_filter, "--subreddits", subs, *DEPTHS[depth]]
    cmd += [f"--skip-{p}" for p, _ in PLATFORMS if p not in chosen]

    os.makedirs(RUN_DIR, exist_ok=True)
    rid = uuid.uuid4().hex[:10]
    with LOCK:
        RUNS[rid] = {"cmd": cmd, "proc": None, "query": query,
                     "log": os.path.join(RUN_DIR, f"{rid}.log"), "queued": time.time(),
                     "started": None, "window": form.get("window") or "30d", "depth": depth,
                     "platforms": [label for p, label in PLATFORMS if p in chosen]}
    WORK.put(rid)
    return rid


def _worker():
    while True:
        rid = WORK.get()
        with LOCK:
            r = RUNS[rid]
        try:
            with open(r["log"], "w", encoding="utf-8") as log:
                # Own session, so stopping the app (Ctrl+C) doesn't kill the run
                # in progress; it finishes and shows up in the library.
                proc = subprocess.Popen(r["cmd"], cwd=HERE, stdout=log,
                                        stderr=subprocess.STDOUT, start_new_session=True)
                with LOCK:
                    r["proc"], r["started"] = proc, time.time()
                proc.wait()
        except Exception as e:  # never let the worker die
            with open(r["log"], "a", encoding="utf-8") as log:
                log.write(f"\n(app could not run this pulse: {e})\n")
            with LOCK:
                r["error"] = True
        finally:
            WORK.task_done()


def _tail(path, n=14):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = [l.rstrip() for l in f.read().splitlines() if l.strip()]
        return lines[-n:]
    except OSError:
        return []


def run_status(rid):
    with LOCK:
        r = RUNS.get(rid)
    if not r:
        return None
    if r["proc"] is None and not r.get("error"):
        ahead = sum(1 for x in RUNS.values() if x["proc"] is None and x["queued"] < r["queued"]
                    and not x.get("error"))
        return {"id": rid, "query": r["query"], "state": "queued", "ahead": ahead,
                "elapsed": int(time.time() - r["queued"]), "dashboard": None,
                "platforms": r["platforms"], "window": r["window"], "depth": r["depth"], "log": []}
    code = r["proc"].poll() if r["proc"] else 1
    dash = None
    try:
        with open(r["log"], encoding="utf-8", errors="replace") as f:
            m = re.search(r"✓ Dashboard:\s+(\S+_dashboard\.html)", f.read())
            dash = os.path.basename(m.group(1)) if m else None
    except OSError:
        pass
    state = "running" if code is None else ("done" if dash else "failed")
    return {"id": rid, "query": r["query"], "state": state,
            "elapsed": int(time.time() - (r["started"] or r["queued"])), "dashboard": dash,
            "platforms": r["platforms"], "window": r["window"], "depth": r["depth"],
            "log": _tail(r["log"])}


# --------------------------------------------------------------------------
# Library of past runs
# --------------------------------------------------------------------------

def library():
    """Every past run with a dashboard, newest first."""
    out, seen = [], set()
    if os.path.exists(DB):
        try:
            con = sqlite3.connect(DB)
            for rid, q, gen, n, avg, sources, jp in con.execute(
                    "SELECT run_id, query, generated_utc, n_items, avg_sentiment, sources, json_path "
                    "FROM runs ORDER BY generated_utc DESC"):
                dash = (jp or "")[:-5] + "_dashboard.html" if jp else ""
                if dash and os.path.exists(os.path.join(HERE, dash)):
                    seen.add(dash)
                    out.append({"query": q, "date": (gen or "")[:16].replace("T", " "),
                                "items": n, "sentiment": avg, "sources": sources or "",
                                "dashboard": dash})
            con.close()
        except sqlite3.Error:
            pass
    for path in sorted(glob.glob(os.path.join(HERE, "pulse_*_dashboard.html")),
                       key=os.path.getmtime, reverse=True):
        name = os.path.basename(path)
        if name in seen:
            continue
        m = re.match(r"pulse_(.+)_(\d{8})_(\d{4})_dashboard\.html$", name)
        out.append({"query": re.sub(r"\s+", " ", (m.group(1) if m else name).replace("_", " ")).strip(),
                    "date": (f"{m.group(2)[:4]}-{m.group(2)[4:6]}-{m.group(2)[6:]} "
                             f"{m.group(3)[:2]}:{m.group(3)[2:]}") if m else "",
                    "items": None, "sentiment": None, "sources": "", "dashboard": name})
    out.sort(key=lambda r: r["date"], reverse=True)
    return out


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # keep the terminal quiet
        pass

    def _send(self, code, body, ctype="text/html; charset=utf-8"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/":
            return self._send(200, page())
        if u.path == "/api/library":
            return self._send(200, json.dumps(library()), "application/json")
        if u.path.startswith("/api/run/"):
            st = run_status(u.path.rsplit("/", 1)[-1])
            return self._send(200 if st else 404, json.dumps(st), "application/json")
        if u.path == "/api/active":
            with LOCK:
                ids = list(RUNS)
            return self._send(200, json.dumps([s for s in map(run_status, ids)
                                              if s and s["state"] in ("running", "queued")]),
                              "application/json")
        m = re.fullmatch(r"/d/(pulse_[\w\-]+_dashboard\.html)", u.path)
        if m and os.path.exists(os.path.join(HERE, m.group(1))):
            with open(os.path.join(HERE, m.group(1)), "rb") as f:
                return self._send(200, f.read())
        return self._send(404, "Not found", "text/plain")

    def do_POST(self):
        if urlparse(self.path).path != "/api/run":
            return self._send(404, "Not found", "text/plain")
        # Only accept same-origin form posts: blocks other websites from starting runs.
        origin = self.headers.get("Origin", "")
        if origin and not re.fullmatch(r"http://(localhost|127\.0\.0\.1):\d+", origin):
            return self._send(403, json.dumps({"error": "Forbidden"}), "application/json")
        n = min(int(self.headers.get("Content-Length") or 0), 10_000)
        form = {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode("utf-8")).items()}
        try:
            rid = start_run(form)
        except ValueError as e:
            return self._send(400, json.dumps({"error": str(e)}), "application/json")
        return self._send(200, json.dumps({"id": rid}), "application/json")


def page():
    opts = "".join(
        f'<label class="pchip"><input type="checkbox" name="p_{p}"{"" if p == "tiktok" else " checked"}> '
        f'{html.escape(l)}</label>'
        for p, l in PLATFORMS)
    return PAGE.replace("__PLATFORMS__", opts).replace("__SUBS__", html.escape(DEFAULT_SUBS))


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Pulse Search</title>
<style>
:root {
  color-scheme: light;
  --page: #f9f9f7; --surface: #fcfcfb; --ink: #0b0b0b; --ink-2: #52514e; --muted: #898781;
  --grid: #e1e0d9; --border: rgba(11,11,11,0.10); --accent: #2a78d6; --accent-ink: #ffffff;
  --chip: #efeee9; --good: #006300; --bad: #b32d2d; --wash: rgba(42,120,214,0.08);
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    color-scheme: dark;
    --page: #0d0d0d; --surface: #1a1a19; --ink: #ffffff; --ink-2: #c3c2b7; --muted: #898781;
    --grid: #2c2c2a; --border: rgba(255,255,255,0.10); --accent: #3987e5; --accent-ink: #ffffff;
    --chip: #262624; --good: #0ca30c; --bad: #f08a8a; --wash: rgba(57,135,229,0.12);
  }
}
:root[data-theme="dark"] {
  color-scheme: dark;
  --page: #0d0d0d; --surface: #1a1a19; --ink: #ffffff; --ink-2: #c3c2b7; --muted: #898781;
  --grid: #2c2c2a; --border: rgba(255,255,255,0.10); --accent: #3987e5; --accent-ink: #ffffff;
  --chip: #262624; --good: #0ca30c; --bad: #f08a8a; --wash: rgba(57,135,229,0.12);
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--page); color: var(--ink);
  font: 15px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }
.wrap { max-width: 960px; margin: 0 auto; padding: 56px 16px 72px; }
.top { display: flex; justify-content: space-between; align-items: center; gap: 12px; }
.eyebrow { color: var(--muted); font-size: 13px; letter-spacing: .04em; text-transform: uppercase; }
button.theme { white-space: nowrap; background: var(--surface); color: var(--ink-2); border: 1px solid var(--border);
  border-radius: 8px; padding: 6px 12px; font: inherit; font-size: 13px; cursor: pointer; }
h1 { font-size: 44px; line-height: 1.1; margin: 18px 0 8px; letter-spacing: -.02em; font-weight: 750; }
.lede { color: var(--ink-2); font-size: 17px; margin: 0 0 28px; max-width: 620px; }
form.search { background: var(--surface); border: 1px solid var(--border); border-radius: 18px; padding: 18px; }
.bar { display: flex; gap: 10px; }
.bar input { flex: 1; min-width: 0; font: inherit; font-size: 19px; padding: 14px 16px; border-radius: 12px;
  border: 1px solid var(--border); background: var(--page); color: var(--ink); }
.bar input:focus, select:focus, .subs input:focus { outline: 2px solid var(--accent); outline-offset: 1px; }
.go { font: inherit; font-size: 16px; font-weight: 600; padding: 0 22px; border-radius: 12px; border: 0;
  background: var(--accent); color: var(--accent-ink); cursor: pointer; }
.go:disabled { opacity: .55; cursor: default; }
.hint { color: var(--muted); font-size: 13px; margin: 10px 2px 0; }
.opts { display: flex; flex-wrap: wrap; gap: 14px 22px; margin-top: 16px; align-items: center; }
.opt { display: flex; align-items: center; gap: 8px; color: var(--ink-2); font-size: 14px; }
select, .subs input { font: inherit; font-size: 14px; padding: 6px 10px; border-radius: 8px;
  border: 1px solid var(--border); background: var(--page); color: var(--ink); }
.pchips { display: flex; flex-wrap: wrap; gap: 8px; }
.pchip { display: inline-flex; align-items: center; gap: 6px; padding: 5px 12px; border-radius: 999px;
  border: 1px solid var(--border); background: var(--page); font-size: 14px; color: var(--ink-2); cursor: pointer; }
.pchip:has(input:checked) { background: var(--wash); border-color: var(--accent); color: var(--ink); }
.pchip input { accent-color: var(--accent); margin: 0; }
details.more { margin-top: 12px; } details.more summary { color: var(--muted); font-size: 13px; cursor: pointer; }
.subs { display: flex; gap: 8px; align-items: center; margin-top: 10px; color: var(--ink-2); font-size: 14px; flex-wrap: wrap; }
.subs input { flex: 1; min-width: 220px; }
.err { color: var(--bad); font-size: 14px; margin: 10px 2px 0; min-height: 1px; }
h2 { font-size: 20px; margin: 48px 0 6px; font-weight: 650; }
.note { color: var(--muted); font-size: 13px; margin: 0 0 14px; }
.card { background: var(--surface); border: 1px solid var(--border); border-radius: 14px; padding: 16px 18px; }
.run { display: grid; gap: 10px; margin-bottom: 12px; }
.run .head { display: flex; justify-content: space-between; gap: 12px; flex-wrap: wrap; align-items: baseline; }
.run .q { font-size: 18px; font-weight: 650; }
.run .meta { color: var(--muted); font-size: 13px; }
.pulse { display: inline-block; width: 8px; height: 8px; border-radius: 50%; background: var(--accent);
  margin-right: 8px; animation: blink 1.2s ease-in-out infinite; vertical-align: 1px; }
@keyframes blink { 50% { opacity: .25; } }
@media (prefers-reduced-motion: reduce) { .pulse { animation: none; } }
pre.log { margin: 0; background: var(--page); border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px;
  font: 12px/1.5 ui-monospace, SFMono-Regular, Menlo, monospace; color: var(--ink-2); max-height: 220px; overflow: auto; white-space: pre-wrap; }
.open { display: inline-block; font-weight: 600; background: var(--accent); color: var(--accent-ink); text-decoration: none;
  padding: 8px 16px; border-radius: 10px; }
.failed { color: var(--bad); font-weight: 600; }
.filter { width: 100%; font: inherit; padding: 10px 14px; border-radius: 10px; border: 1px solid var(--border);
  background: var(--surface); color: var(--ink); margin-bottom: 12px; }
.lib { display: grid; gap: 10px; grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); }
a.item { display: block; text-decoration: none; color: inherit; background: var(--surface); border: 1px solid var(--border);
  border-radius: 14px; padding: 14px 16px; transition: border-color .15s; }
a.item:hover, a.item:focus { border-color: var(--accent); outline: none; }
a.item .q { font-weight: 650; font-size: 16px; margin-bottom: 4px; overflow-wrap: anywhere; }
a.item .row { display: flex; gap: 10px; color: var(--muted); font-size: 13px; flex-wrap: wrap; align-items: center; }
.tag { font-size: 12px; padding: 1px 8px; border-radius: 999px; background: var(--chip); color: var(--ink-2); }
.sent { font-weight: 600; font-variant-numeric: tabular-nums; }
.good { color: var(--good); } .bad { color: var(--bad); }
.empty { color: var(--muted); }
@media (max-width: 560px) { h1 { font-size: 34px; } .bar { flex-direction: column; } .go { padding: 12px; } }
</style>
</head>
<body>
<div class="wrap">
  <div class="top"><div class="eyebrow">Pulse</div><button class="theme" id="themeBtn" type="button">Dark mode</button></div>
  <h1>What are fans saying?</h1>
  <p class="lede">Search any artist, song, album or tour. Pulse reads Reddit, YouTube, X, TikTok and the music press, then builds a dashboard.</p>

  <form class="search" id="form" autocomplete="off">
    <div class="bar">
      <input name="q" id="q" placeholder='e.g. phoebe bridgers "lost boys"' aria-label="Artist, song, album or tour" required>
      <button class="go" id="go" type="submit">Run pulse</button>
    </div>
    <p class="hint">Put song or album titles in quotes so other "Lost Boys" don't sneak in.</p>
    <div class="opts">
      <label class="opt">Window
        <select name="window"><option value="24h">Last 24 hours</option><option value="3d">Last 3 days</option>
          <option value="7d">Last 7 days</option><option value="30d" selected>Last 30 days</option></select></label>
      <label class="opt">Depth
        <select name="depth"><option value="quick">Quick · ~5 min</option>
          <option value="standard" selected>Standard · ~20 min</option><option value="deep">Deep · 45+ min</option></select></label>
      <div class="pchips" role="group" aria-label="Platforms">__PLATFORMS__</div>
    </div>
    <details class="more"><summary>Subreddits</summary>
      <div class="subs">r/ <input name="subs" value="__SUBS__" aria-label="Subreddits, comma-separated"></div>
    </details>
    <p class="err" id="err" role="alert"></p>
  </form>

  <section id="activeSec" hidden>
    <h2>This session's runs</h2>
    <p class="note">Runs go one at a time, in order. You can close this page; they keep going and land in the library.</p>
    <div id="active"></div>
  </section>

  <h2>Library</h2>
  <p class="note">Every pulse you've run. Filter by artist, date or platform.</p>
  <input class="filter" id="filter" placeholder="Filter: artist, song, date, platform…" aria-label="Filter library">
  <div class="lib" id="lib"></div>
</div>
<script>
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  function el(tag, attrs, ...kids) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) { if (k === "class") n.className = v; else n.setAttribute(k, v); }
    for (const k of kids.flat()) if (k != null && k !== false) n.append(k.nodeType ? k : document.createTextNode(String(k)));
    return n;
  }
  const root = document.documentElement;
  const isDark = () => root.dataset.theme ? root.dataset.theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
  const syncBtn = () => { $("themeBtn").textContent = isDark() ? "Light mode" : "Dark mode"; };
  try { const t = localStorage.getItem("pulse-theme"); if (t) root.dataset.theme = t; } catch (e) {}
  $("themeBtn").onclick = () => { root.dataset.theme = isDark() ? "light" : "dark";
    try { localStorage.setItem("pulse-theme", root.dataset.theme); } catch (e) {} syncBtn(); };
  syncBtn();

  const mins = (s) => s < 60 ? s + "s" : Math.floor(s / 60) + "m " + String(s % 60).padStart(2, "0") + "s";
  const sgn = (n) => (n > 0 ? "+" : n < 0 ? "−" : "") + Math.abs(n).toFixed(2);

  // ---- start a run
  $("form").addEventListener("submit", async (e) => {
    e.preventDefault();
    $("err").textContent = ""; $("go").disabled = true;
    try {
      const r = await fetch("/api/run", { method: "POST", body: new URLSearchParams(new FormData($("form"))) });
      const j = await r.json();
      if (!r.ok) throw new Error(j.error || "Couldn't start the run.");
      track(j.id); $("q").value = "";
    } catch (err) { $("err").textContent = err.message; }
    finally { $("go").disabled = false; }
  });

  // ---- live runs
  const tracked = new Map();
  function track(id) {
    if (tracked.has(id)) return;
    const card = el("div", { class: "card run" });
    tracked.set(id, card); $("active").prepend(card); $("activeSec").hidden = false;
    poll(id);
  }
  async function poll(id) {
    const card = tracked.get(id);
    let st;
    try { const r = await fetch("/api/run/" + id); st = await r.json(); } catch (e) { setTimeout(() => poll(id), 4000); return; }
    if (!st) return;
    const head = el("div", { class: "head" },
      el("div", {}, st.state === "running" ? el("span", { class: "pulse", "aria-hidden": "true" }) : null, el("span", { class: "q" }, st.query),
        st.state === "queued" ? el("span", { class: "meta", style: "margin-left:10px" }, st.ahead ? `queued · ${st.ahead} ahead` : "up next") : null),
      el("div", { class: "meta" }, `${st.platforms.join(", ")} · ${st.window} · ${st.depth} · ${mins(st.elapsed)}`));
    const kids = [head];
    if (st.state === "done") {
      kids.push(el("div", {}, el("a", { class: "open", href: "/d/" + st.dashboard, target: "_blank", rel: "noopener" }, "Open dashboard ↗")));
      loadLibrary();
    } else if (st.state === "failed") {
      kids.push(el("div", { class: "failed" }, "This run stopped without a dashboard. The last lines of its log:"));
    }
    if (st.state === "running" || st.state === "failed") kids.push(el("pre", { class: "log" }, st.log.join("\n") || "Starting…"));
    card.replaceChildren(...kids);
    if (st.state === "running" || st.state === "queued") setTimeout(() => poll(id), 3000);
  }

  // ---- library
  let LIB = [];
  async function loadLibrary() {
    try { LIB = await (await fetch("/api/library")).json(); } catch (e) { LIB = []; }
    renderLib();
  }
  function renderLib() {
    const f = $("filter").value.trim().toLowerCase();
    const rows = LIB.filter((r) => !f || [r.query, r.date, r.sources].join(" ").toLowerCase().includes(f));
    const host = $("lib");
    if (!rows.length) { host.replaceChildren(el("p", { class: "empty" }, LIB.length ? "No runs match that filter." : "No runs yet. Search an artist above.")); return; }
    host.replaceChildren(...rows.map((r) => el("a", { class: "item", href: "/d/" + r.dashboard, target: "_blank", rel: "noopener" },
      el("div", { class: "q" }, r.query),
      el("div", { class: "row" },
        el("span", {}, r.date),
        r.items != null ? el("span", {}, r.items.toLocaleString() + " posts") : null,
        r.sentiment != null ? el("span", { class: "sent " + (r.sentiment >= 0.3 ? "good" : r.sentiment <= -0.2 ? "bad" : "") }, sgn(r.sentiment)) : null),
      r.sources ? el("div", { class: "row", style: "margin-top:8px" }, r.sources.split(",").map((s) => el("span", { class: "tag" }, s))) : null)));
  }
  $("filter").addEventListener("input", renderLib);

  // Pick up runs already going (e.g. after a page reload).
  fetch("/api/active").then((r) => r.json()).then((xs) => xs.forEach((s) => track(s.id))).catch(() => {});
  loadLibrary();
})();
</script>
</body>
</html>
"""


def main():
    p = argparse.ArgumentParser(description="Local search page for pulse.")
    p.add_argument("--port", type=int, default=8000)
    args = p.parse_args()
    threading.Thread(target=_worker, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"\n  reddit-pulse  →  http://127.0.0.1:{args.port}   (Ctrl-C to stop)\n")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n  Stopped.")


if __name__ == "__main__":
    main()
