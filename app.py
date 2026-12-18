"""Local web app that extracts audio from YouTube videos and playlists.
Run: python app.py  -> http://127.0.0.1:8765
Requires yt-dlp, ffmpeg, ffprobe and deno on PATH.
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

HOST, PORT = "127.0.0.1", int(os.environ.get("YTA_PORT", "8765"))
FROZEN = getattr(sys, "frozen", False)  # running as a PyInstaller exe
if FROZEN:
    # exe: settings and tools in %LOCALAPPDATA%\YTAudio, default output in Downloads\YouTube Audio
    DATA_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "YTAudio"
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG = DATA_DIR / "config.json"
    DEFAULT_OUT = Path.home() / "Downloads" / "YouTube Audio"
else:
    APP_DIR = Path(__file__).parent
    CONFIG = APP_DIR / "config.json"
    DEFAULT_OUT = APP_DIR / "downloads"
TOOLS_READY = threading.Event()
WORKERS = 4  # parallel downloads for playlists
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
AUDIO_EXT = {".mp3", ".m4a", ".opus", ".wav"}
YT_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}

# Per-format stream selection and extra args. m4a/opus are saved without re-encoding.
FORMAT_SEL = {
    "m4a": "bestaudio[ext=m4a]/bestaudio/best",
    "opus": "bestaudio[acodec=opus]/bestaudio/best",
    "mp3": "bestaudio/best",
    "wav": "bestaudio/best",
}
FORMAT_ARGS = {"mp3": ["--audio-quality", "192K"]}

PROG_TMPL = ("download:@@P %(progress.downloaded_bytes)s|%(progress.total_bytes)s|"
             "%(progress.total_bytes_estimate)s|%(progress.speed)s|%(progress.eta)s")


# ---------- output directory ----------
def load_out() -> Path:
    if os.environ.get("YTA_OUT"):  # override, e.g. for a portable setup
        p = Path(os.environ["YTA_OUT"])
        p.mkdir(parents=True, exist_ok=True)
        return p
    try:
        p = Path(json.loads(CONFIG.read_text(encoding="utf-8"))["dir"])
        p.mkdir(parents=True, exist_ok=True)
        return p
    except Exception:
        DEFAULT_OUT.mkdir(parents=True, exist_ok=True)
        return DEFAULT_OUT


OUT = load_out()


def set_out(raw: str) -> Path:
    global OUT
    p = Path(raw.strip().strip('"')).expanduser()
    if not p.is_absolute():
        raise ValueError("An absolute path is required")
    p.mkdir(parents=True, exist_ok=True)
    probe = p / ".write_test"
    probe.write_text("x")
    probe.unlink()
    OUT = p.resolve()
    CONFIG.write_text(json.dumps({"dir": str(OUT)}, ensure_ascii=False), encoding="utf-8")
    return OUT


_DIALOG_LOCK = threading.Lock()


def browse_dialog(initial: str) -> str:
    # in-process so it also works in the frozen exe
    import tkinter as tk
    from tkinter import filedialog
    with _DIALOG_LOCK:
        r = tk.Tk()
        r.withdraw()
        r.attributes("-topmost", True)
        r.update()
        try:
            d = filedialog.askdirectory(parent=r, initialdir=initial, title="Choose output folder")
        finally:
            r.destroy()
    return (d or "").replace("/", os.sep)


# ---------- exe: unpack bundled tools (yt-dlp, ffmpeg, deno) ----------
def setup_tools():
    try:
        if not FROZEN:
            return
        src = Path(sys._MEIPASS) / "tools.zip"
        bindir = DATA_DIR / "bin"
        stamp = bindir / ".stamp"
        sig = str(src.stat().st_size)
        if not stamp.exists() or stamp.read_text() != sig:  # only on first run
            import zipfile
            bindir.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(src) as z:
                z.extractall(bindir)
            stamp.write_text(sig)
        os.environ["PATH"] = str(bindir) + os.pathsep + os.environ.get("PATH", "")
        # yt-dlp needs frequent updates to keep up with YouTube
        threading.Thread(target=lambda: subprocess.run(
            [str(bindir / "yt-dlp.exe"), "-U"], capture_output=True, creationflags=NOWIN), daemon=True).start()
    finally:
        TOOLS_READY.set()


# ---------- helpers ----------
def valid_url(u: str) -> bool:
    try:
        p = urlparse(u)
    except ValueError:
        return False
    return p.scheme in ("http", "https") and (p.hostname or "").lower() in YT_HOSTS


def safe_name(s: str) -> str:
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", s).strip(" .")
    return s[:80] or "playlist"


def tmpl(s: str) -> str:
    return s.replace("%", "%%")  # escape for yt-dlp output templates


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


# ---------- jobs ----------
JOBS = {}


class Job:
    def __init__(self):
        self.lock = threading.Lock()
        self.state = "running"  # running / done / error
        self.stage = "Preparing"
        self.items = []  # {title, pct, speed, eta, phase}
        self.files = []
        self.errors = []
        self.t0 = time.time()

    def add_item(self, title):
        it = {"title": title, "pct": 0.0, "speed": 0.0, "eta": None, "phase": "waiting"}
        self.items.append(it)
        return it

    def snapshot(self):
        with self.lock:
            items = [dict(i) for i in self.items]
            n = len(items)
            pct = sum(i["pct"] for i in items) / n if n else 0.0
            elapsed = time.time() - self.t0
            active = [i for i in items if i["phase"] in ("preparing", "downloading", "converting")]
            speed = sum(i["speed"] for i in active)
            eta = None
            if n == 1 and items[0]["phase"] == "downloading" and items[0]["eta"] is not None:
                eta = items[0]["eta"]
            elif pct > 1:
                eta = elapsed * (100 - pct) / pct
            done = sum(1 for i in items if i["phase"] in ("done", "failed"))
            if not n:
                stage = self.stage
            elif n == 1:
                stage = {"waiting": "Preparing", "preparing": "Fetching video info", "downloading": "Downloading", "converting": "Converting", "done": "Done", "failed": "Failed"}.get(items[0]["phase"], items[0]["phase"])
            else:
                stage = f"{done}/{n} done"
            return {
                "state": self.state, "stage": stage, "pct": round(pct, 1),
                "eta": None if eta is None else int(eta), "speed": speed,
                "elapsed": int(elapsed), "done": done, "total": n,
                "active": [i["title"] for i in active][:WORKERS],
                "files": list(self.files), "errors": self.errors[-5:],
            }


def run_one(job: Job, item: dict, url: str, fmt: str, template: str, out: Path):
    cmd = [
        "yt-dlp", "--no-playlist", "-f", FORMAT_SEL[fmt], "-x", "--audio-format", fmt,
        *FORMAT_ARGS.get(fmt, []), "--windows-filenames", "--no-mtime", "-N", "4",
        "--progress", "--newline", "--progress-template", PROG_TMPL,
        "--print", "after_move:@@F %(filepath)s", "--no-simulate", "-o", template, url,
    ]
    got_file, last_err = False, ""
    for attempt in range(3):  # retry intermittent YouTube 403s
        if attempt:
            time.sleep(2 * attempt)
        got_file, last_err = _download(job, item, cmd, out)
        if got_file or not any(k in last_err for k in ("HTTP Error", "timed out", "Connection", "Read timed")):
            break  # success, or a permanent error (removed/private video)
    with job.lock:
        item["speed"] = 0.0
        item["pct"] = 100.0
        item["phase"] = "done" if got_file else "failed"
        if not got_file:
            job.errors.append(f"{item['title']}: {last_err[:200] or 'failed'}")


def _download(job: Job, item: dict, cmd: list, out: Path):
    with job.lock:
        item.update(phase="preparing", pct=0.0, speed=0.0, eta=None)
    last_err = ""
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                         encoding="utf-8", errors="replace", creationflags=NOWIN)
    got_file = False
    for line in p.stdout:
        line = line.strip()
        if line.startswith("@@P "):
            d, t, te, sp, eta = (line[4:].split("|") + [None] * 5)[:5]
            d, total = num(d), num(t) or num(te)
            with job.lock:
                if d is not None and total:
                    dl = min(d / total, 1.0)
                    item["pct"] = dl * 95  # 95% download + 5% conversion
                    item["phase"] = "converting" if dl >= 1 else "downloading"
                item["speed"] = num(sp) or 0.0
                item["eta"] = num(eta)
        elif line.startswith("@@F "):
            got_file = True
            try:
                rel = Path(line[4:]).resolve().relative_to(out.resolve()).as_posix()
            except ValueError:
                rel = Path(line[4:]).name
            with job.lock:
                job.files.append(rel)
        elif "ERROR" in line:
            last_err = line
    p.wait()
    return got_file, last_err


PL_CACHE = {}  # (url, lang) -> (time, info); avoids refetching between listing and downloading


def fetch_playlist(url: str, lang: str = "") -> dict:
    key = (url, lang)
    hit = PL_CACHE.get(key)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    TOOLS_READY.wait()
    # titles in the user's language instead of YouTube's English translations
    extra = ["--extractor-args", f"youtube:lang={lang}"] if lang else []
    r = subprocess.run(["yt-dlp", "-J", "--flat-playlist", "--yes-playlist", *extra, url],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", creationflags=NOWIN)
    raw = json.loads(r.stdout or "{}")
    entries = [{"id": e["id"], "title": e.get("title") or e["id"], "duration": e.get("duration")}
               for e in (raw.get("entries") or []) if e and e.get("id")]
    if not entries:
        err = (r.stderr or "").strip().splitlines()
        raise RuntimeError(err[-1][:200] if err else "Could not read the playlist")
    info = {"title": raw.get("title") or "playlist", "entries": entries}
    PL_CACHE[key] = (time.time(), info)
    return info


def run_job(job: Job, url: str, fmt: str, playlist: bool, ids=None, lang=""):
    out = OUT
    if not TOOLS_READY.is_set():
        job.stage = "First-run setup (unpacking tools)"
        TOOLS_READY.wait()
    try:
        if playlist:
            job.stage = "Reading playlist"
            info = fetch_playlist(url, lang)
            # keep the original playlist numbering, only selected videos
            picked = [(i, e) for i, e in enumerate(info["entries"], 1) if not ids or e["id"] in ids]
            if not picked:
                raise RuntimeError("No videos selected")
            folder = out / safe_name(info["title"])
            folder.mkdir(parents=True, exist_ok=True)
            with job.lock:
                items = [job.add_item(e["title"]) for _, e in picked]
            have = {p.name for p in folder.iterdir() if p.is_file()}
            with ThreadPoolExecutor(WORKERS) as ex:
                for (i, e), it in zip(picked, items):
                    # already downloaded: skip without contacting YouTube
                    done = next((n for n in have if n.endswith(f"[{e['id']}].{fmt}")), None)
                    if done:
                        with job.lock:
                            it.update(pct=100.0, phase="done")
                            job.files.append((folder / done).relative_to(out).as_posix())
                        continue
                    t = tmpl(str(folder)) + os.sep + f"{i:03d}. %(title).100B [%(id)s].%(ext)s"
                    ex.submit(run_one, job, it, f"https://www.youtube.com/watch?v={e['id']}", fmt, t, out)
        else:
            with job.lock:
                it = job.add_item("video")
            run_one(job, it, url, fmt, tmpl(str(out)) + os.sep + "%(title).120B [%(id)s].%(ext)s", out)
        job.state = "done" if job.files else "error"
    except Exception as e:
        job.errors.append(str(e))
        job.state = "error"


# ---------- page ----------
PAGE = r"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<script>document.documentElement.dataset.theme=new URLSearchParams(location.search).get('theme')||localStorage.getItem('theme')||(matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light')</script>
<title>YouTube Audio Extractor</title>
<style>
:root{
  --bg:#f6f6f7;--fg:#0a0a0a;--mute:#5f5f66;--faint:#9a9aa2;--line:rgba(0,0,0,.08);--soft:rgba(0,0,0,.05);
  --glass:rgba(255,255,255,.55);--glass-hi:rgba(255,255,255,.75);--glass-line:rgba(255,255,255,.7);
  --shadow:0 1px 0 rgba(255,255,255,.6) inset,0 8px 32px rgba(15,15,30,.06);
  --accent:#ff3b30;--ok:#16a34a;--err:#e11d48;
  --blob1:rgba(255,94,58,.30);--blob2:rgba(124,92,255,.22);--blob3:rgba(56,189,248,.20)}
:root{color-scheme:light}
:root[data-theme=dark]{color-scheme:dark;
  --bg:#09090b;--fg:#f4f4f5;--mute:#a1a1aa;--faint:#5b5b63;--line:rgba(255,255,255,.08);--soft:rgba(255,255,255,.06);
  --glass:rgba(24,24,27,.45);--glass-hi:rgba(39,39,42,.6);--glass-line:rgba(255,255,255,.08);
  --shadow:0 1px 0 rgba(255,255,255,.04) inset,0 8px 32px rgba(0,0,0,.4);
  --ok:#4ade80;--err:#fb7185;
  --blob1:rgba(255,94,58,.18);--blob2:rgba(124,92,255,.18);--blob3:rgba(56,189,248,.12)}
*{box-sizing:border-box;margin:0}
html{-webkit-font-smoothing:antialiased}
body,button,input,code{font-family:'Inter','Segoe UI Variable Text','Segoe UI',system-ui,sans-serif;font-feature-settings:'tnum' 1,'cv11' 1}
body{background:var(--bg);color:var(--fg);font-size:14px;line-height:1.5;min-height:100vh;padding:10vh 24px 48px;position:relative;overflow-x:hidden}
/* soft colour field behind the glass */
body::before{content:"";position:fixed;inset:-20%;z-index:-1;pointer-events:none;filter:blur(60px);
  background:radial-gradient(28% 32% at 22% 18%,var(--blob1),transparent 70%),
             radial-gradient(30% 34% at 82% 30%,var(--blob2),transparent 70%),
             radial-gradient(34% 30% at 48% 88%,var(--blob3),transparent 70%)}
button{font-size:inherit;color:inherit;background:none;border:0;cursor:pointer}
.glass{background:var(--glass);border:1px solid var(--glass-line);box-shadow:var(--shadow);
  -webkit-backdrop-filter:blur(24px) saturate(160%);backdrop-filter:blur(24px) saturate(160%)}
.layout{display:grid;grid-template-columns:minmax(0,560px) 200px;gap:40px;max-width:800px;margin:0 auto;zoom:1.15}
@media(max-width:980px){.layout{grid-template-columns:1fr;max-width:560px;gap:32px}}

/* header */
.top{display:flex;justify-content:space-between;align-items:center;margin-bottom:56px}
.brand{display:flex;align-items:center;gap:8px;font-size:13px;font-weight:600;letter-spacing:-.01em}
.brand i{width:10px;height:10px;border-radius:3px;background:var(--accent);box-shadow:0 0 12px var(--accent)}
.quit{display:flex;align-items:center;gap:6px;font-size:12px;font-weight:600;color:var(--err);padding:7px 14px 7px 11px;border-radius:99px;
  background:color-mix(in srgb,var(--err) 10%,transparent);border:1px solid color-mix(in srgb,var(--err) 35%,transparent);
  -webkit-backdrop-filter:blur(16px);backdrop-filter:blur(16px);transition:background .15s,color .15s,box-shadow .15s}
.acts{display:flex;align-items:center;gap:8px}
.theme{width:32px;height:32px;border-radius:99px;display:grid;place-items:center;color:var(--mute);transition:color .15s}
.theme:hover{color:var(--fg)}
.theme svg{width:15px;height:15px;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.theme .sun,[data-theme=dark] .theme .moon{display:none}
[data-theme=dark] .theme .sun{display:block}
.quit svg{width:14px;height:14px;fill:none;stroke:currentColor;stroke-width:2.4;stroke-linecap:round}
.quit:hover{background:var(--err);color:#fff;box-shadow:0 4px 16px color-mix(in srgb,var(--err) 45%,transparent)}
h1{font-size:32px;font-weight:600;letter-spacing:-.035em;line-height:1.15}
.sub{color:var(--mute);margin:8px 0 28px}

/* input bar */
.bar{display:flex;align-items:center;gap:4px;border-radius:16px;padding:6px;transition:box-shadow .2s,background .2s}
.bar:focus-within{background:var(--glass-hi);box-shadow:var(--shadow),0 0 0 4px var(--soft)}
.bar input{flex:1;min-width:0;border:0;outline:0;background:none;color:var(--fg);font-size:15px;padding:9px 10px}
.bar input::placeholder{color:var(--faint)}
.paste{color:var(--mute);font-size:13px;padding:8px 10px;border-radius:9px}
.paste:hover{color:var(--fg);background:var(--soft)}
.go{background:var(--fg);color:var(--bg);font-weight:600;font-size:13px;padding:9px 16px;border-radius:10px;white-space:nowrap;transition:opacity .15s}
.go:hover{opacity:.85}
.go:disabled{opacity:.4;cursor:progress}

/* options */
.opts{display:flex;justify-content:space-between;align-items:center;margin-top:14px}
.seg{display:flex;gap:2px;padding:3px;border-radius:10px}
.seg button{font-size:12px;font-weight:500;color:var(--faint);padding:4px 10px;border-radius:7px;letter-spacing:.02em;transition:color .15s,background .15s}
.seg button:hover{color:var(--fg)}
.seg button.on{color:var(--fg);background:var(--glass-hi);box-shadow:0 1px 3px rgba(0,0,0,.08)}
.tg{display:flex;align-items:center;gap:8px;font-size:12px;color:var(--mute);cursor:pointer;user-select:none}
.tg input{display:none}
.sw{width:28px;height:16px;border-radius:99px;background:var(--line);position:relative;transition:background .2s}
.sw::after{content:"";position:absolute;top:2px;left:2px;width:12px;height:12px;border-radius:50%;background:#fff;transition:transform .2s;box-shadow:0 1px 2px rgba(0,0,0,.25)}
.tg input:checked+.sw{background:var(--fg)}
.tg input:checked+.sw::after{transform:translateX(12px)}
.tg input:checked~span:last-child{color:var(--fg)}

/* playlist picker */
.pick{display:none;margin-top:20px;border-radius:14px;overflow:hidden}
.pick.show{display:block}
.ph{display:flex;align-items:center;gap:14px;padding:10px 14px;font-size:12px;border-bottom:1px solid var(--line)}
.ph b{flex:1;min-width:0;font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ph .c{color:var(--faint)}
.ph a{color:var(--mute);cursor:pointer}
.ph a:hover{color:var(--fg)}
.plist{max-height:288px;overflow-y:auto}
.row{display:flex;align-items:center;gap:12px;padding:8px 14px;font-size:13px;cursor:pointer}
.row:hover{background:var(--soft)}
.row input{accent-color:var(--fg);width:14px;height:14px;flex:none;cursor:pointer}
.row .ix{color:var(--faint);font-size:11px;width:18px;flex:none}
.row .t{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.row.off .t{color:var(--faint)}
.row .hv{font-size:10px;font-weight:600;color:var(--ok);flex:none}
.row .d{color:var(--faint);font-size:11px;flex:none}

/* progress */
.prog{display:none;margin-top:20px;padding:14px 16px;border-radius:14px}
.prog.show{display:block}
.ptop{display:flex;justify-content:space-between;align-items:baseline;font-size:13px}
.ptop span{color:var(--mute)}
.ptop b{font-weight:600}
.pbar{height:3px;background:var(--line);border-radius:3px;margin:10px 0 8px;overflow:hidden}
.pbar i{display:block;height:100%;width:0;border-radius:3px;background:var(--fg);transition:width .4s ease}
.pmeta{display:flex;justify-content:space-between;font-size:12px;color:var(--faint)}
.pact{font-size:12px;color:var(--faint);margin-top:4px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.res{margin-top:12px;font-size:13px}
.ok{color:var(--ok)}
.err{color:var(--err)}

/* output folder */
.loc{display:flex;align-items:center;gap:14px;margin-top:40px;padding:10px 14px;border-radius:12px;font-size:12px}
.lt{flex:1;min-width:0;display:flex;gap:10px;align-items:baseline}
.ll{color:var(--faint);flex:none}
.lt code{color:var(--mute);font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.loc button{color:var(--mute);font-size:12px;font-weight:500}
.loc button:hover{color:var(--fg)}

/* recent */
aside{margin-top:158px;padding:14px 16px;border-radius:14px;align-self:start}
@media(max-width:980px){aside{margin-top:0}}
.ah{display:flex;justify-content:space-between;font-size:11px;font-weight:500;color:var(--faint);letter-spacing:.06em;text-transform:uppercase;margin-bottom:8px}
.recent{-webkit-mask-image:linear-gradient(#000 40%,transparent);mask-image:linear-gradient(#000 40%,transparent)}
.recent a{display:block;font-size:12px;color:var(--mute);text-decoration:none;padding:5px 0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;transition:color .15s}
.recent a:hover{color:var(--fg);filter:none!important}
.recent .x{font-size:10px;font-weight:600;color:var(--faint);margin-right:8px;text-transform:uppercase}
.empty{font-size:12px;color:var(--faint)}
</style>
<div class="layout">
<main>
<div class="top">
  <div class="brand"><i></i>Audio Extractor</div>
  <div class="acts">
    <button class="theme glass" id="theme" title="Toggle dark mode"><svg class="moon" viewBox="0 0 24 24"><path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z"/></svg><svg class="sun" viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg></button>
    <button class="quit" id="quit" title="Stop the app"><svg viewBox="0 0 24 24"><path d="M12 3v9M6.3 6.3a8 8 0 1 0 11.4 0"/></svg>Quit</button>
  </div>
</div>
<h1>Extract audio from YouTube</h1>
<p class="sub">Videos or whole playlists, saved locally.</p>
<div class="bar glass">
  <input id="url" type="text" placeholder="Paste a YouTube link" autofocus autocomplete="off" spellcheck="false">
  <button class="paste" id="paste">Paste</button>
  <button class="go" id="go">Extract</button>
</div>
<div class="opts">
  <div class="seg glass" id="seg"></div>
  <label class="tg"><input type="checkbox" id="pl"><span class="sw"></span><span>Playlist</span></label>
</div>
<div class="pick glass" id="pick"></div>
<div class="prog glass" id="prog">
  <div class="ptop"><span id="stage">Preparing</span><b id="pct">0%</b></div>
  <div class="pbar"><i id="fill"></i></div>
  <div class="pmeta"><span id="eta"></span><span id="spd"></span></div>
  <div class="pact" id="act"></div>
</div>
<div class="res" id="res"></div>
<div class="loc glass">
  <div class="lt"><span class="ll">Saving to</span><code id="dir">…</code></div>
  <button id="copy">Copy</button>
  <button id="chg">Change</button>
  <button id="open">Open</button>
</div>
</main>
<aside class="glass">
  <div class="ah"><span>Recent</span><span id="cnt"></span></div>
  <div class="recent" id="list"></div>
</aside>
</div>
<script>
const $=s=>document.querySelector(s);
const post=(u,b)=>fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b||{})});
const LANG=(navigator.language||'').slice(0,2).toLowerCase();
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const href=f=>'/files/'+f.split('/').map(encodeURIComponent).join('/');
const tm=s=>s==null?'':s<60?s+'s':s<3600?Math.floor(s/60)+'m '+(s%60)+'s':Math.floor(s/3600)+'h '+Math.floor(s%3600/60)+'m';
const sp=b=>!b?'':b>1048576?(b/1048576).toFixed(1)+' MB/s':(b/1024).toFixed(0)+' KB/s';

// format
const FMTS=[['m4a','M4A','No re-encoding, fastest'],['mp3','MP3','Plays everywhere, needs conversion'],['opus','OPUS','Smallest files'],['wav','WAV','Uncompressed, large']];
let fmt='m4a';
$('#seg').innerHTML=FMTS.map(([f,l,t])=>`<button data-f="${f}" title="${t}" class="${f===fmt?'on':''}">${l}</button>`).join('');
$('#seg').onclick=e=>{const b=e.target.closest('button');if(!b)return;fmt=b.dataset.f;document.querySelectorAll('#seg button').forEach(x=>x.classList.toggle('on',x===b))};
$('#paste').onclick=async()=>{try{$('#url').value=await navigator.clipboard.readText();resetPL()}catch(e){}$('#url').focus()};

// recent files (right column, up to 8, fading out)
async function refresh(){
  const r=await (await fetch('/api/files')).json();
  const fs=r.files.slice(0,8);
  $('#cnt').textContent=r.files.length||'';
  $('#list').innerHTML=fs.length?fs.map((f,i)=>{
    const name=f.split('/').pop(),ext=name.split('.').pop(),base=name.replace(/\.[^.]+$/,'').replace(/\s*\[[^\]]+\]$/,'');
    return `<a href="${href(f)}" title="${esc(f)}" style="filter:blur(${Math.max(0,i-3)*0.5}px)"><span class="x">${esc(ext)}</span>${esc(base)}</a>`;
  }).join(''):'<div class="empty">Nothing yet</div>';
}

// output folder
const setDir=d=>{$('#dir').textContent=d;$('#dir').title=d};
fetch('/api/info').then(r=>r.json()).then(j=>setDir(j.dir));
$('#open').onclick=()=>post('/api/open',{sub:''});
$('#copy').onclick=async()=>{await navigator.clipboard.writeText($('#dir').textContent);$('#copy').textContent='Copied ✔';setTimeout(()=>$('#copy').textContent='Copy',1500)};
$('#chg').onclick=async()=>{
  const b=$('#chg');b.disabled=true;b.textContent='Choosing…';
  try{const r=await post('/api/browse');const j=await r.json();if(r.ok&&j.dir){setDir(j.dir);refresh()}else if(!r.ok)alert('Error: '+j.error)}
  finally{b.disabled=false;b.textContent='Change'}
};

// playlist selection
let PL=null;const SEL=new Set();
const dur=s=>s==null?'':Math.floor(s/60)+':'+String(Math.floor(s%60)).padStart(2,'0');
const label=()=>{$('#go').textContent=!$('#pl').checked?'Extract':!PL?'Load':`Extract ${SEL.size}`};
const resetPL=()=>{PL=null;SEL.clear();$('#pick').classList.remove('show');label()};
function renderPick(){
  if(!PL)return;
  const has=id=>(PL.have[id]||[]).includes(fmt);
  $('#pick').innerHTML=`<div class="ph"><b title="${esc(PL.title)}">${esc(PL.title)}</b><span class="c">${SEL.size}/${PL.entries.length}</span><a data-a="all">All</a><a data-a="none">None</a><a data-a="new">New only</a></div>
  <div class="plist">${PL.entries.map((e,i)=>`<label class="row ${SEL.has(e.id)?'':'off'}"><input type="checkbox" data-id="${esc(e.id)}" ${SEL.has(e.id)?'checked':''}><span class="ix">${i+1}</span><span class="t" title="${esc(e.title)}">${esc(e.title)}</span>${has(e.id)?'<span class="hv">Saved</span>':''}<span class="d">${dur(e.duration)}</span></label>`).join('')}</div>`;
  $('#pick').classList.add('show');label();
}
$('#pick').addEventListener('change',e=>{const c=e.target.closest('input[data-id]');if(!c)return;c.checked?SEL.add(c.dataset.id):SEL.delete(c.dataset.id);const st=$('.plist').scrollTop;renderPick();$('.plist').scrollTop=st});
$('#pick').addEventListener('click',e=>{const a=e.target.closest('a[data-a]');if(!a)return;const st=$('.plist').scrollTop;SEL.clear();
  for(const x of PL.entries){if(a.dataset.a==='all'||(a.dataset.a==='new'&&!(PL.have[x.id]||[]).includes(fmt)))SEL.add(x.id)}
  renderPick();$('.plist').scrollTop=st});
async function loadPL(url,keep){
  const r=await post('/api/playlist',{url,lang:LANG}),j=await r.json();
  if(!r.ok)throw new Error(j.error);
  const prev=new Set(SEL);PL={...j,url};SEL.clear();
  for(const x of PL.entries)if(!keep||prev.has(x.id))SEL.add(x.id);
  renderPick();
}
$('#url').addEventListener('input',resetPL);
$('#pl').addEventListener('change',resetPL);
$('#seg').addEventListener('click',()=>setTimeout(renderPick));

// extract + live progress
$('#go').onclick=async()=>{
  const url=$('#url').value.trim(); if(!url){$('#url').focus();return}
  const pl=$('#pl').checked;
  if(pl&&!PL){
    $('#go').disabled=true;$('#go').textContent='Loading playlist…';$('#res').textContent='';
    try{await loadPL(url)}catch(e){$('#res').innerHTML=`<span class="err">Error: ${esc(e.message)}</span>`}
    $('#go').disabled=false;label();return;
  }
  if(pl&&!SEL.size){$('#res').innerHTML='<span class="err">Select at least one video</span>';return}
  $('#go').disabled=true;$('#go').textContent='Extracting…';$('#res').textContent='';
  $('#prog').classList.add('show');$('#fill').style.width='0';$('#pct').textContent='0%';$('#stage').textContent='Preparing';$('#eta').textContent='';$('#spd').textContent='';$('#act').textContent='';
  const end=()=>{$('#go').disabled=false;label();if(pl&&PL)loadPL(url,true).catch(()=>{})};
  let r=await post('/api/extract',{url,format:fmt,playlist:pl,ids:pl?[...SEL]:null,lang:LANG}),j=await r.json();
  if(!r.ok){$('#prog').classList.remove('show');$('#res').innerHTML=`<span class="err">Error: ${esc(j.error)}</span>`;return end()}
  const id=j.job;let lastN=0;
  const poll=async()=>{
    const s=await (await fetch('/api/job/'+id)).json();
    $('#pct').textContent=Math.floor(s.pct)+'%';$('#fill').style.width=s.pct+'%';$('#stage').textContent=s.stage;
    $('#eta').textContent=s.state==='running'?(s.eta!=null?'About '+tm(s.eta)+' left':'Estimating…')+' · '+tm(s.elapsed)+' elapsed':'';
    $('#spd').textContent=sp(s.speed);
    $('#act').textContent=s.active.length&&s.total>1?'Now: '+s.active.join(' · '):'';
    if(s.files.length!==lastN){lastN=s.files.length;refresh()}
    if(s.state==='running')return setTimeout(poll,500);
    $('#act').textContent='';
    const e=s.errors.length?`<br><span class="err">${s.errors.length} failed: ${esc(s.errors[0])}</span>`:'';
    $('#res').innerHTML=s.files.length?`<span class="ok">✔ Done · ${s.files.length} file(s) · ${tm(s.elapsed)}</span>${e}`:`<span class="err">Failed: ${esc(s.errors[0]||'unknown error')}</span>`;
    if(s.files.length){$('#pct').textContent='100%';$('#fill').style.width='100%'}
    refresh();end();
  };
  poll();
};
$('#url').addEventListener('keydown',e=>{if(e.key==='Enter')$('#go').click()});
$('#theme').onclick=()=>{const t=document.documentElement.dataset.theme==='dark'?'light':'dark';document.documentElement.dataset.theme=t;localStorage.setItem('theme',t)};
$('#quit').onclick=async()=>{if(!confirm('Quit the app? Running downloads will stop.'))return;await post('/api/quit');document.body.innerHTML='<p style="text-align:center;margin-top:30vh;color:#888">The app has stopped. You can close this tab.</p>'};
refresh();
</script></html>"""


