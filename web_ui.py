#!/usr/bin/env python3
"""
web_ui.py — standalone landscape web player view (Megadesk "Obsidian Jet Black").

A second, independent display for a computer/phone browser. It is NOT a mirror of
the 480x800 device screen: it fetches the running player's state over HTTP and draws
its own wide two-column UI, and it can drive playback (pick a track, play/pause,
next/prev) by posting events back into the pygame loop.

Served on :8090 by a daemon thread started from main.py (part of musicplayer.service).
Control events are posted as pygame USEREVENTs so they run in the main thread.
"""
import json
import logging
import mimetypes
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pygame

log = logging.getLogger("webui")
PORT = 8090
_app = None   # the MusicPlayer instance


# ── Live state snapshot (read in the HTTP thread; plain reads are GIL-safe) ──────
def _state_dict() -> dict:
    a = _app
    if a is None:
        return {"state": "boot"}
    info   = getattr(a, "album_info", {}) or {}
    tracks = getattr(a, "tracklist", []) or []
    out_tracks = []
    for i, t in enumerate(tracks):
        out_tracks.append({
            "num":   t.get("num", i + 1),
            "title": t.get("title", f"Track {i + 1}"),
            "dur":   str(t.get("duration", "")),
        })
    return {
        "state":    getattr(a, "state", ""),
        "source":   getattr(a, "source", None),
        "playing":  getattr(a, "state", "") == "playback" and not getattr(a, "paused", False),
        "paused":   bool(getattr(a, "paused", False)),
        "artist":   info.get("artist", ""),
        "album":    info.get("album", ""),
        "year":     str(info.get("year", "")),
        "has_art":  bool(info.get("art_path")),
        "current":  int(getattr(a, "current_track", 0)),
        "position": float(getattr(a, "_playback_pos", 0.0)),
        "duration": float(getattr(a, "_playback_dur", 0.0)),
        "tracks":   out_tracks,
    }


def _post_cmd(action: str, index: int = -1):
    """Hand the command to the main thread via the pygame event queue."""
    try:
        pygame.event.post(pygame.event.Event(
            pygame.USEREVENT, fn=_app._web_cmd, args=(action, index)))
    except Exception as e:
        log.error("post cmd failed: %s", e)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass   # quiet

    def _send(self, code, body: bytes, ctype="application/json", cache=False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")   # let Megadesk fetch cross-origin
        if not cache:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        # CORS preflight for POST /api/cmd with a JSON content-type
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/api/state":
            self._send(200, json.dumps(_state_dict()).encode("utf-8"))
        elif path == "/art":
            info = getattr(_app, "album_info", {}) or {}
            p = info.get("art_path")
            if p:
                try:
                    with open(p, "rb") as f:
                        data = f.read()
                    ctype = mimetypes.guess_type(p)[0] or "image/jpeg"
                    self._send(200, data, ctype, cache=True)
                    return
                except Exception as e:
                    log.debug("art read failed: %s", e)
            self._send(404, b"no art")
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self):
        if self.path.split("?", 1)[0] != "/api/cmd":
            self._send(404, b"not found", "text/plain")
            return
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            body = {}
        action = str(body.get("action", ""))
        index  = int(body.get("index", -1))
        if action:
            _post_cmd(action, index)
        self._send(200, b'{"ok":true}')


def start(app):
    """Start the web UI server in a daemon thread."""
    global _app
    _app = app
    try:
        srv = ThreadingHTTPServer(("0.0.0.0", PORT), _Handler)
    except Exception as e:
        log.error("web UI could not bind :%d — %s", PORT, e)
        return
    t = threading.Thread(target=srv.serve_forever, name="web_ui", daemon=True)
    t.start()
    log.info("Web UI on http://0.0.0.0:%d", PORT)


