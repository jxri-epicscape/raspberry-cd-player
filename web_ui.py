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
  display:flex;flex-direction:column;min-height:100%;overflow-x:hidden}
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

.stage{flex:1;display:flex;justify-content:center;align-items:center;padding:32px 20px}
.player{width:100%;max-width:940px;display:grid;grid-template-columns:380px 1fr;gap:44px;
  background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:28px}
.left{min-width:0;display:flex;flex-direction:column}
.cover{width:100%;aspect-ratio:1;border-radius:10px;overflow:hidden;cursor:pointer;
  border:1px solid var(--line);background:#09090c;display:grid;place-items:center}
.cover img{width:100%;height:100%;object-fit:cover;display:block}
.cover .ph{color:var(--muted);font-size:2.4rem}
.meta{margin-top:22px}
.headline{display:flex;align-items:baseline;justify-content:space-between;gap:14px}
.artist{font-family:var(--head);font-weight:700;font-size:1.7rem;line-height:1.1;flex:none;min-width:0}
.year{color:var(--muted);font-family:var(--mono);font-size:.9rem;text-align:right;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis;flex:0 1 auto;min-width:0}
.nowtitle{font-family:var(--head);font-weight:700;font-size:1.05rem;margin-top:16px}
.prod{color:var(--muted);font-size:.82rem;margin-top:4px;min-height:1em}
.timeline{margin-top:16px}
.bar{position:relative;height:5px;border-radius:999px;background:var(--line);overflow:hidden}
.bar .fill{position:absolute;inset:0 auto 0 0;border-radius:999px;background:var(--accent)}
.bar .knob{display:none}
.times{display:flex;justify-content:space-between;margin-top:10px;color:var(--muted);font-size:.78rem}
.controls{display:flex;align-items:center;justify-content:center;gap:20px;margin-top:20px}
.controls button{background:none;border:0;color:var(--muted);font-size:1.05rem;cursor:pointer;padding:4px;line-height:1}
.controls button:hover{color:var(--text)}
.controls .play{color:var(--text);font-size:1.35rem}
.controls .pw:hover{color:var(--pulse-1)}

.right{min-width:0;display:flex;flex-direction:column}
.tracks{list-style:none;margin:0;padding:0;overflow-y:auto;max-height:540px;
  display:flex;flex-direction:column;gap:2px}
.tracks li{position:relative;display:grid;grid-template-columns:30px 1fr;align-items:center;gap:16px;
  padding:13px 16px;border-radius:12px;cursor:pointer;border:1px solid transparent}
.tracks li:hover{background:var(--hover)}
.tracks li .n{color:var(--muted);font-size:.8rem;font-family:var(--mono)}
.tracks li .t{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:.98rem}
.tracks li.selected .n{color:var(--text)}
.tracks li.selected .t{font-weight:700}
.tracks li.selected::after{content:"";position:absolute;inset:0;border-radius:inherit;padding:1px;pointer-events:none;
  background:linear-gradient(120deg,var(--pulse-1),var(--pulse-2));
  -webkit-mask:linear-gradient(#000 0 0) content-box,linear-gradient(#000 0 0);
  -webkit-mask-composite:xor;mask-composite:exclude}

.idle{color:var(--muted);text-align:center;font-family:var(--head)}
@media (prefers-reduced-motion:reduce){*{animation:none!important}}
@media (max-width:760px){.player{grid-template-columns:1fr;gap:24px}.tracks{max-height:none}}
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
      <div class="cover" id="cover" title="Play/Tauko"><span class="ph">♪</span></div>
      <div class="meta">
        <div class="headline">
          <span class="artist" id="artist">—</span>
          <span class="year" id="year"></span>
        </div>
        <div class="nowtitle" id="nowtitle"></div>
        <div class="prod" id="prod"></div>
        <div class="timeline">
          <div class="bar"><div class="fill" id="fill"></div><div class="knob" id="knob"></div></div>
          <div class="times"><span id="pos">0:00</span><span id="dur">0:00</span></div>
        </div>
        <div class="controls">
          <button id="cEject" title="Eject">⏏</button>
          <button id="prev" title="Edellinen">⏮</button>
          <button id="pp" class="play" title="Play/Tauko">⏸</button>
          <button id="cStop" title="Stop">⏹</button>
          <button id="next" title="Seuraava">⏭</button>
          <button id="cPower" class="pw" title="Sammuta">⏻</button>
        </div>
      </div>
    </div>
    <div class="right">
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
$("cover").onclick  = () => cmd("play_pause");
$("next").onclick   = () => cmd("next");
$("prev").onclick   = () => cmd("prev");
$("cStop").onclick  = () => cmd("stop");
$("playcd").onclick = () => cmd("play_cd");
const doEject = () => { if(confirm("Heitetäänkö levy ulos?")) cmd("eject"); };
const doPower = () => { if(confirm("Sammutetaanko soitin?")) cmd("power"); };
$("eject").onclick  = doEject;
$("power").onclick  = doPower;
$("cEject").onclick = doEject;
$("cPower").onclick = doPower;

function renderTracks(tracks, current){
  const ul = $("tracks"); ul.innerHTML = "";
  tracks.forEach((t,i)=>{
    const li = document.createElement("li");
    if(i===current) li.className="selected";
    li.innerHTML = `<span class="n">${String(t.num).padStart(2,"0")}</span><span class="t"></span>`;
    li.querySelector(".t").textContent = t.title;
    li.onclick = () => cmd("track", i);
    ul.appendChild(li);
  });
}

function apply(s){
  const inPlayback = s.state === "playback";
  $("player").hidden = !inPlayback;
  $("idle").hidden   = inPlayback;
  $("playcd").hidden = inPlayback;   // "Play CD" only when idle
  if(!inPlayback) return;

  $("artist").textContent = s.artist || "Unknown Artist";
  $("year").textContent   = (s.album || "") + (s.year ? " (" + s.year + ")" : "");
  const t = s.tracks[s.current] || {};
  $("nowtitle").textContent = t.title || "";
  $("prod").textContent = s.source ? ("Lähde: " + s.source) : "";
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