def req_lang(data) -> str:
    lang = str(data.get("lang", ""))
    return lang if re.fullmatch(r"[a-z]{2}", lang) else ""


# ---------- server ----------
class H(BaseHTTPRequestHandler):
    def _json(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            b = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif path == "/api/info":
            self._json(200, {"dir": str(OUT.resolve())})
        elif path == "/api/files":
            fs = [p for p in OUT.rglob("*") if p.is_file() and p.suffix.lower() in AUDIO_EXT]
            fs.sort(key=lambda p: -p.stat().st_mtime)
            self._json(200, {"files": [p.relative_to(OUT).as_posix() for p in fs[:200]]})
        elif path.startswith("/api/job/"):
            job = JOBS.get(path[9:])
            self._json(200, job.snapshot()) if job else self._json(404, {"error": "job not found"})
        elif path.startswith("/files/"):
            f = (OUT / unquote(path[7:])).resolve()
            if not f.is_relative_to(OUT.resolve()) or not f.is_file():
                return self._json(404, {"error": "not found"})
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(f.stat().st_size))
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(f.name))
            self.end_headers()
            with open(f, "rb") as fh:
                while chunk := fh.read(1 << 16):
                    self.wfile.write(chunk)
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path
        # reject cross-site requests
        if self.headers.get("Origin") not in (None, f"http://{HOST}:{PORT}"):
            return self._json(403, {"error": "forbidden origin"})
        try:
            n = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(n) or b"{}")
        except (ValueError, json.JSONDecodeError):
            return self._json(400, {"error": "bad request"})

        if path == "/api/quit":
            self._json(200, {"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if path == "/api/browse":
            chosen = browse_dialog(str(OUT))
            if not chosen:
                return self._json(200, {"dir": ""})
            try:
                return self._json(200, {"dir": str(set_out(chosen))})
            except Exception as e:
                return self._json(400, {"error": str(e)})
        if path == "/api/open":
            target = (OUT / str(data.get("sub", ""))).resolve()
            if not target.is_relative_to(OUT.resolve()) or not target.is_dir():
                return self._json(404, {"error": "folder not found"})
            os.startfile(target)
            return self._json(200, {"ok": True})
        if path == "/api/extract":
            url, fmt = str(data.get("url", "")).strip(), data.get("format", "m4a")
            if not valid_url(url):
                return self._json(400, {"error": "Only YouTube links are supported"})
            if fmt not in FORMAT_SEL:
                return self._json(400, {"error": "Unsupported format"})
            ids = data.get("ids")
            ids = {str(x) for x in ids} if isinstance(ids, list) else None
            jid = uuid.uuid4().hex[:12]
            JOBS[jid] = job = Job()
            threading.Thread(target=run_job, args=(job, url, fmt, bool(data.get("playlist")), ids, req_lang(data)), daemon=True).start()
            return self._json(200, {"job": jid})
        if path == "/api/playlist":
            url = str(data.get("url", "")).strip()
            if not valid_url(url):
                return self._json(400, {"error": "Only YouTube links are supported"})
            try:
                info = fetch_playlist(url, req_lang(data))
            except Exception as e:
                return self._json(400, {"error": str(e)})
            folder = OUT / safe_name(info["title"])
            have = {}  # already downloaded: id -> [extensions]
            if folder.is_dir():
                for p in folder.iterdir():
                    m = re.search(r"\[([\w-]{11})\]\.(\w+)$", p.name)
                    if m:
                        have.setdefault(m.group(1), []).append(m.group(2))
            return self._json(200, {**info, "have": have})
        self._json(404, {"error": "not found"})

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    try:
        srv = ThreadingHTTPServer((HOST, PORT), H)
    except OSError:  # already running: just open the browser
        if "--no-browser" not in sys.argv:
            webbrowser.open(f"http://{HOST}:{PORT}")
        sys.exit(0)
    threading.Thread(target=setup_tools, daemon=True).start()
    print(f"http://{HOST}:{PORT}  (Ctrl+C to quit)  output: {OUT}")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.5, lambda: webbrowser.open(f"http://{HOST}:{PORT}")).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