# ── The page (served by our own server, so full HTML + Google Fonts are fine) ───
PAGE = r"""<!doctype html>
<html lang="fi"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>HiFiBerry</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Instrument+Sans:wght@400;500;600;700&family=Wix+Madefor+Display:wght@500;600;700&family=Spline+Sans+Mono:wght@400;500&display=swap" rel="stylesheet">
<style>
:root{
  --bg:#0A0A0D; --panel:#0D0D11; --rail:#111116; --hover:#1E1E26;
  --line:#24242E; --text:#F0F0F4; --muted:#A6A6B2; --accent:#EAEAEF; --accent-text:#0B0B0E;
  --pulse-1:#ff5fa8; --pulse-2:#b48cff;
  --radius:8px; --radius-lg:12px;
  --font:"Instrument Sans","Segoe UI",system-ui,sans-serif;
  --head:"Wix Madefor Display",var(--font);
  --mono:"Spline Sans Mono",Consolas,monospace;
  color-scheme:dark;
}
*{box-sizing:border-box}
[hidden]{display:none!important}
html,body{height:100%;margin:0}
body{background:var(--bg);color:var(--text);font:14px/1.5 var(--font);
  display:flex;flex-direction:column;min-height:100%}
.num,time,.dur{font-family:var(--mono);font-variant-numeric:tabular-nums}

.topbar{display:flex;align-items:center;gap:18px;padding:12px 20px;border-bottom:1px solid var(--line)}
.brand{display:flex;align-items:center;gap:9px;font-family:var(--head);font-weight:700;letter-spacing:.2px}
.brand .dot{width:9px;height:9px;border-radius:50%;background:linear-gradient(120deg,var(--pulse-1),var(--pulse-2))}
.sys{margin-left:auto;display:flex;gap:8px;align-items:center}
.sysbtn{font-family:var(--font);font-size:.82rem;font-weight:600;color:var(--muted);
  background:var(--panel);border:1px solid var(--line);border-radius:999px;padding:6px 13px;cursor:pointer}
.sysbtn:hover{color:var(--text);background:var(--hover)}
.sysbtn.danger{color:var(--danger);padding:6px 11px;font-size:1rem;line-height:1}
.sysbtn.danger:hover{background:rgba(255,180,171,.12)}
.tabs{display:flex;gap:4px;margin-left:14px}
.tab{position:relative;font-family:var(--head);font-weight:600;font-size:.9rem;color:var(--muted);
  text-decoration:none;padding:7px 15px;border-radius:999px;border:1px solid transparent;cursor:pointer}
.tab:hover{color:var(--text);background:var(--hover)}
.tab.active{color:var(--text)}
.tab.active::after{content:"";position:absolute;inset:0;border-radius:inherit;padding:1px;pointer-events:none;
  background:linear-gradient(120deg,var(--pulse-1),var(--pulse-2));
  -webkit-mask:linear-gradient(#000 0 0) content-box,linear-gradient(#000 0 0);
  -webkit-mask-composite:xor;mask-composite:exclude}

.stage{flex:1;display:flex;justify-content:center;align-items:center;padding:30px 20px}
.player{width:100%;max-width:900px;display:grid;grid-template-columns:360px 1fr;gap:30px;
  background:var(--panel);border:1px solid var(--line);border-radius:var(--radius-lg);padding:24px}
.cover{width:100%;aspect-ratio:1;max-width:360px;border-radius:var(--radius);overflow:hidden;
  border:1px solid var(--line);background:#09090c;display:grid;place-items:center}
.cover img{width:100%;height:100%;object-fit:cover;display:block}
.cover .ph{color:var(--muted);font-size:2.4rem}
.meta{margin-top:18px}
.artist{font-family:var(--head);font-weight:700;font-size:1.65rem;line-height:1.1}
.album{color:var(--muted);margin-top:2px}
.now{display:flex;align-items:center;gap:9px;margin-top:16px}
.eq{display:inline-flex;gap:2px;align-items:flex-end;height:13px}
.eq i{width:2.5px;background:var(--pulse-2);border-radius:1px;height:4px}
.playing .eq i{animation:eq 1s ease-in-out infinite}
.playing .eq i:nth-child(2){animation-delay:.2s}
.playing .eq i:nth-child(3){animation-delay:.4s}
.playing .eq i:nth-child(4){animation-delay:.1s}
@keyframes eq{0%,100%{height:4px}50%{height:13px}}
.nowtitle{font-family:var(--head);font-weight:600;font-size:1.15rem}
.prod{color:var(--muted);font-size:.82rem;margin-top:5px;min-height:1em}
.timeline{margin-top:18px}
.bar{position:relative;height:6px;border-radius:999px;background:var(--line)}
.bar .fill{position:absolute;inset:0 auto 0 0;border-radius:999px;background:var(--accent)}
.bar .knob{position:absolute;top:50%;width:12px;height:12px;border-radius:50%;background:var(--accent);
  transform:translate(-50%,-50%);box-shadow:0 0 0 4px rgba(234,234,239,.12)}
.times{display:flex;justify-content:space-between;margin-top:8px;color:var(--muted);font-size:.8rem}
.controls{display:flex;align-items:center;justify-content:center;gap:18px;margin-top:16px}
.controls button{background:none;border:0;color:var(--muted);font-size:1.1rem;cursor:pointer;padding:6px;border-radius:50%}
.controls button:hover{color:var(--text)}
.controls .play{width:50px;height:50px;background:var(--accent);color:var(--accent-text);
  display:grid;place-items:center;font-size:1.2rem}

.right{min-width:0;display:flex;flex-direction:column}
.listhead{display:flex;align-items:baseline;justify-content:space-between;padding:0 4px 10px;border-bottom:1px solid var(--line)}
.listhead h2{margin:0;font-size:.78rem;letter-spacing:.12em;text-transform:uppercase;color:var(--muted);font-weight:600}
.listhead .count{color:var(--muted);font-size:.8rem}
.tracks{list-style:none;margin:0;padding:6px 0 0;overflow-y:auto;max-height:470px}
.tracks li{position:relative;display:grid;grid-template-columns:30px 1fr auto;align-items:center;gap:12px;
  padding:11px 12px;border-radius:10px;cursor:pointer}
.tracks li:hover{background:var(--hover)}
.tracks li .n{color:var(--muted);font-size:.85rem;text-align:right;font-family:var(--mono)}
.tracks li .t{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tracks li .dur{color:var(--muted);font-size:.82rem}
.tracks li.selected{background:var(--hover)}
.tracks li.selected .n{color:var(--text)}
.tracks li.selected .t{font-weight:600}
.tracks li.selected::after{content:"";position:absolute;inset:0;border-radius:inherit;padding:1px;pointer-events:none;
  background:linear-gradient(120deg,var(--pulse-1),var(--pulse-2));
  -webkit-mask:linear-gradient(#000 0 0) content-box,linear-gradient(#000 0 0);
  -webkit-mask-composite:xor;mask-composite:exclude;animation:pulse 1.8s ease-in-out infinite}
@keyframes pulse{0%,100%{opacity:.55}50%{opacity:1}}

.idle{color:var(--muted);text-align:center;font-family:var(--head)}
@media (prefers-reduced-motion:reduce){*{animation:none!important}}
@media (max-width:760px){.player{grid-template-columns:1fr;gap:20px}.cover{max-width:100%;margin:0 auto}.tracks{max-height:none}}
</style></head><body>

<header class="topbar">
  <div class="brand"><span class="dot"></span>HiFiBerry</div>
  <div class="sys">
    <button class="sysbtn" id="playcd">▶ Play CD</button>
    <button class="sysbtn" id="eject">⏏ Eject</button>
    <button class="sysbtn danger" id="power" title="Sammuta">⏻</button>
  </div>
  <nav class="tabs">
    <a class="tab active">Näyttö</a>
    <a class="tab" id="cdme">cdme</a>
  </nav>
</header>

<main class="stage">
  <section class="player" id="player">
    <div class="left">
      <div class="cover" id="cover"><span class="ph">♪</span></div>
      <div class="meta">
        <div class="artist" id="artist">—</div>
        <div class="album" id="album"></div>
        <div class="now"><span class="eq" id="eq"><i></i><i></i><i></i><i></i></span>
          <span class="nowtitle" id="nowtitle"></span></div>
        <div class="prod" id="prod"></div>
        <div class="timeline">
          <div class="bar"><div class="fill" id="fill"></div><div class="knob" id="knob"></div></div>
          <div class="times"><span id="pos">0:00</span><span id="dur">0:00</span></div>
        </div>
        <div class="controls">
          <button id="prev" title="Edellinen">⏮</button>
          <button id="pp" class="play" title="Play/Tauko">⏸</button>
          <button id="next" title="Seuraava">⏭</button>
        </div>
      </div>
    </div>
    <div class="right">
      <div class="listhead"><h2>Kappaleet</h2><span class="count" id="count"></span></div>
      <ul class="tracks" id="tracks"></ul>
    </div>
  </section>
  <div class="idle" id="idle" hidden>Ei toistoa käynnissä — valitse levy laitteelta.</div>
</main>

<script>
document.getElementById("cdme").href = "http://" + location.hostname + ":8080";
const $ = (id) => document.getElementById(id);
let curAlbumKey = "", curTrackCount = -1, curCurrent = -1, estPos = 0, estAt = 0, estPlaying = false;

function mmss(s){ s = Math.max(0, Math.floor(s||0)); return (s/60|0)+":"+String(s%60).padStart(2,"0"); }

function cmd(action, index=-1){
  fetch("/api/cmd", {method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({action, index})}).catch(()=>{});
}
$("pp").onclick     = () => cmd("play_pause");
$("next").onclick   = () => cmd("next");
$("prev").onclick   = () => cmd("prev");
$("playcd").onclick = () => cmd("play_cd");
$("eject").onclick  = () => { if(confirm("Heitetäänkö levy ulos?")) cmd("eject"); };
$("power").onclick  = () => { if(confirm("Sammutetaanko soitin?")) cmd("power"); };

function renderTracks(tracks, current){
  const ul = $("tracks"); ul.innerHTML = "";
  tracks.forEach((t,i)=>{
    const li = document.createElement("li");
    if(i===current) li.className="selected";
    li.innerHTML = `<span class="n">${String(t.num).padStart(2,"0")}</span>`
      + `<span class="t"></span><span class="dur">${t.dur||""}</span>`;
    li.querySelector(".t").textContent = t.title;
    li.onclick = () => cmd("track", i);
    ul.appendChild(li);
  });
  $("count").textContent = tracks.length + " raitaa";
}

function apply(s){
  const inPlayback = s.state === "playback";
  $("player").hidden = !inPlayback;
  $("idle").hidden   = inPlayback;
  $("playcd").hidden = inPlayback;   // "Play CD" only when idle
  if(!inPlayback) return;

  $("artist").textContent = s.artist || "Unknown Artist";
  $("album").textContent  = s.album + (s.year ? " · " + s.year : "");
  const t = s.tracks[s.current] || {};
  $("nowtitle").textContent = t.title || "";
  $("prod").textContent = s.source ? ("Lähde: " + s.source) : "";
  $("eq").parentElement.classList.toggle("playing", !!s.playing);
  $("pp").textContent = s.playing ? "⏸" : "▶";

  const albumKey = (s.artist||"") + "|" + (s.album||"") + "|" + s.tracks.length;
  if(albumKey !== curAlbumKey){
    curAlbumKey = albumKey;
    const cover = $("cover");
    if(s.has_art){ cover.innerHTML = '<img src="/art?v='+Date.now()+'">'; }
    else { cover.innerHTML = '<span class="ph">♪</span>'; }
  }
  if(s.tracks.length !== curTrackCount || s.current !== curCurrent){
    curTrackCount = s.tracks.length; curCurrent = s.current;
    renderTracks(s.tracks, s.current);
  }
  $("dur").textContent = mmss(s.duration);
  estPos = s.position; estAt = performance.now()/1000; estPlaying = s.playing;
  paint(s.duration);
}

function paint(duration){
  let p = estPos + (estPlaying ? (performance.now()/1000 - estAt) : 0);
  if(duration>0) p = Math.min(p, duration);
  const frac = duration>0 ? (p/duration*100) : 0;
  $("fill").style.width = frac + "%";
  $("knob").style.left  = frac + "%";
  $("pos").textContent  = mmss(p);
}

let lastDur = 0;
async function tick(){
  try{ const s = await (await fetch("/api/state",{cache:"no-store"})).json(); lastDur = s.duration; apply(s); }
  catch(e){}
}
setInterval(tick, 1000);
setInterval(()=>paint(lastDur), 250);   // smooth local progress between polls
tick();
</script>
</body></html>"""
