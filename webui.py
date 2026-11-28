"""Clip Watcher web interface:  ./watch.sh --ui

A small web app that runs on YOUR computer only (127.0.0.1). From one page you can
  * paste a stream link, pick a profile and press Start (it runs clipwatcher.py for you),
  * watch the live log,
  * review the clips (keep / delete / copy the post text),
  * check your setup and save your AI key.
Nothing is uploaded anywhere. Clip Watcher itself still talks only to the stream and (if you set a key) the AI you chose.
"""
from __future__ import annotations

import collections
import json
import mimetypes
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import threading
import time
import types
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import review

HERE = Path(__file__).resolve().parent

# Ensure local .venv/Scripts, bin, and python scripts directories are always in PATH
for _cand in (HERE / ".venv" / "Scripts", HERE / ".venv" / "bin",
             Path(sys.executable).parent, Path(sys.prefix) / "Scripts"):
    if _cand.exists() and str(_cand) not in os.environ.get("PATH", ""):
        os.environ["PATH"] = str(_cand) + os.pathsep + os.environ.get("PATH", "")

PROFILES = ["auto", "gaming", "cricket", "movies", "sports", "podcast", "just-chatting", "irl", "highlights"]
LAYOUTS = ["auto", "crop", "split", "basecam", "half", "duo_split", "circle_cam", "podcast", "podcast_cut", "blur", "fit"]
KEY_NAMES = {"gemini": "GEMINI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}
DEFAULTS = {"source": "live", "auto_pilot": "on", "top": "0", "range": "", "url": "", "url2": "", "url3": "", "url4": "", "profile": "highlights", "category": "auto", "layout": "crop", "cam": "mid-left", "quality": "4k", "enhance": "shader", "streamer": "", "min_conf": "", "min_rating": "",
            "caption_style": "", "style": "", "extra": "", "sync_dir": "", "info_sync_dir": "",
            "safe_zone": "none", "reaction_zoom": "on", "tighten": "off", "focus": "viral", "watermark": "", "longform": "off",
            "auto_pilot1": "inherit",
            "auto_pilot2": "inherit", "top2": "0", "range2": "", "profile2": "", "layout2": "", "category2": "", "streamer2": "", "cam2": "", "focus2": "", "style2": "", "reaction_zoom2": "", "tighten2": "",
            "auto_pilot3": "inherit", "top3": "0", "range3": "", "profile3": "", "layout3": "", "category3": "", "streamer3": "", "cam3": "", "focus3": "", "style3": "", "reaction_zoom3": "", "tighten3": "",
            "auto_pilot4": "inherit", "top4": "0", "range4": "", "profile4": "", "layout4": "", "category4": "", "streamer4": "", "cam4": "", "focus4": "", "style4": "", "reaction_zoom4": "", "tighten4": ""}
BAD_EXTRA = {"--ui", "--review", "--selftest", "--doctor", "--preview", "--stop-file"}


# --------------------------------------------------------------------------- #
# settings + keys
# --------------------------------------------------------------------------- #
def load_settings(here: Path) -> dict:
    try:
        data = json.loads((here / "ui_settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    out = {k: str(data.get(k, v)) for k, v in DEFAULTS.items()}
    for tk in ("top", "top2", "top3", "top4"):
        if not out.get(tk, "").strip():
            out[tk] = "0"
    return out


def save_settings(here: Path, s: dict) -> None:
    clean = {k: str(s.get(k, DEFAULTS[k]))[:500] for k in DEFAULTS}
    (here / "ui_settings.json").write_text(json.dumps(clean, indent=1), encoding="utf-8")


def read_env(here: Path) -> dict:
    out = {}
    try:
        for line in (here / ".env").read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def key_state(here: Path) -> dict:
    env = read_env(here)
    res = {}
    for n, v in KEY_NAMES.items():
        val = env.get(v) or os.environ.get(v, "")
        if n == "gemini":
            res[n] = bool(val and (val.startswith("AIzaSy") or len(val) >= 20))
        elif n == "anthropic":
            res[n] = bool(val and val.startswith("sk-ant-") and len(val) >= 30)
        else:
            res[n] = bool(val)
    return res


def save_key(here: Path, name: str, value: str) -> bool:
    """Write KEY=value into .env (keeping other lines). Empty value removes the key."""
    var = KEY_NAMES.get(name)
    if not var or not re.fullmatch(r"[A-Za-z0-9_\-.]{0,300}", value or ""):
        return False
    path = here / ".env"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    out, done = [], False
    for line in lines:
        if line.strip().removeprefix("export ").split("=", 1)[0].strip() == var:
            if value and not done:
                out.append(f"{var}={value}")
            done = True
        else:
            out.append(line)
    if value and not done:
        out.append(f"{var}={value}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    if value:
        os.environ[var] = value
    else:
        os.environ.pop(var, None)
    return True


# --------------------------------------------------------------------------- #
# build the command line(s) from the form (supports 1 to 4 streams simultaneously)
# --------------------------------------------------------------------------- #
def extract_label(url: str, idx: int) -> str:
    url = url.strip()
    m_yt_h = re.search(r"youtube\.com/@([\w.-]+)", url, re.I)
    if m_yt_h:
        return m_yt_h.group(1).upper()
    m_yt_id = re.search(r"(?:v=|youtu\.be/)([\w-]{6,})", url)
    if m_yt_id:
        return f"YT_{m_yt_id.group(1)[:8]}"
    m_tw = re.search(r"twitch\.tv/([\w]+)", url, re.I)
    if m_tw:
        return m_tw.group(1).upper()
    m_kick = re.search(r"kick\.com/([\w-]+)", url, re.I)
    if m_kick:
        return m_kick.group(1).upper()
    if "/" not in url and "\\" not in url and "." not in url and len(url) > 2:
        return url.upper()
    p = Path(url)
    if p.suffix:
        return p.stem[:12].upper()
    return f"STREAM_{idx+1}"


def build_jobs(s: dict, here: Path, stop_file: Path | None = None) -> tuple[list[tuple[str, list[str], Path]] | None, str]:
    src = s.get("source", "live") or "live"
    slot_entries: list[tuple[int, str]] = []
    seen_urls: set[str] = set()
    for slot_num, k in ((1, "url"), (2, "url2"), (3, "url3"), (4, "url4")):
        v = (s.get(k) or "").strip()
        if v:
            for part in re.split(r"[\r\n,]+", v):
                p_clean = part.strip()
                if p_clean and not p_clean.startswith("#") and p_clean not in seen_urls:
                    seen_urls.add(p_clean)
                    slot_entries.append((slot_num, p_clean))

    if not slot_entries:
        return None, "Paste a stream link or channel name first." if src == "live" else "Paste the video link first."

    # Batch playlist & channel handle expansion (VOD mode only) while preserving each slot's settings
    expanded: list[tuple[int, str]] = []
    expanded_seen: set[str] = set()
    for slot_num, u in slot_entries:
        resolved = [u]
        if src == "vod":
            try:
                import clipwatcher
                resolved = clipwatcher.resolve_playlist_or_channel(u) or [u]
            except Exception:
                resolved = [u]
        for ru in resolved:
            if ru not in expanded_seen:
                expanded_seen.add(ru)
                expanded.append((slot_num, ru))

    if src not in ("live", "file", "vod"):
        return None, "Unknown source."

    for slot_num in (1, 2, 3, 4):
        sfx = "" if slot_num == 1 else str(slot_num)
        top_v = str(s.get(f"top{sfx}") or "").strip()
        if top_v and src != "live":
            if not (top_v.isdigit() and 0 <= int(top_v) <= 200):
                return None, "Number of clips must be 0 to 200."
        rg_v = str(s.get(f"range{sfx}") or "").strip()
        if rg_v and src != "live":
            if not re.fullmatch(r"[0-9:.]*-[0-9:.]*", rg_v):
                return None, "Time range should look like 1:00:00-3:30:00."
        prof_v = (s.get(f"profile{sfx}") or "").strip()
        if prof_v and prof_v != "inherit" and prof_v not in PROFILES:
            return None, "Unknown profile."
        lay_v = (s.get(f"layout{sfx}") or "").strip()
        if lay_v and lay_v != "inherit" and lay_v not in LAYOUTS:
            return None, "Unknown layout."
        foc_v = (s.get(f"focus{sfx}") or "").strip()
        if foc_v and foc_v not in ("inherit", "viral", "trending", "comedy", "gaming"):
            return None, "Unknown AI focus."
        sty_v = (s.get(f"style{sfx}") or "").strip()
        if sty_v and sty_v not in ("inherit", "classic", "bold", "neon", "minimal", "boxed"):
            return None, "Unknown text style."
        st_v = (s.get(f"streamer{sfx}") or "").strip()
        if st_v and (st_v.startswith("-") or len(st_v) > 60):
            return None, "Streamer name looks wrong."
        ap_v = (s.get(f"auto_pilot{slot_num}") or "").strip().lower()
        if ap_v and ap_v not in ("inherit", "on", "off"):
            return None, "Unknown AI Auto-Director mode."

    top = str(s.get("top", "")).strip()
    rg = str(s.get("range", "")).strip()
    sz = (s.get("safe_zone") or "").strip()
    if sz and sz not in ("none", "tiktok", "reels", "shorts"):
        return None, "Unknown safe zone."
    mc = s.get("min_conf", "")
    if mc and mc not in ("low", "med", "high"):
        return None, "Unknown confidence."
    mr = str(s.get("min_rating", "")).strip()
    if mr:
        if not (mr.isdigit() and 0 <= int(mr) <= 10):
            return None, "Minimum AI rating must be 0 to 10."
    cs = s.get("caption_style", "")
    if cs and cs not in ("words", "lines"):
        return None, "Unknown caption style."
    extra = (s.get("extra") or "").strip()
    parts = []
    if extra:
        try:
            parts = shlex.split(extra)
        except ValueError:
            return None, "The extra options have an unclosed quote."
        if any(p.split("=")[0] in BAD_EXTRA for p in parts):
            return None, "Those extra options can't be used here."

    prof = (s.get("profile") or "").strip()
    lay = (s.get("layout") or "").strip()
    cat = (s.get("category") or "").strip()
    st = (s.get("streamer") or "").strip()
    cam_main = (s.get("cam") or "").strip()
    foc_main = (s.get("focus") or "").strip()
    sty_main = (s.get("style") or "").strip()
    rz_main = (s.get("reaction_zoom") or "on").strip()
    tig_main = (s.get("tighten") or "off").strip()
    auto_pilot = (s.get("auto_pilot") or "off").strip().lower() == "on"

    def _slot_val(slot_num: int, key: str, main_val: str) -> str:
        sfx = "" if slot_num == 1 else str(slot_num)
        raw_v = (s.get(f"{key}{sfx}") or "").strip()
        if slot_num > 1:
            if key == "category":
                if raw_v in ("", "auto"):
                    return "auto"
                if raw_v == "inherit":
                    return main_val or "auto"
                return raw_v
            if key == "streamer":
                return raw_v  # Never inherit Slot 1's streamer into separate channels/videos
            if key == "range":
                return raw_v  # Never force Slot 1's video timestamps onto separate videos
            if key == "top":
                return raw_v  # Strictly individual per link; never copy Link 1's clip count
            return main_val if raw_v in ("", "inherit") else raw_v
        return raw_v or main_val

    jobs = []
    for idx, (slot_num, url) in enumerate(expanded):
        if src == "file":
            url_clean = url.strip('"').strip("'")
            if not url_clean:
                return None, "Paste the path of the video file."
            if not Path(url_clean).expanduser().is_file():
                return None, "I can't find that file. On Windows: hold Shift, right-click the file, 'Copy as path'."
            target_args = ["--file", url_clean]
        elif src == "vod":
            if url.startswith("-"):
                return None, "That doesn't look like a video link."
            target_args = ["--vod", url]
        else:  # live
            if url.startswith("-") or any(c in url for c in "\r\n\0"):
                return None, "That doesn't look like a stream link."
            target_args = [url]

        prof_i = _slot_val(slot_num, "profile", prof)
        lay_i = _slot_val(slot_num, "layout", lay)
        cat_i = _slot_val(slot_num, "category", cat)
        st_i = _slot_val(slot_num, "streamer", st)
        cam_i = _slot_val(slot_num, "cam", cam_main)
        foc_i = _slot_val(slot_num, "focus", foc_main)
        sty_i = _slot_val(slot_num, "style", sty_main)
        rz_i = _slot_val(slot_num, "reaction_zoom", rz_main)
        tig_i = _slot_val(slot_num, "tighten", tig_main)
        top_i = _slot_val(slot_num, "top", top)
        rg_i = _slot_val(slot_num, "range", rg)

        if src != "live":
            if not top_i or not top_i.isdigit() or int(top_i) < 1:
                return None, f"Set Clips (at least 1) for Link #{slot_num} before starting."

        ap_slot = (s.get(f"auto_pilot{slot_num}") or "inherit").strip().lower()
        if ap_slot == "on":
            use_auto_dir = True
        elif ap_slot == "off":
            use_auto_dir = (prof_i == "auto") or (lay_i == "auto")
        else:
            use_auto_dir = auto_pilot or (prof_i == "auto") or (lay_i == "auto")

        shared_args = []
        if top_i and src != "live":
            shared_args += ["--top", top_i]
        if use_auto_dir:
            shared_args += ["--auto-director"]
        else:
            if prof_i and prof_i != "auto":
                shared_args += ["--profile", prof_i]
            if lay_i and lay_i != "auto":
                shared_args += ["--layout", lay_i]
            if cam_i and not cam_i.startswith("-"):
                shared_args += ["--cam", cam_i]
        qual = (s.get("quality") or "").strip()
        if qual == "4k":
            shared_args += ["--out-height", "3840", "--crf", "14", "--quality", "4k"]
        elif qual == "2k":
            shared_args += ["--out-height", "2560", "--crf", "14", "--quality", "best"]
        elif qual == "1080p":
            shared_args += ["--out-height", "1920", "--crf", "16", "--quality", "best"]
        elif qual == "720p":
            shared_args += ["--out-height", "1280", "--crf", "18", "--quality", "720p"]

        label = extract_label(url, idx)
        if st_i:
            shared_args += ["--streamer", st_i]
        elif len(expanded) > 1 and not use_auto_dir and src == "live":
            shared_args += ["--streamer", label]

        if mc:
            shared_args += ["--min-conf", mc]
        if mr:
            shared_args += ["--min-rating", mr]
        if rg_i and src != "live":
            shared_args += ["--range", rg_i]
        if cs:
            shared_args += ["--caption-style", cs]
        if sty_i:
            shared_args += ["--style", sty_i]
        if sz and sz in ("none", "tiktok", "reels", "shorts"):
            shared_args += ["--safe-zone", sz]
        if rz_i == "off":
            shared_args += ["--no-reaction-zoom"]
        if tig_i == "on":
            shared_args += ["--tighten"]
        if (s.get("longform") or "off") == "on":
            shared_args += ["--longform"]
        if foc_i in ("viral", "trending", "comedy", "gaming"):
            shared_args += ["--focus", foc_i]
        wm = (s.get("watermark") or "").strip()
        if wm and not wm.startswith("-") and len(wm) <= 40:
            shared_args += ["--watermark", wm]
        enh = (s.get("enhance") or "").strip()
        if enh in ("off", "shader", "ai", "ai_max"):
            shared_args += ["--enhance", enh]
        if src == "live":
            ctrl_dir = here / "rec" / ".controls"
            ctrl_dir.mkdir(parents=True, exist_ok=True)
            shared_args += ["--control-dir", str(ctrl_dir)]
        if use_auto_dir:
            shared_args += ["--category", "auto"]
        elif cat_i:
            shared_args += ["--category", cat_i]
        sd = (s.get("sync_dir") or "").strip()
        if sd:
            shared_args += ["--sync-dir", sd]
        isd = (s.get("info_sync_dir") or "").strip()
        if isd:
            shared_args += ["--info-sync-dir", isd]
        if parts:
            shared_args += parts

        if stop_file is not None and len(expanded) == 1:
            sf = stop_file
        elif stop_file is not None:
            sf = stop_file.parent / f"{stop_file.stem}_{idx}{stop_file.suffix}"
        else:
            sf = here / f".stop_requested_{idx}"

        shared_args += ["--stop-file", str(sf)]
        jobs.append((label, target_args + shared_args, sf))

    return jobs, ""


def build_args(s: dict, stop_file: Path) -> tuple[list[str] | None, str]:
    jobs, err = build_jobs(s, stop_file.parent, stop_file)
    if not jobs:
        return None, err
    return jobs[0][1], ""


# runs clipwatcher.py as child process(es) - supports 1 to 4 streams
# --------------------------------------------------------------------------- #
class StreamWorker:
    def __init__(self, label: str, proc: subprocess.Popen, stop_file: Path, index: int, args: list[str]):
        self.label = label
        self.proc = proc
        self.stop_file = stop_file
        self.index = index
        self.args = args
        self.exit_code: int | None = None

    @property
    def running(self) -> bool:
        return self.proc.poll() is None


class Runner:
    def __init__(self, here: Path):
        self.here = here
        self.stop_file = here / ".stop_requested"
        self.workers: list[StreamWorker] = []
        self.lines: collections.deque = collections.deque(maxlen=4000)
        self.seq = 0
        self.clips = 0
        self.started = 0.0
        self.stopping = False
        self.source_mode = "live"
        self.progress_items: dict[str, dict] = {}
        self.lock = threading.Lock()

    @property
    def running(self) -> bool:
        return any(w.running for w in self.workers)

    def _add(self, text: str) -> None:
        text = text.rstrip()
        if not text:
            return
        with self.lock:
            self.seq += 1
            self.lines.append((self.seq, text))
            if " CLIP  " in text or " generated" in text.lower():
                self.clips += 1

    def start_multi(self, jobs: list[tuple[str, list[str], Path]]) -> tuple[bool, str]:
        if self.running:
            return False, "Engine is already clipping active streams."
        self.stop_file.unlink(missing_ok=True)
        for _, _, sf in jobs:
            sf.unlink(missing_ok=True)

        env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8", CLIPWATCHER_UI="1")
        for _c in (self.here / ".venv" / "Scripts", self.here / ".venv" / "bin",
                  Path(sys.executable).parent, Path(sys.prefix) / "Scripts"):
            if _c.exists():
                env["PATH"] = str(_c.resolve()) + os.pathsep + env.get("PATH", "")
        kw = {}
        if sys.platform == "win32":
            kw["creationflags"] = 0x08000000                       # no console window

        self.workers = []
        self.stopping = False
        self.clips = 0
        self.progress_items = {}
        self.started = time.time()

        stream_names = [j[0] for j in jobs]
        self._add(f"--- Launching {len(jobs)} stream(s): {', '.join(stream_names)}")

        py_exe = str(self.here / ".venv" / "Scripts" / "python.exe")
        if not Path(py_exe).exists():
            py_exe = str(self.here / ".venv" / "bin" / "python")
        if not Path(py_exe).exists():
            py_exe = sys.executable

        for idx, (label, args, sf) in enumerate(jobs):
            try:
                proc = subprocess.Popen([py_exe, "-u", str(self.here / "clipwatcher.py"), *args],
                                         cwd=str(self.here), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                         stdin=subprocess.DEVNULL, env=env, **kw)
            except OSError as e:
                return False, f"Could not start [{label}]: {e}"
            worker = StreamWorker(label, proc, sf, idx, args)
            self.workers.append(worker)
            threading.Thread(target=self._pump, args=(worker, len(jobs) > 1), daemon=True).start()

        return True, ""

    def start(self, args: list[str]) -> tuple[bool, str]:
        return self.start_multi([("STREAM", args, self.stop_file)])

    def _pump(self, worker: StreamWorker, multi: bool) -> None:
        proc = worker.proc
        label_prefix = f"[{worker.label}] " if multi else ""
        buf = b""
        while True:
            chunk = proc.stdout.read1(4096) if hasattr(proc.stdout, "read1") else proc.stdout.read(1)
            if not chunk:
                break
            buf += chunk
            parts = re.split(rb"[\r\n]", buf)
            buf = parts.pop()
            for p in parts:
                line = p.decode("utf-8", "replace").strip()
                if line:
                    if line.startswith("@@STATUS "):
                        continue
                    if line.startswith("@@PROGRESS "):
                        try:
                            prog = json.loads(line[11:])
                            if isinstance(prog, dict):
                                with self.lock:
                                    key = f"{worker.label}:{prog.get('clip', 'task')}"
                                    self.progress_items[key] = {**prog, "stream": worker.label}
                        except ValueError:
                            pass
                        continue
                    self._add(f"{label_prefix}{line}")
        if buf:
            line = buf.decode("utf-8", "replace").strip()
            if line and not line.startswith("@@STATUS ") and not line.startswith("@@PROGRESS "):
                self._add(f"{label_prefix}{line}")
        worker.exit_code = proc.wait()
        self._add(f"--- [{worker.label}] finished (exit code {worker.exit_code})" if multi
                  else f"--- finished (exit code {worker.exit_code})")
        if not self.running:
            self.stopping = False

    def stop(self) -> None:
        if not self.running:
            return
        self.stopping = True
        try:
            self.stop_file.write_text("stop", encoding="utf-8")
        except OSError:
            pass
        for w in self.workers:
            try:
                w.stop_file.write_text("stop", encoding="utf-8")
            except OSError:
                pass

        def killer():
            for _ in range(180):
                if not self.running:
                    return
                time.sleep(1)
            for w in self.workers:
                if w.running:
                    w.proc.terminate()
        threading.Thread(target=killer, daemon=True).start()

    def log_since(self, since: int) -> dict:
        with self.lock:
            rows = [(n, t) for n, t in self.lines if n > since]
        return {"lines": [{"n": n, "t": t} for n, t in rows], "next": self.seq}

    def state(self) -> dict:
        active = [w.label for w in self.workers if w.running]
        status = f"{len(active)} stream(s) running: {', '.join(active)}" if active else "Idle"
        with self.lock:
            latest_by_stream = {}
            for k, v in self.progress_items.items():
                sname = v.get("stream") or k.split(":", 1)[0]
                latest_by_stream[sname] = v
            progs = list(latest_by_stream.values())[-6:]
        return {"running": self.running, "stopping": self.stopping and self.running, "status": status,
                "clips": self.clips, "started": self.started if self.running else 0,
                "active_streams": active, "stream_count": len(self.workers),
                "source_mode": self.source_mode, "progress": progs}


def run_doctor(here: Path) -> str:
    py_exe = str(here / ".venv" / "Scripts" / "python.exe")
    if not Path(py_exe).exists():
        py_exe = str(here / ".venv" / "bin" / "python")
    if not Path(py_exe).exists():
        py_exe = sys.executable
    try:
        r = subprocess.run([py_exe, str(here / "clipwatcher.py"), "--doctor"], cwd=str(here),
                           capture_output=True, text=True, timeout=60, encoding="utf-8", errors="replace")
        return (r.stdout + r.stderr).strip()
    except (OSError, subprocess.SubprocessError) as e:
        return f"Could not run the check: {e}"


def open_folder(path: Path) -> bool:
    try:
        path.mkdir(exist_ok=True)
        if sys.platform == "win32":
            os.startfile(str(path))  # noqa: S606
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------- #
# the page
# --------------------------------------------------------------------------- #
PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ClipWatcher AI Pro · 3D Director Studio</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet">
<style>
:root {
  --bg: #05070e;
  --glass: rgba(13, 18, 32, 0.74);
  --glass-hi: rgba(22, 29, 52, 0.86);
  --surface: rgba(10, 14, 25, 0.92);
  --border: rgba(148, 163, 184, 0.14);
  --border-glow: rgba(56, 189, 248, 0.45);
  --cyan: #22d3ee;
  --indigo: #6366f1;
  --violet: #a855f7;
  --emerald: #10b981;
  --rose: #f43f5e;
  --amber: #f59e0b;
  --grad: linear-gradient(135deg, #06b6d4 0%, #6366f1 55%, #a855f7 100%);
  --text: #f8fafc;
  --muted: #94a3b8;
  --dim: #64748b;
  --bg-dark: #05070e;
  --bg-card: var(--glass);
  --card-bg: rgba(13, 18, 32, 0.94);
  --bg-card-hover: var(--glass-hi);
  --bg-input: var(--surface);
  --border-focus: rgba(34, 211, 238, 0.55);
  --primary: var(--indigo);
  --primary-gradient: var(--grad);
  --accent-cyan: var(--cyan);
  --accent-gold: var(--amber);
  --success: var(--emerald);
  --danger: var(--rose);
  --text-main: var(--text);
  --text-muted: var(--muted);
  --text-dim: var(--dim);
  --log-bg: #050811;
  --radius-lg: 18px;
  --radius-md: 12px;
  --radius-full: 9999px;
  --shadow-card: 0 22px 55px rgba(0, 0, 0, 0.52);
}

* { box-sizing: border-box; margin: 0; padding: 0; }
body {
  background: var(--bg);
  color: var(--text);
  font-family: 'Plus Jakarta Sans', system-ui, -apple-system, sans-serif;
  line-height: 1.45;
  min-height: 100vh;
  overflow-x: hidden;
  padding-bottom: 64px;
}

#studio3d { position: fixed; inset: 0; width: 100%; height: 100%; z-index: 0; pointer-events: none; opacity: 0.9; }
.studio-ambient {
  position: fixed; inset: 0; z-index: 0; pointer-events: none;
  background:
    radial-gradient(650px circle at 12% 10%, rgba(34, 211, 238, 0.11), transparent 55%),
    radial-gradient(700px circle at 88% 15%, rgba(168, 85, 247, 0.12), transparent 58%),
    radial-gradient(800px circle at 50% 95%, rgba(99, 102, 241, 0.08), transparent 60%);
}

::-webkit-scrollbar { width: 7px; height: 7px; }
::-webkit-scrollbar-track { background: transparent; }
::-webkit-scrollbar-thumb { background: rgba(148,163,184,0.24); border-radius: 6px; }
::-webkit-scrollbar-thumb:hover { background: rgba(56,189,248,0.45); }

.wrap { position: relative; z-index: 1; max-width: 1320px; margin: 0 auto; padding: 0 22px; }

/* Header */
header { display: flex; align-items: center; justify-content: space-between; padding: 20px 0 18px; gap: 16px; flex-wrap: wrap; border-bottom: 1px solid var(--border); margin-bottom: 24px; }
.brand { display: flex; align-items: center; gap: 14px; perspective: 650px; }
.brand-icon {
  width: 44px; height: 44px; border-radius: 14px; background: var(--grad);
  display: flex; align-items: center; justify-content: center;
  font-size: 21px; font-weight: 800; color: #fff;
  box-shadow: 0 10px 28px rgba(99,102,241,0.45), inset 0 1px 1px rgba(255,255,255,0.4);
  transform: rotateX(10deg) rotateY(-12deg); transition: transform 0.35s cubic-bezier(.16,1,.3,1);
}
.brand:hover .brand-icon { transform: rotateX(0deg) rotateY(0deg) scale(1.06); }
.brand-info h1 {
  font-size: 20px; font-weight: 800; letter-spacing: -0.4px;
  background: linear-gradient(120deg, #fff 30%, #67e8f9 100%);
  -webkit-background-clip: text; -webkit-text-fill-color: transparent;
}
.brand-info .tagline { font-size: 11.5px; color: var(--muted); display: flex; align-items: center; gap: 8px; font-weight: 600; }

.status-pill {
  display: inline-flex; align-items: center; gap: 8px; padding: 7px 14px; border-radius: 999px;
  background: var(--glass); border: 1px solid var(--border); backdrop-filter: blur(12px);
  font-size: 12.5px; font-weight: 700; color: var(--muted);
}
.status-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--dim); }
.status-pill.run { border-color: rgba(16,185,129,0.45); color: #34d399; }
.status-pill.run .status-dot { background: var(--emerald); box-shadow: 0 0 12px var(--emerald); animation: pulse 1.4s infinite; }
.status-pill.stop { border-color: rgba(245,158,11,0.45); color: #fbbf24; }
.status-pill.stop .status-dot { background: var(--amber); }
@keyframes pulse { 0% { box-shadow: 0 0 0 0 rgba(16,185,129,.7); } 70% { box-shadow: 0 0 0 8px rgba(16,185,129,0); } 100% { box-shadow: 0 0 0 0 rgba(16,185,129,0); } }

nav { display: flex; gap: 4px; padding: 5px; background: var(--glass); border: 1px solid var(--border); border-radius: 999px; backdrop-filter: blur(14px); }
nav button {
  border: 0; background: transparent; color: var(--muted); font: 600 13px/1 inherit;
  padding: 9px 18px; border-radius: 999px; cursor: pointer; display: flex; align-items: center; gap: 7px; transition: all .2s ease;
}
nav button:hover { color: #fff; }
nav button.on { background: var(--grad); color: #fff; box-shadow: 0 6px 20px rgba(99,102,241,0.4); }
.badge { background: rgba(255,255,255,0.22); padding: 2px 7px; border-radius: 999px; font-size: 11px; font-weight: 800; }

/* Studio 2-Pane Workspace & Glass */
.card, .glass-panel {
  background: var(--glass); backdrop-filter: blur(22px) saturate(135%);
  border: 1px solid var(--border); border-radius: 22px; padding: 20px; margin-bottom: 20px;
  box-shadow: var(--shadow-card), inset 0 1px 0 rgba(255,255,255,0.06); position: relative;
}
.card-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px; }
.card-title { font-size: 16px; font-weight: 800; color: #fff; display: flex; align-items: center; gap: 9px; }

.studio-grid { display: grid; grid-template-columns: minmax(0, 1.46fr) minmax(310px, 0.80fr); gap: 22px; align-items: start; }
@media (max-width: 980px) { .studio-grid { grid-template-columns: 1fr; } }

.grid { display: grid; gap: 14px; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); }
.grid-3 { display: grid; gap: 14px; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); }

label { display: block; font-size: 12px; font-weight: 600; color: var(--muted); margin-bottom: 6px; }
input, select, textarea {
  width: 100%; font-family: inherit; font-size: 13.5px; background: var(--surface); color: #fff;
  border: 1px solid var(--border); border-radius: 11px; padding: 10px 13px; outline: none; transition: border-color .2s, box-shadow .2s;
}
input:focus, select:focus, textarea:focus { border-color: var(--cyan); box-shadow: 0 0 0 3px rgba(34,211,238,0.14); }
input::placeholder { color: var(--dim); }

/* Interactive Controls replacing dropdown walls */
.source-pills { display: flex; gap: 6px; padding: 4px; background: var(--surface); border: 1px solid var(--border); border-radius: 14px; flex-wrap: wrap; }
.source-pill {
  padding: 8px 15px; border-radius: 10px; font-size: 12.5px; font-weight: 700; color: var(--muted);
  cursor: pointer; display: flex; align-items: center; gap: 7px; transition: all .2s; user-select: none;
}
.source-pill:hover { color: #fff; }
.source-pill.active { background: linear-gradient(135deg, rgba(34,211,238,0.18), rgba(99,102,241,0.28)); color: #fff; border: 1px solid rgba(56,189,248,0.42); box-shadow: 0 4px 16px rgba(34,211,238,0.15); }
.source-icon { font-size: 16px; }

/* Sleek Multi-Link Queue Cards (Zero Congestion) */
.top-command { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 14px; }
.ai-hero {
  background: linear-gradient(135deg, rgba(34,211,238,0.09), rgba(99,102,241,0.14));
  border: 1px solid rgba(56,189,248,0.30); border-radius: 16px; padding: 12px 14px; margin-bottom: 14px;
}
.link-queue { display: grid; gap: 10px; margin-bottom: 12px; }
.link-card {
  background: rgba(8, 12, 24, 0.84); border: 1px solid rgba(148,163,184,0.16);
  border-radius: 15px; padding: 11px 13px; transition: border-color .2s, box-shadow .2s, background .2s;
}
.link-card:hover { border-color: rgba(148,163,184,0.30); }
.link-card.selected {
  border-color: rgba(34,211,238,0.62);
  background: linear-gradient(145deg, rgba(34,211,238,0.07), rgba(13,18,34,0.94));
  box-shadow: 0 10px 26px rgba(34,211,238,0.10), inset 0 1px 0 rgba(255,255,255,0.06);
}
.link-row { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; }
.link-num {
  min-width: 32px; height: 34px; border-radius: 10px; border: 1px solid var(--border);
  background: rgba(255,255,255,0.04); color: var(--muted); font: 800 12px/1 inherit;
  cursor: pointer; display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0; transition: all .18s;
}
.link-card.selected .link-num { background: var(--grad); color: #fff; border-color: transparent; box-shadow: 0 4px 14px rgba(99,102,241,0.45); }
.link-url-box {
  flex: 1 1 215px; min-width: 0; display: flex; align-items: center; gap: 7px;
  background: rgba(5,8,17,0.92); border: 1px solid rgba(148,163,184,0.16); border-radius: 10px; padding: 2px 10px;
  transition: border-color .2s, box-shadow .2s;
}
.link-url-box:focus-within { border-color: var(--cyan); box-shadow: 0 0 0 3px rgba(34,211,238,0.13); }
.link-url-box input { background: transparent; border: none; box-shadow: none; padding: 7px 0; font-size: 13.5px; }
.link-mini-field {
  display: inline-flex; align-items: center; gap: 5px; height: 36px; margin: 0;
  background: rgba(15,23,42,0.88); border: 1px solid rgba(148,163,184,0.18); border-radius: 10px; padding: 0 9px;
}
.link-mini-field:focus-within { border-color: var(--cyan); }
.link-mini-field.needs-clips { border-color: rgba(245,158,11,0.65); background: rgba(245,158,11,0.08); box-shadow: 0 0 0 2px rgba(245,158,11,0.10); }
.link-mini-field span { font-size: 10px; font-weight: 800; color: var(--dim); text-transform: uppercase; letter-spacing: .35px; white-space: nowrap; }
.link-mini-field input { background: transparent; border: none; box-shadow: none; padding: 2px 0; font-size: 12.5px; font-weight: 700; color: #fff; }
.link-mini-field input::placeholder { color: rgba(148,163,184,0.34); font-weight: 500; }
.link-chips { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; margin-top: 8px; }
.chip-list { display: flex; align-items: center; gap: 5px; flex-wrap: wrap; }
.cfg-chip {
  display: inline-flex; align-items: center; gap: 4px; padding: 3px 8px; border-radius: 999px;
  font-size: 11px; font-weight: 700; background: rgba(255,255,255,0.04); border: 1px solid rgba(148,163,184,0.14); color: #cbd5e1;
}
.cfg-chip.ai { background: rgba(34,211,238,0.12); border-color: rgba(34,211,238,0.34); color: #67e8f9; }
.cfg-chip.acc { background: rgba(99,102,241,0.14); border-color: rgba(129,140,248,0.30); color: #c7d2fe; }
.cfg-chip.warn { background: rgba(245,158,11,0.14); border-color: rgba(245,158,11,0.45); color: #fbbf24; }
.icon-btn { padding: 6px 9px !important; font-size: 11.5px !important; border-radius: 9px !important; height: 34px; }
.inspector-shell {
  background: rgba(8,12,24,0.72); border: 1px solid rgba(99,102,241,0.25);
  border-radius: 18px; padding: 15px; margin-top: 12px;
}

.url-box { position: relative; margin-top: 12px; margin-bottom: 12px; }
.url-input-wrap {
  position: relative; display: flex; align-items: center;
  background: var(--surface); border: 1px solid var(--border); border-radius: 14px; padding: 4px 10px 4px 42px;
  transition: border-color .2s, box-shadow .2s;
}
.url-input-wrap:focus-within { border-color: var(--cyan); box-shadow: 0 0 0 3px rgba(34,211,238,0.14); }
.url-input-wrap input { background: transparent; border: none; box-shadow: none; padding: 10px 4px; font-size: 14.5px; }
.url-icon { position: absolute; left: 14px; color: var(--muted); font-size: 17px; }

.presets-bar { display: flex; align-items: center; gap: 7px; margin: 10px 0 14px; flex-wrap: wrap; }
.preset-chip {
  background: rgba(255,255,255,0.035); border: 1px solid var(--border); border-radius: 999px;
  padding: 6px 12px; font-size: 12px; font-weight: 600; color: var(--muted); cursor: pointer; transition: all .18s;
}
.preset-chip:hover { border-color: rgba(56,189,248,0.5); color: #fff; transform: translateY(-1px); }
.preset-chip.on { background: linear-gradient(135deg, rgba(34,211,238,0.2), rgba(99,102,241,0.28)); color: #fff; border-color: var(--cyan); box-shadow: 0 4px 16px rgba(34,211,238,0.18); }

.dock-tabs { display: flex; gap: 6px; padding: 4px; background: var(--surface); border: 1px solid var(--border); border-radius: 13px; margin-bottom: 14px; }
.dock-tab { flex: 1; border: 0; background: transparent; color: var(--muted); font: 700 12.5px inherit; padding: 9px 10px; border-radius: 9px; cursor: pointer; transition: all .2s; text-align: center; }
.dock-tab.on { background: rgba(99,102,241,0.24); color: #fff; box-shadow: inset 0 0 0 1px rgba(129,140,248,0.45); }

.layout-tiles { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 9px; }
@media (max-width: 680px) { .layout-tiles { grid-template-columns: repeat(2, 1fr); } }
.lay-tile {
  background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
  padding: 9px 6px 8px; cursor: pointer; text-align: center; transition: all .2s;
  display: flex; flex-direction: column; align-items: center; gap: 6px;
}
.lay-tile:hover { border-color: rgba(148,163,184,0.38); transform: translateY(-2px); }
.lay-tile.on { border-color: var(--cyan); background: linear-gradient(160deg, rgba(34,211,238,0.16), rgba(99,102,241,0.16)); box-shadow: 0 0 20px rgba(34,211,238,0.18); }
.lay-wire { width: 34px; height: 54px; border-radius: 6px; border: 1.5px solid rgba(148,163,184,0.35); background: #0b1120; position: relative; overflow: hidden; display: flex; flex-direction: column; }
.lay-tile.on .lay-wire { border-color: var(--cyan); }
.lay-name { font-size: 11px; font-weight: 700; color: var(--muted); }
.lay-tile.on .lay-name { color: #fff; }
.wf-cam { background: rgba(34,211,238,0.45); }
.wf-game { background: rgba(99,102,241,0.25); flex: 1; }

.corner-pad { display: flex; gap: 16px; align-items: center; margin-top: 14px; background: var(--surface); border: 1px solid var(--border); border-radius: 14px; padding: 12px 14px; flex-wrap: wrap; }
.screen-map { width: 156px; height: 88px; border-radius: 9px; border: 1px solid rgba(148,163,184,0.25); background: linear-gradient(145deg, #0b1222, #111827); position: relative; flex-shrink: 0; }
.cam-dot { position: absolute; width: 22px; height: 14px; border-radius: 4px; border: 1px solid rgba(148,163,184,0.45); background: rgba(255,255,255,0.06); cursor: pointer; transition: all .15s; }
.cam-dot:hover { border-color: var(--cyan); background: rgba(34,211,238,0.25); }
.cam-dot.on { background: var(--cyan); border-color: #fff; box-shadow: 0 0 12px var(--cyan); }

.seg-pills { display: flex; gap: 6px; flex-wrap: wrap; }
.seg-pill { border: 1px solid var(--border); background: var(--surface); color: var(--muted); font: 600 12px inherit; padding: 7px 12px; border-radius: 10px; cursor: pointer; transition: all .16s; }
.seg-pill:hover { color: #fff; border-color: rgba(148,163,184,0.35); }
.seg-pill.on { background: linear-gradient(135deg, rgba(34,211,238,0.2), rgba(99,102,241,0.28)); color: #fff; border-color: var(--cyan); }

.switch-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 11px 14px; }
.toggle-sw { width: 44px; height: 24px; border-radius: 999px; background: rgba(148,163,184,0.22); position: relative; cursor: pointer; transition: background .2s; flex-shrink: 0; border: 1px solid rgba(255,255,255,0.1); }
.toggle-sw::after { content: ""; position: absolute; width: 18px; height: 18px; border-radius: 50%; top: 2px; left: 2px; background: #cbd5e1; transition: transform .2s cubic-bezier(.34,1.56,.64,1), background .2s; }
.toggle-sw.on { background: var(--grad); border-color: rgba(34,211,238,0.6); }
.toggle-sw.on::after { transform: translateX(20px); background: #fff; box-shadow: 0 2px 8px rgba(0,0,0,0.4); }

/* 3D Right Monitor Stage */
.stage-card {
  position: sticky; top: 18px;
  background: radial-gradient(circle at 50% 35%, rgba(99,102,241,0.18), rgba(10,14,25,0.90) 72%);
  border: 1px solid rgba(99,102,241,0.28); border-radius: 22px; padding: 18px;
  display: flex; flex-direction: column; align-items: center; gap: 14px; perspective: 1150px;
  box-shadow: 0 24px 60px rgba(0,0,0,0.55);
}
@media (max-width: 980px) { .stage-card { position: static; } }
.phone-3d {
  width: 226px; height: 400px; border-radius: 30px; background: linear-gradient(160deg, #1e293b, #090d16);
  padding: 8px; position: relative; transform-style: preserve-3d; transform: rotateY(-8deg) rotateX(4deg);
  transition: transform 0.18s ease-out;
  box-shadow: -18px 24px 45px rgba(0,0,0,0.72), 0 0 36px rgba(34,211,238,0.18), inset 0 0 0 1px rgba(255,255,255,0.16);
}
.phone-screen { width: 100%; height: 100%; border-radius: 23px; overflow: hidden; background: #070b14; position: relative; display: flex; flex-direction: column; transform: translateZ(6px); transform-style: preserve-3d; }
.phone-notch { position: absolute; top: 8px; left: 50%; transform: translateX(-50%) translateZ(20px); width: 56px; height: 12px; border-radius: 999px; background: #02040a; z-index: 9; }
.prev-layer { width: 100%; height: 100%; display: flex; flex-direction: column; position: relative; background: radial-gradient(circle at 50% 45%, #1e293b 0%, #090d16 100%); }
.prev-hook { position: absolute; top: 44px; left: 14px; right: 14px; text-align: center; font: 800 10.5px/1.25 inherit; color: #fff; background: rgba(2,6,23,0.72); border: 1px solid rgba(255,255,255,0.16); border-radius: 8px; padding: 5px 7px; z-index: 6; transform: translateZ(24px); box-shadow: 0 8px 18px rgba(0,0,0,0.45); }
.prev-wm { position: absolute; top: 24px; right: 12px; font-size: 9px; font-weight: 700; color: rgba(255,255,255,0.68); z-index: 7; transform: translateZ(22px); }
.prev-subs { position: absolute; left: 12px; right: 12px; bottom: 52px; text-align: center; font: 800 13px/1.2 inherit; text-shadow: 0 2px 6px #000; z-index: 6; transform: translateZ(28px); transition: bottom .2s ease; }
.prev-subs span { color: #facc15; }
.prev-safe { position: absolute; inset: 0; pointer-events: none; z-index: 5; }
.prev-circle-cam { position: absolute; top: 26px; left: 12px; width: 64px; height: 64px; border-radius: 50%; background: linear-gradient(135deg,#22d3ee,#6366f1); border: 2.5px solid #fff; display: flex; align-items: center; justify-content: center; font-size: 24px; box-shadow: 0 10px 24px rgba(0,0,0,0.6); transform: translateZ(28px); z-index: 6; }
.prev-pip-cam { position: absolute; left: 12px; bottom: 88px; width: 86px; height: 62px; border-radius: 9px; background: linear-gradient(135deg,#0e7490,#312e81); border: 2px solid #22d3ee; display: flex; align-items: center; justify-content: center; font-size: 20px; box-shadow: 0 10px 24px rgba(0,0,0,0.65); transform: translateZ(26px); z-index: 6; }

/* Buttons & Terminal */
.btn {
  font: 600 13.5px inherit; padding: 10px 16px; border-radius: 12px; border: 1px solid var(--border);
  background: var(--glass-hi); color: #fff; cursor: pointer; display: inline-flex; align-items: center; justify-content: center; gap: 7px; transition: all .18s;
}
.btn:hover:not(:disabled) { border-color: rgba(56,189,248,0.5); transform: translateY(-1px); }
.btn.primary { background: var(--grad); border: none; font-weight: 800; padding: 13px 22px; box-shadow: 0 8px 26px rgba(99,102,241,0.42), inset 0 1px 0 rgba(255,255,255,0.28); }
.btn.primary:hover:not(:disabled) { box-shadow: 0 12px 32px rgba(34,211,238,0.45); transform: translateY(-2px); }
.btn.danger { background: rgba(244,63,94,0.14); border-color: rgba(244,63,94,0.35); color: #fda4af; }
.btn.danger:hover:not(:disabled) { background: rgba(244,63,94,0.26); color: #fff; }
.btn:disabled { opacity: 0.45; cursor: not-allowed; transform: none !important; }

.terminal-card { margin-top: 18px; background: var(--log-bg); border: 1px solid var(--border); border-radius: 18px; overflow: hidden; box-shadow: var(--shadow-card); }
.terminal-header { background: rgba(15,23,42,0.72); padding: 10px 16px; display: flex; align-items: center; justify-content: space-between; border-bottom: 1px solid var(--border); }
.mac-dots { display: flex; gap: 6px; }
.mac-dot { width: 10px; height: 10px; border-radius: 50%; }
.mac-dot.red { background: #ff5f56; } .mac-dot.yellow { background: #ffbd2e; } .mac-dot.green { background: #27c93f; }
.terminal-title { font: 700 11.5px 'JetBrains Mono', monospace; color: var(--muted); letter-spacing: .5px; }
#log { padding: 14px 18px; height: 300px; overflow-y: auto; font: 12.5px/1.6 'JetBrains Mono', monospace; color: #e2e8f0; white-space: pre-wrap; word-break: break-word; }
#log .clip { color: #34d399; font-weight: 700; background: rgba(16,185,129,0.1); padding: 2px 6px; border-radius: 4px; display: inline-block; }
#log .title { color: #fbbf24; font-weight: 600; }
#log .err { color: #fb7185; background: rgba(244,63,94,0.12); padding: 2px 6px; border-radius: 4px; }
#log .sys { color: #38bdf8; }

/* 3D Clips Gallery */
.gallery-bar { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 20px; flex-wrap: wrap; }
.filter-group { display: flex; gap: 4px; padding: 4px; background: var(--glass); border: 1px solid var(--border); border-radius: 999px; }
.filter-btn { background: transparent; border: 0; color: var(--muted); font: 600 12.5px inherit; padding: 6px 14px; border-radius: 999px; cursor: pointer; transition: all .15s; }
.filter-btn.active { background: var(--grad); color: #fff; }
#grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 20px; perspective: 1200px; }
.clip-card { background: var(--glass); backdrop-filter: blur(18px); border: 1px solid var(--border); border-radius: 18px; overflow: hidden; display: flex; flex-direction: column; transform-style: preserve-3d; transition: transform .24s cubic-bezier(.16,1,.3,1), border-color .22s, box-shadow .22s; box-shadow: 0 18px 40px rgba(0,0,0,0.45); }
.clip-card:hover { transform: translateY(-6px) rotateX(2deg); border-color: rgba(34,211,238,0.45); box-shadow: 0 24px 55px rgba(0,0,0,0.65), 0 0 28px rgba(34,211,238,0.12); }
.clip-card.kept { border-color: rgba(16,185,129,0.55); box-shadow: 0 0 22px rgba(16,185,129,0.16); }
.video-wrap { position: relative; width: 100%; aspect-ratio: 9/16; background: #000; }
.video-wrap video { width: 100%; height: 100%; object-fit: cover; display: block; }
@keyframes enhSpin { to { transform: rotate(360deg); } }
.enh-overlay {
  position: absolute; inset: 0; z-index: 12; background: rgba(2,6,23,0.78);
  backdrop-filter: blur(6px); display: flex; flex-direction: column;
  align-items: center; justify-content: center; gap: 10px; padding: 16px;
  text-align: center; pointer-events: auto;
}
.enh-ring-box { position: relative; width: 96px; height: 96px; display: flex; align-items: center; justify-content: center; }
.enh-ring-orbit {
  position: absolute; inset: -6px; border-radius: 50%;
  border: 2px solid transparent; border-top-color: #f59e0b; border-right-color: rgba(34,211,238,0.55);
  animation: enhSpin 1.1s linear infinite;
}
.enh-ring-pct { font-size: 21px; font-weight: 900; color: #fff; text-shadow: 0 2px 10px rgba(34,211,238,0.5); }
.enh-ring-badge { font-size: 11px; font-weight: 800; letter-spacing: 0.5px; color: #fde68a; background: rgba(245,158,11,0.18); border: 1px solid rgba(245,158,11,0.45); padding: 3px 10px; border-radius: 999px; }
.enh-ring-detail { font-size: 11.5px; color: #cbd5e1; max-width: 92%; line-height: 1.35; }
.score-badge { position: absolute; top: 10px; left: 10px; padding: 4px 10px; border-radius: 999px; font: 800 11.5px inherit; color: #fff; backdrop-filter: blur(8px); box-shadow: 0 2px 10px rgba(0,0,0,0.4); }
.duration-badge { position: absolute; top: 10px; right: 10px; background: rgba(2,6,23,0.75); backdrop-filter: blur(8px); color: #e2e8f0; font: 700 11px inherit; padding: 4px 9px; border-radius: 999px; }
.clip-content { padding: 15px; display: flex; flex-direction: column; gap: 9px; flex: 1; }
.clip-title { font-size: 14.5px; font-weight: 800; color: #fff; line-height: 1.3; }
.signal-chips { display: flex; flex-wrap: wrap; gap: 5px; }
.signal-chip { font-size: 10.5px; font-weight: 700; text-transform: uppercase; padding: 2px 7px; border-radius: 6px; background: rgba(99,102,241,0.15); color: #a5b4fc; border: 1px solid rgba(99,102,241,0.28); }
.clip-actions { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: auto; padding-top: 8px; }
.clip-actions button { width: 100%; font-size: 12.5px; padding: 8px 10px; }
.copy-post-btn { grid-column: span 2; }
pre.doc { background: var(--log-bg); border: 1px solid var(--border); color: #cbd5e1; padding: 14px; border-radius: 12px; font: 12.5px/1.5 'JetBrains Mono', monospace; white-space: pre-wrap; margin-top: 12px; }
.hide { display: none !important; }
.empty { grid-column: 1 / -1; text-align: center; padding: 60px 20px; color: var(--muted); }
</style>
</head>
<body>
<canvas id="studio3d"></canvas>
<div class="studio-ambient"></div>
<div class="wrap">

<header>
  <div class="brand">
    <div class="brand-icon">⚡</div>
    <div class="brand-info">
      <h1>CLIPWATCHER 3D STUDIO</h1>
      <div class="tagline">
        <span>AI Viral Director</span><span>·</span>
        <span style="color:var(--accent-cyan); font-weight:700;">Hardware QSV Accelerated</span>
      </div>
    </div>
  </div>

  <div class="header-center">
    <div id="pill" class="status-pill"><span class="status-dot"></span><span id="pilltxt">Engine Idle</span></div>
  </div>

  <nav>
    <button data-t="run" class="on"><span>⚡</span> 3D Studio</button>
    <button data-t="clips"><span>🎬</span> Clips Library <span id="clipcountbadge" class="badge">0</span></button>
    <button data-t="setup"><span>⚙️</span> Setup &amp; Scout</button>
  </nav>
</header>

<!-- TAB 1: RUN / 3D STUDIO -->
<section id="t-run">
  <div class="studio-grid">
    <div class="glass-panel" style="margin-bottom:0;">
      <div class="top-command">
        <div class="source-pills">
          <div class="source-pill active" data-src="live"><span class="source-icon">🔴</span> Live</div>
          <div class="source-pill" data-src="vod"><span class="source-icon">🎬</span> VOD / Link</div>
          <div class="source-pill" data-src="file"><span class="source-icon">📁</span> Local File</div>
        </div>
        <div id="live" style="font-size:12px; color:var(--accent-cyan); font-weight:700;"></div>
      </div>
      <select id="source" class="hide"><option value="live">Live</option><option value="vod">VOD</option><option value="file">File</option></select>

      <!-- AI Auto-Director Hero Bar -->
      <div id="ap_card" class="ai-hero">
        <div style="display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap;">
          <div style="display:flex; align-items:center; gap:10px;">
            <div class="toggle-sw" id="sw_auto" onclick="toggleAutoPilot()"></div>
            <div>
              <div style="font-size:13.5px; font-weight:800; color:#fff;">🤖 AI Auto-Director <span id="ap_badge" style="font-size:11px; color:var(--cyan); margin-left:4px;">ACTIVE · ALL LINKS</span></div>
              <div style="font-size:11.5px; color:var(--muted);">Watches each link's frames &amp; title independently — equal AI framing, category &amp; zoom per video</div>
            </div>
          </div>
          <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap;">
            <button type="button" class="btn" id="btn_auto_inspect" style="padding:7px 12px; font-size:12px; border-color:rgba(34,211,238,0.45); color:var(--cyan);" onclick="runAutoInspect()">✨ Inspect &amp; Preview</button>
            <button type="button" class="btn" id="btn_toggle_manual" style="padding:7px 11px; font-size:12px;" onclick="toggleManualDock()">🎛 Customize</button>
          </div>
        </div>
        <div id="ap_reason" class="hide" style="margin-top:9px; padding:9px 11px; border-radius:10px; background:rgba(5,8,17,0.68); border-left:3px solid var(--cyan); font-size:12px; color:#e2e8f0;"></div>
      </div>

      <!-- Sleek Multi-Video Queue (Zero Congestion, 100% Equal Cards 1..4) -->
      <div class="link-queue">
        <div id="channel1_box" class="link-card selected">
          <div class="link-row">
            <button type="button" class="link-num" onclick="selectStudioSlot(1)" title="Select Link 1 in Studio">#1</button>
            <div class="link-url-box">
              <span style="color:var(--muted); font-size:15px;">🔗</span>
              <input id="url" placeholder="https://www.youtube.com/watch?v=... or twitch.tv/shroud or kick.com/xqc" autocomplete="off">
            </div>
            <label id="top_wrap_1" class="link-mini-field vod-only-slot hide" title="Clips to generate from Link 1 (set >= 1 to start)">
              <span>Clips</span>
              <input id="top" value="0" inputmode="numeric" placeholder="0" style="width:36px; text-align:center;" oninput="onInlineSlotChange(1,'top',this.value)">
            </label>
            <label class="link-mini-field vod-only-slot hide" title="Optional timestamp span inside Link 1 (e.g. 1:00-5:00)">
              <span>Range</span>
              <input id="range" placeholder="optional" style="width:72px;" oninput="onInlineSlotChange(1,'range',this.value)">
            </label>
            <button type="button" class="seg-pill" id="slot_mode_btn_1" style="padding:6px 10px; font-size:11px; white-space:nowrap;" onclick="toggleSlotAuto(1)">🤖 AI</button>
            <button type="button" class="btn icon-btn" id="btn_inspect_1" style="border-color:rgba(34,211,238,0.4); color:var(--cyan);" onclick="runAutoInspect(1)" title="AI Inspect Link 1">✨</button>
          </div>
          <div class="link-chips">
            <div class="chip-list" id="slot_status_1"></div>
            <button type="button" class="btn icon-btn" id="btn_studio_1" style="padding:3px 10px !important; height:26px; font-size:11px !important;" onclick="selectStudioSlot(1, true)">🎛 Customize</button>
          </div>
          <div id="inspect_card_1" class="hide" style="margin-top:8px; padding:8px 10px; border-radius:9px; background:rgba(5,8,17,0.72); border-left:3px solid var(--cyan); font-size:11.5px; color:#e2e8f0;"></div>
        </div>

        <div id="channel2_box" class="link-card hide">
          <div class="link-row">
            <button type="button" class="link-num" onclick="selectStudioSlot(2)" title="Select Link 2 in Studio">#2</button>
            <div class="link-url-box">
              <span style="color:var(--muted); font-size:15px;">🔗</span>
              <input id="url2" placeholder="https://www.youtube.com/watch?v=... or Twitch" autocomplete="off">
            </div>
            <label id="top_wrap_2" class="link-mini-field vod-only-slot hide" title="Clips to generate from Link 2 (set >= 1 to start)">
              <span>Clips</span>
              <input id="top2" value="0" inputmode="numeric" placeholder="0" style="width:36px; text-align:center;" oninput="onInlineSlotChange(2,'top',this.value)">
            </label>
            <label class="link-mini-field vod-only-slot hide" title="Optional timestamp span inside Link 2 (e.g. 1:00-5:00)">
              <span>Range</span>
              <input id="range2" placeholder="optional" style="width:72px;" oninput="onInlineSlotChange(2,'range',this.value)">
            </label>
            <button type="button" class="seg-pill" id="slot_mode_btn_2" style="padding:6px 10px; font-size:11px; white-space:nowrap;" onclick="toggleSlotAuto(2)">🤖 AI</button>
            <button type="button" class="btn icon-btn" id="btn_inspect_2" style="border-color:rgba(34,211,238,0.4); color:var(--cyan);" onclick="runAutoInspect(2)" title="AI Inspect Link 2">✨</button>
            <button type="button" class="btn icon-btn" onclick="removeChannel(2)" title="Remove Link 2">✕</button>
          </div>
          <div class="link-chips">
            <div class="chip-list" id="slot_status_2"></div>
            <button type="button" class="btn icon-btn" id="btn_studio_2" style="padding:3px 10px !important; height:26px; font-size:11px !important;" onclick="selectStudioSlot(2, true)">🎛 Customize</button>
          </div>
          <div id="inspect_card_2" class="hide" style="margin-top:8px; padding:8px 10px; border-radius:9px; background:rgba(5,8,17,0.72); border-left:3px solid #818cf8; font-size:11.5px; color:#e2e8f0;"></div>
        </div>

        <div id="channel3_box" class="link-card hide">
          <div class="link-row">
            <button type="button" class="link-num" onclick="selectStudioSlot(3)" title="Select Link 3 in Studio">#3</button>
            <div class="link-url-box">
              <span style="color:var(--muted); font-size:15px;">🔗</span>
              <input id="url3" placeholder="https://www.youtube.com/watch?v=... or Twitch" autocomplete="off">
            </div>
            <label id="top_wrap_3" class="link-mini-field vod-only-slot hide" title="Clips to generate from Link 3 (set >= 1 to start)">
              <span>Clips</span>
              <input id="top3" value="0" inputmode="numeric" placeholder="0" style="width:36px; text-align:center;" oninput="onInlineSlotChange(3,'top',this.value)">
            </label>
            <label class="link-mini-field vod-only-slot hide" title="Optional timestamp span inside Link 3 (e.g. 1:00-5:00)">
              <span>Range</span>
              <input id="range3" placeholder="optional" style="width:72px;" oninput="onInlineSlotChange(3,'range',this.value)">
            </label>
            <button type="button" class="seg-pill" id="slot_mode_btn_3" style="padding:6px 10px; font-size:11px; white-space:nowrap;" onclick="toggleSlotAuto(3)">🤖 AI</button>
            <button type="button" class="btn icon-btn" id="btn_inspect_3" style="border-color:rgba(34,211,238,0.4); color:var(--cyan);" onclick="runAutoInspect(3)" title="AI Inspect Link 3">✨</button>
            <button type="button" class="btn icon-btn" onclick="removeChannel(3)" title="Remove Link 3">✕</button>
          </div>
          <div class="link-chips">
            <div class="chip-list" id="slot_status_3"></div>
            <button type="button" class="btn icon-btn" id="btn_studio_3" style="padding:3px 10px !important; height:26px; font-size:11px !important;" onclick="selectStudioSlot(3, true)">🎛 Customize</button>
          </div>
          <div id="inspect_card_3" class="hide" style="margin-top:8px; padding:8px 10px; border-radius:9px; background:rgba(5,8,17,0.72); border-left:3px solid #818cf8; font-size:11.5px; color:#e2e8f0;"></div>
        </div>

        <div id="channel4_box" class="link-card hide">
          <div class="link-row">
            <button type="button" class="link-num" onclick="selectStudioSlot(4)" title="Select Link 4 in Studio">#4</button>
            <div class="link-url-box">
              <span style="color:var(--muted); font-size:15px;">🔗</span>
              <input id="url4" placeholder="https://www.youtube.com/watch?v=... or Twitch" autocomplete="off">
            </div>
            <label id="top_wrap_4" class="link-mini-field vod-only-slot hide" title="Clips to generate from Link 4 (set >= 1 to start)">
              <span>Clips</span>
              <input id="top4" value="0" inputmode="numeric" placeholder="0" style="width:36px; text-align:center;" oninput="onInlineSlotChange(4,'top',this.value)">
            </label>
            <label class="link-mini-field vod-only-slot hide" title="Optional timestamp span inside Link 4 (e.g. 1:00-5:00)">
              <span>Range</span>
              <input id="range4" placeholder="optional" style="width:72px;" oninput="onInlineSlotChange(4,'range',this.value)">
            </label>
            <button type="button" class="seg-pill" id="slot_mode_btn_4" style="padding:6px 10px; font-size:11px; white-space:nowrap;" onclick="toggleSlotAuto(4)">🤖 AI</button>
            <button type="button" class="btn icon-btn" id="btn_inspect_4" style="border-color:rgba(34,211,238,0.4); color:var(--cyan);" onclick="runAutoInspect(4)" title="AI Inspect Link 4">✨</button>
            <button type="button" class="btn icon-btn" onclick="removeChannel(4)" title="Remove Link 4">✕</button>
          </div>
          <div class="link-chips">
            <div class="chip-list" id="slot_status_4"></div>
            <button type="button" class="btn icon-btn" id="btn_studio_4" style="padding:3px 10px !important; height:26px; font-size:11px !important;" onclick="selectStudioSlot(4, true)">🎛 Customize</button>
          </div>
          <div id="inspect_card_4" class="hide" style="margin-top:8px; padding:8px 10px; border-radius:9px; background:rgba(5,8,17,0.72); border-left:3px solid #818cf8; font-size:11.5px; color:#e2e8f0;"></div>
        </div>
      </div>

      <div style="display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap;">
        <button type="button" class="btn" id="add_channel_btn" onclick="addNextChannel()" style="font-size:12px; padding:7px 14px; border-color:rgba(99,102,241,0.38); color:#a5b4fc;">＋ Add Video / Stream (Up to 4)</button>
        <span id="urllabel" style="font-size:11.5px; color:var(--text-dim);">Each link has its own Clips, Range, AI &amp; Studio settings</span>
      </div>

    <div id="manual_dock_wrap" class="inspector-shell">
    <div id="studio_target_bar" style="display:flex; align-items:center; justify-content:space-between; gap:8px; flex-wrap:wrap; margin-bottom:10px; padding:8px 11px; border-radius:12px; background:rgba(15,23,42,0.75); border:1px solid var(--border);"></div>
    <!-- One-Tap Recipes -->
    <div class="presets-bar">
      <div class="preset-chip" onclick="applyPreset('gaming_split', this)">🎮 Gaming Split</div>
      <div class="preset-chip" onclick="applyPreset('duo_gaming', this)">👥 Duo Co-Op</div>
      <div class="preset-chip" onclick="applyPreset('circle_cam', this)">⭕ Circle Bubble</div>
      <div class="preset-chip" onclick="applyPreset('podcast', this)">🎙️ Podcast Stack</div>
      <div class="preset-chip" onclick="applyPreset('podcast_cut', this)">🎬 Speaker Shift</div>
      <div class="preset-chip" onclick="applyPreset('cricket', this)">🏏 Cricket</div>
      <div class="preset-chip" onclick="applyPreset('drama', this)">⚡ Drama / Trending</div>
      <div class="preset-chip" onclick="applyPreset('viral_strict', this)">🔥 Strict Viral</div>
    </div>

    <!-- Clean Tabbed Studio Dock (Equal for Link 1..4) -->
    <div class="dock-tabs">
      <button type="button" class="dock-tab on" onclick="dockTab('frame', this)">📐 Framing &amp; Clips</button>
      <button type="button" class="dock-tab" onclick="dockTab('ai', this)">✨ AI &amp; Captions</button>
      <button type="button" class="dock-tab" onclick="dockTab('export', this)">🚀 Export &amp; Drive</button>
    </div>

    <!-- DOCK 1: Visual 10-Layout Wireframes + Webcam Map + Per-Link Clips/Range -->
    <div id="dock-frame">
      <div class="layout-tiles" id="lay_tiles">
        <div class="lay-tile" data-lay="crop"><div class="lay-wire"><div class="wf-game" style="background:rgba(34,211,238,0.28);"></div></div><span class="lay-name">Full 9:16</span></div>
        <div class="lay-tile" data-lay="split"><div class="lay-wire"><div class="wf-cam" style="height:36%;"></div><div class="wf-game"></div></div><span class="lay-name">Split</span></div>
        <div class="lay-tile" data-lay="basecam"><div class="lay-wire"><div class="wf-game"></div><div class="wf-cam" style="position:absolute;bottom:4px;left:3px;width:14px;height:11px;border-radius:2px;border:1px solid #fff;"></div></div><span class="lay-name">BaseCam</span></div>
        <div class="lay-tile" data-lay="half"><div class="lay-wire"><div class="wf-cam" style="height:50%;"></div><div class="wf-game"></div></div><span class="lay-name">Half 50/50</span></div>
        <div class="lay-tile" data-lay="duo_split"><div class="lay-wire"><div style="display:flex;height:36%;gap:1px;"><div class="wf-cam" style="flex:1;"></div><div class="wf-cam" style="flex:1;"></div></div><div class="wf-game"></div></div><span class="lay-name">Duo Split</span></div>
        <div class="lay-tile" data-lay="circle_cam"><div class="lay-wire"><div class="wf-game"></div><div class="wf-cam" style="position:absolute;top:4px;left:4px;width:13px;height:13px;border-radius:50%;border:1px solid #fff;"></div></div><span class="lay-name">Circle</span></div>
        <div class="lay-tile" data-lay="podcast"><div class="lay-wire"><div class="wf-cam" style="height:49%;margin-bottom:1px;"></div><div class="wf-cam" style="height:50%;background:rgba(168,85,247,0.45);"></div></div><span class="lay-name">Podcast</span></div>
        <div class="lay-tile" data-lay="podcast_cut"><div class="lay-wire"><div class="wf-cam" style="flex:1;background:rgba(168,85,247,0.38);"></div></div><span class="lay-name">Spk Shift</span></div>
        <div class="lay-tile" data-lay="blur"><div class="lay-wire" style="justify-content:center;background:#0f172a;"><div class="wf-cam" style="height:22px;"></div></div><span class="lay-name">Blur</span></div>
        <div class="lay-tile" data-lay="fit"><div class="lay-wire" style="justify-content:center;background:#020617;"><div class="wf-game" style="flex:none;height:20px;"></div></div><span class="lay-name">Fit Matte</span></div>
      </div>

      <div class="corner-pad">
        <div>
          <div style="font-size:11px; color:var(--muted); font-weight:700; margin-bottom:6px;">WEBCAM ANCHOR</div>
          <div class="screen-map" id="cam_map">
            <div class="cam-dot" data-cam="top-left" style="top:6px;left:6px;" title="Top Left"></div>
            <div class="cam-dot" data-cam="top-right" style="top:6px;right:6px;" title="Top Right"></div>
            <div class="cam-dot" data-cam="mid-left" style="top:36px;left:6px;" title="Mid Left"></div>
            <div class="cam-dot" data-cam="mid-right" style="top:36px;right:6px;" title="Mid Right"></div>
            <div class="cam-dot" data-cam="bottom-left" style="bottom:6px;left:6px;" title="Bottom Left"></div>
            <div class="cam-dot" data-cam="bottom-left-wide" style="bottom:24px;left:6px;width:40px;" title="Bottom Left Wide (2 Streamers)"></div>
            <div class="cam-dot" data-cam="bottom-right" style="bottom:6px;right:6px;" title="Bottom Right"></div>
            <div class="cam-dot" data-cam="bottom-right-wide" style="bottom:24px;right:6px;width:40px;" title="Bottom Right Wide"></div>
            <button type="button" class="seg-pill" id="cam_auto_btn" onclick="setCtrl('cam','auto')" style="position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);padding:4px 8px;font-size:10px;">Auto AI</button>
          </div>
        </div>
        <div style="flex:1; min-width:190px;">
          <div style="font-size:11px; color:var(--muted); font-weight:700; margin-bottom:7px;">STREAM PROFILE</div>
          <div class="seg-pills" id="prof_pills">
            <button type="button" class="seg-pill" data-prof="highlights">Highlights</button>
            <button type="button" class="seg-pill" data-prof="gaming">Gaming</button>
            <button type="button" class="seg-pill" data-prof="podcast">Podcast</button>
            <button type="button" class="seg-pill" data-prof="cricket">Cricket</button>
            <button type="button" class="seg-pill" data-prof="movies">Movies</button>
            <button type="button" class="seg-pill" data-prof="sports">Sports</button>
            <button type="button" class="seg-pill" data-prof="just-chatting">Chatting</button>
            <button type="button" class="seg-pill" data-prof="irl">IRL</button>
          </div>
        </div>
      </div>

      <div id="dock_vod_row" class="hide" style="display:grid; grid-template-columns:1fr 1.4fr; gap:10px; margin-top:12px;">
        <div><label id="dock_top_lbl">Max Clips (Link 1)</label><input id="dock_top" inputmode="numeric" placeholder="0 (set >= 1)" oninput="onDockSlotInput('top', this.value)"></div>
        <div><label id="dock_range_lbl">Time Range (Link 1)</label><input id="dock_range" placeholder="optional (e.g. 1:00-5:00)" oninput="onDockSlotInput('range', this.value)"></div>
      </div>
    </div>

    <!-- DOCK 2: AI & CAPTIONS -->
    <div id="dock-ai" class="hide">
      <div style="font-size:11px; color:var(--muted); font-weight:700; margin-bottom:7px;">CAPTION LOOK</div>
      <div class="seg-pills" id="style_pills" style="margin-bottom:13px;">
        <button type="button" class="seg-pill" data-style="bold" style="color:#facc15;font-weight:800;">BOLD GLOW</button>
        <button type="button" class="seg-pill" data-style="classic">Classic</button>
        <button type="button" class="seg-pill" data-style="neon" style="color:#f472b6;">NEON</button>
        <button type="button" class="seg-pill" data-style="boxed" style="background:#000;">Boxed</button>
        <button type="button" class="seg-pill" data-style="minimal">Minimal</button>
      </div>
      <div style="display:grid; grid-template-columns:1fr 1fr; gap:10px; margin-bottom:12px;">
        <div>
          <div style="font-size:11px; color:var(--muted); font-weight:700; margin-bottom:6px;">ANIMATION (ALL LINKS)</div>
          <div class="seg-pills" id="capstyle_pills">
            <button type="button" class="seg-pill" data-cap="words">✨ Karaoke Pop</button>
            <button type="button" class="seg-pill" data-cap="lines">Lines</button>
          </div>
        </div>
        <div>
          <div style="font-size:11px; color:var(--muted); font-weight:700; margin-bottom:6px;">AI VIRAL FOCUS</div>
          <div class="seg-pills" id="focus_pills">
            <button type="button" class="seg-pill" data-foc="viral">🔥 Viral</button>
            <button type="button" class="seg-pill" data-foc="trending">⚡ Drama</button>
            <button type="button" class="seg-pill" data-foc="comedy">😂 Comedy</button>
            <button type="button" class="seg-pill" data-foc="gaming">🎮 Clutch</button>
          </div>
        </div>
      </div>
      <div style="display:grid; grid-template-columns:1fr 1fr 1fr; gap:10px;">
        <div><label id="dock_streamer_lbl">Streamer Name (Link 1)</label><input id="dock_streamer" placeholder="Auto-detect from video" oninput="onDockStreamerInput(this.value)"></div>
        <div><label>Watermark Tag (All Links)</label><input id="watermark" placeholder="@mychannel" oninput="renderPhone3D()"></div>
        <div><label>Min AI Rating (All Links): <span id="rating_lbl" style="color:var(--cyan);">5/10</span></label><input id="rating_slider" type="range" min="0" max="10" value="5" style="padding:8px 0; accent-color:var(--cyan);" oninput="$('#min_rating').value=this.value;$('#rating_lbl').textContent=this.value+'/10';api('/api/settings',form())"></div>
      </div>
      <div style="display:flex; gap:8px; align-items:center; margin-top:10px; flex-wrap:wrap;">
        <span style="font-size:11.5px; color:var(--muted); font-weight:700;">Sensitivity (All Links):</span>
        <div class="seg-pills" id="conf_pills">
          <button type="button" class="seg-pill" data-conf="">Default</button>
          <button type="button" class="seg-pill" data-conf="low">Low</button>
          <button type="button" class="seg-pill" data-conf="med">Med</button>
          <button type="button" class="seg-pill" data-conf="high">Strict</button>
        </div>
      </div>
    </div>

    <!-- DOCK 3: SAFE ZONES, SWITCHES & DRIVE -->
    <div id="dock-export" class="hide">
      <div style="display:grid; grid-template-columns:1fr 1fr; gap:10px; margin-bottom:12px;">
        <div>
          <div style="font-size:11px; color:var(--muted); font-weight:700; margin-bottom:6px;">OUTPUT CLARITY (ALL LINKS)</div>
          <div class="seg-pills" id="qual_pills">
            <button type="button" class="seg-pill" data-q="1080p">⚡ 1080p</button>
            <button type="button" class="seg-pill" data-q="2k">💎 2K QHD</button>
            <button type="button" class="seg-pill" data-q="4k">🔥 4K UHD</button>
          </div>
        </div>
        <div>
          <div style="font-size:11px; color:var(--muted); font-weight:700; margin-bottom:6px;">PLATFORM SAFE ZONE (ALL LINKS)</div>
          <div class="seg-pills" id="safe_pills">
            <button type="button" class="seg-pill" data-sz="none">Full</button>
            <button type="button" class="seg-pill" data-sz="tiktok">TikTok</button>
            <button type="button" class="seg-pill" data-sz="reels">Reels</button>
            <button type="button" class="seg-pill" data-sz="shorts">Shorts</button>
          </div>
        </div>
      </div>
      <div style="margin-bottom:12px;">
        <div style="font-size:11px; color:var(--muted); font-weight:700; margin-bottom:6px;">DETAIL &amp; SUPER-RESOLUTION ENGINE (ALL LINKS)</div>
        <div class="seg-pills" id="enh_pills">
          <button type="button" class="seg-pill" data-enh="off">Standard</button>
          <button type="button" class="seg-pill" data-enh="shader">⚡ FSRCNNX Neural 4K</button>
          <button type="button" class="seg-pill" data-enh="ai">🧬 Real-ESRGAN AI Video</button>
          <button type="button" class="seg-pill" data-enh="ai_max">👑 Max Detail (x4plus)</button>
        </div>
      </div>
      <div style="display:grid; gap:8px; margin-bottom:12px;">
        <div class="switch-row"><div><div style="font-size:13px; font-weight:700;">🎯 12% Reaction Punch-In Zoom</div><div style="font-size:11px; color:var(--muted);">Smooth peak moment zoom</div></div><div class="toggle-sw" id="sw_zoom" onclick="toggleSw('reaction_zoom','sw_zoom')"></div></div>
        <div class="switch-row"><div><div style="font-size:13px; font-weight:700;">✂️ Auto-Tighten Dead Air</div><div style="font-size:11px; color:var(--muted);">Cuts pauses &gt;0.55s &amp; shifts subs</div></div><div class="toggle-sw" id="sw_tighten" onclick="toggleSw('tighten','sw_tighten')"></div></div>
        <div class="switch-row"><div><div style="font-size:13px; font-weight:700;">🎞️ Export 16:9 Highlight Reel (All Links)</div><div style="font-size:11px; color:var(--muted);">Longform compilation + chapters</div></div><div class="toggle-sw" id="sw_longform" onclick="toggleSw('longform','sw_longform')"></div></div>
      </div>
      <div style="display:grid; grid-template-columns:1fr 1fr; gap:10px;">
        <div>
          <div style="font-size:11px; color:var(--muted); font-weight:700; margin-bottom:5px;" id="dock_cat_lbl">Drive Category (Link 1)</div>
          <div class="seg-pills" id="cat_pills">
            <button type="button" class="seg-pill" data-cat="auto">⚡ Auto</button>
            <button type="button" class="seg-pill" data-cat="cricket">🏏 Cricket</button>
            <button type="button" class="seg-pill" data-cat="gaming">🎮 Gaming</button>
            <button type="button" class="seg-pill" data-cat="movies">🎬 Movies</button>
            <button type="button" class="seg-pill" data-cat="podcast">🎙️ Podcast</button>
            <button type="button" class="seg-pill" data-cat="highlights">✨ Highlights</button>
          </div>
        </div>
        <div><label>Advanced CLI Flags (All Links)</label><input id="extra" placeholder="e.g. --av-offset -200"></div>
      </div>
    </div>

    <!-- Hidden native state keeping 100% API compatibility & per-link parity -->
    <div class="hide">
      <input id="streamer">
      <select id="profile"><option value="highlights">highlights</option><option value="gaming">gaming</option><option value="podcast">podcast</option><option value="cricket">cricket</option><option value="movies">movies</option><option value="sports">sports</option><option value="just-chatting">just-chatting</option><option value="irl">irl</option><option value="auto">auto</option><option value="">none</option></select>
      <select id="category"><option value="auto">auto</option><option value="cricket">cricket</option><option value="gaming">gaming</option><option value="movies">movies</option><option value="highlights">highlights</option><option value="podcast">podcast</option><option value="sports">sports</option></select>
      <select id="layout"><option value="crop">crop</option><option value="split">split</option><option value="basecam">basecam</option><option value="half">half</option><option value="duo_split">duo_split</option><option value="circle_cam">circle_cam</option><option value="podcast">podcast</option><option value="podcast_cut">podcast_cut</option><option value="blur">blur</option><option value="fit">fit</option><option value="auto">auto</option></select>
      <input id="cam" value="mid-left">
      <select id="quality"><option value="4k">4k</option><option value="2k">2k</option><option value="1080p">1080p</option><option value="">std</option></select>
      <select id="enhance"><option value="shader">shader</option><option value="ai">ai</option><option value="ai_max">ai_max</option><option value="off">off</option></select>
      <select id="style"><option value="bold">bold</option><option value="classic">classic</option><option value="neon">neon</option><option value="boxed">boxed</option><option value="minimal">minimal</option></select>
      <select id="caption_style"><option value="words">words</option><option value="lines">lines</option></select>
      <select id="min_conf"><option value="">def</option><option value="low">low</option><option value="med">med</option><option value="high">high</option></select>
      <input id="min_rating">
      <select id="safe_zone"><option value="none">none</option><option value="tiktok">tiktok</option><option value="reels">reels</option><option value="shorts">shorts</option></select>
      <select id="focus"><option value="viral">viral</option><option value="trending">trending</option><option value="comedy">comedy</option><option value="gaming">gaming</option></select>
      <select id="reaction_zoom"><option value="on">on</option><option value="off">off</option></select>
      <select id="tighten"><option value="off">off</option><option value="on">on</option></select>
      <select id="longform"><option value="off">off</option><option value="on">on</option></select>
      <select id="auto_pilot"><option value="on">on</option><option value="off">off</option></select>
      <input id="auto_pilot1" value="inherit">
      <input id="auto_pilot2" value="inherit"><input id="profile2"><input id="layout2"><select id="category2"><option value="">auto</option><option value="Cricket">Cricket</option><option value="Gaming">Gaming</option><option value="Movies">Movies</option><option value="Highlights">Highlights</option><option value="Podcast">Podcast</option><option value="Sports">Sports</option><option value="inherit">inherit</option></select><input id="streamer2"><input id="cam2"><input id="focus2"><input id="style2"><input id="reaction_zoom2"><input id="tighten2">
      <input id="auto_pilot3" value="inherit"><input id="profile3"><input id="layout3"><select id="category3"><option value="">auto</option><option value="Cricket">Cricket</option><option value="Gaming">Gaming</option><option value="Movies">Movies</option><option value="Highlights">Highlights</option><option value="Podcast">Podcast</option><option value="Sports">Sports</option><option value="inherit">inherit</option></select><input id="streamer3"><input id="cam3"><input id="focus3"><input id="style3"><input id="reaction_zoom3"><input id="tighten3">
      <input id="auto_pilot4" value="inherit"><input id="profile4"><input id="layout4"><select id="category4"><option value="">auto</option><option value="Cricket">Cricket</option><option value="Gaming">Gaming</option><option value="Movies">Movies</option><option value="Highlights">Highlights</option><option value="Podcast">Podcast</option><option value="Sports">Sports</option><option value="inherit">inherit</option></select><input id="streamer4"><input id="cam4"><input id="focus4"><input id="style4"><input id="reaction_zoom4"><input id="tighten4">
    </div>
    </div>
    </div>

    <!-- RIGHT PANE: STICKY INTERACTIVE 3D PHONE DIRECTOR STAGE -->
    <div class="stage-card" id="stage3d">
      <div style="width:100%; display:flex; justify-content:space-between; align-items:center; gap:6px; flex-wrap:wrap; font-size:11.5px;">
        <span style="font-weight:800; letter-spacing:0.5px; color:var(--cyan);">3D LIVE MONITOR</span>
        <div id="stage_slot_pills" style="display:flex; gap:4px;"></div>
        <span id="stage_badge" style="color:var(--muted); font-weight:700;">CROP · 9:16</span>
      </div>

      <div class="phone-3d" id="phone3d">
        <div class="phone-screen">
          <div class="phone-notch"></div>
          <div class="prev-wm" id="p3d_wm"></div>
          <div class="prev-hook" id="p3d_hook">WAIT FOR THE FINAL CLUTCH</div>
          <div class="prev-layer" id="p3d_canvas"></div>
          <div class="prev-subs" id="p3d_subs">NO WAY <span>HE JUST</span> DID THAT</div>
          <div class="prev-safe" id="p3d_safe"></div>
        </div>
      </div>

      <div style="width:100%; display:flex; gap:10px;">
        <button class="btn primary" id="start" style="flex:1;">⚡ Start Clip Engine</button>
        <button class="btn danger" id="stop" disabled>⏹ Stop</button>
      </div>

      <div id="live_controls" class="hide" style="width:100%; display:flex; gap:6px; flex-wrap:wrap;">
        <button type="button" class="btn" style="flex:1; padding:7px 9px; font-size:12px; color:var(--cyan); border-color:rgba(34,211,238,0.4);" onclick="sendClipNow(45)">⚡ Clip Now</button>
        <button type="button" class="btn" style="padding:7px 9px; font-size:11.5px;" onclick="sendClipNow(30)">30s</button>
        <button type="button" class="btn" style="padding:7px 9px; font-size:11.5px;" onclick="sendClipNow(60)">60s</button>
        <button type="button" class="btn" style="padding:7px 9px; font-size:11.5px;" onclick="sendClipNow(120)">2m</button>
        <button type="button" id="btn_mark_cut" class="btn" style="padding:7px 9px; font-size:11.5px; color:#fbbf24;" onclick="toggleMarkCut()">📍 Mark</button>
      </div>
      <span id="msg" style="font-size:12.5px; font-weight:700; color:#fb7185; text-align:center;"></span>
    </div>
  </div>

  <!-- Structured Per-Clip Progress Strip -->
  <div id="prog_cards" class="hide" style="display:grid; grid-template-columns:repeat(auto-fit, minmax(220px, 1fr)); gap:10px; margin-top:16px;"></div>

  <!-- Terminal Card -->
  <div class="terminal-card">
    <div class="terminal-header">
      <div class="mac-dots"><span class="mac-dot red"></span><span class="mac-dot yellow"></span><span class="mac-dot green"></span></div>
      <div class="terminal-title">DIRECTOR STUDIO CONSOLE</div>
      <div id="stream_filter_bar" style="display:flex; gap:6px; margin-left:auto; margin-right:10px;"></div>
      <button class="btn" style="padding:4px 10px; font-size:11px;" onclick="$('#log').textContent=''">Clear</button>
    </div>
    <div id="log" aria-live="polite"></div>
  </div>
</section>

<!-- TAB 2: CLIPS GALLERY -->
<section id="t-clips" class="hide">
  <div class="gallery-bar">
    <div id="bar" style="display:flex; align-items:center; gap:12px; flex-wrap:wrap;"></div>
  </div>
  <div id="tips"></div>
  <div id="grid"></div>
</section>

<!-- TAB 3: SYSTEM SETUP & AI -->
<section id="t-setup" class="hide">
  <div class="card">
    <div class="card-title" style="margin-bottom:12px;"><span>🤖</span> AI Hooks & Title Keys</div>
    <p style="font-size:13.5px; color:var(--text-muted); margin-bottom:18px;">
      Free Google Gemini API keys enable automated hook titles, virality rating, and smart segment pruning. 
      Keys are saved locally in your <code>.env</code> file only.
    </p>

    <div class="grid">
      <div>
        <label for="k_gemini">
          Google Gemini API Key 
          <span id="s_gemini" style="color:var(--success); font-weight:700;"></span>
          <a href="https://aistudio.google.com/apikey" target="_blank" style="color:var(--accent-cyan); float:right; text-decoration:none;">Get Free Key ↗</a>
        </label>
        <input id="k_gemini" type="password" autocomplete="off" placeholder="AIzaSy...">
      </div>

      <div>
        <label for="k_anthropic">
          Anthropic Claude Key (Optional) 
          <span id="s_anthropic" style="color:var(--success); font-weight:700;"></span>
        </label>
        <input id="k_anthropic" type="password" autocomplete="off" placeholder="sk-ant-...">
      </div>
    </div>

    <div style="display:flex; gap:10px; margin-top:16px;">
      <button class="btn primary" id="savekeys">Save API Keys</button>
      <button class="btn" id="clearkeys">Remove Keys</button>
      <span id="kmsg" style="font-size:13px; color:var(--accent-cyan); align-self:center;"></span>
    </div>
  </div>

  <div class="card">
    <div class="card-title" style="margin-bottom:12px;"><span>☁️</span> Google Drive & Cloud Auto-Sync</div>
    <p style="font-size:13.5px; color:var(--text-muted); margin-bottom:14px;">
      Automatically mirrors your highest-resolution vertical clips, thumbnails, subtitles, and viral social post texts directly to your shared Google Drive or OneDrive subfolders (<code>/cricket</code>, <code>/gaming</code>, <code>/movies</code>).
    </p>
    <div style="background:rgba(59,130,246,0.08); border:1px solid rgba(59,130,246,0.25); border-radius:8px; padding:12px 14px; margin-bottom:14px; font-size:13px; color:#cbd5e1; line-height:1.5;">
      💡 <b>Important:</b> Windows saves files to a <b>local folder path</b> (e.g. <code>G:\My Drive\clip</code> or <code>C:\Users\vinay\OneDrive\clip</code>), which cloud software automatically uploads to Google Drive. Do not paste <code>https://drive.google.com/...</code> browser URLs.
      <br><span style="margin-top:4px; display:inline-block;">• <b>Google Drive:</b> Install <a href="https://www.google.com/drive/download/" target="_blank" style="color:var(--accent-cyan); font-weight:600;">Google Drive for Desktop (Free) ↗</a> so it appears as <b>G:\My Drive</b> on your PC.</span>
      <br>• <b>OneDrive:</b> Already active on your PC at <code>C:\Users\vinay\OneDrive</code>.
    </div>
    <div>
      <label for="sync_dir">
        Videos Folder Path (MP4 Only — Drive 1):
        <span style="font-size:12px; color:var(--text-muted); font-weight:normal; margin-left:8px;">
          (e.g. <code>G:\My Drive\Clips</code> — receives playable <code>.mp4</code> videos only)
        </span>
      </label>
      <div style="display:flex; gap:10px; align-items:center;">
        <input id="sync_dir" type="text" placeholder="G:\My Drive\Clips" style="flex:1;">
        <button class="btn" style="white-space:nowrap;" onclick="testDriveSync()">Test &amp; Sync Now</button>
      </div>
    </div>
    <div style="margin-top:12px;">
      <label for="info_sync_dir">
        Info / Thumbnails / Subtitles Folder (JPG, SRT, Post Text — Drive 2):
        <span style="font-size:12px; color:var(--text-muted); font-weight:normal; margin-left:8px;">
          (Optional separate Drive/folder e.g. <code>G:\My Drive\Clip_Info</code>; leave blank for <code>&lt;Videos&gt;\info\</code>)
        </span>
      </label>
      <div style="display:flex; gap:10px; align-items:center;">
        <input id="info_sync_dir" type="text" placeholder="G:\My Drive\Clip_Info (separate from MP4 videos)" style="flex:1;">
        <button class="btn" style="white-space:nowrap;" onclick="renameExistingClips('setup')">🏷️ Clean Rename Clips</button>
      </div>
    </div>
    <div style="display:flex; gap:8px; margin-top:10px; flex-wrap:wrap;">
      <button class="btn" style="padding:4px 10px; font-size:12px;" onclick="setSyncPreset('gdrive')">Use Google Drive (Clips + Clip_Info)</button>
      <button class="btn" style="padding:4px 10px; font-size:12px;" onclick="setSyncPreset('onedrive')">Use OneDrive (Active on PC)</button>
      <button class="btn" style="padding:4px 10px; font-size:12px;" onclick="setSyncPreset('desktop')">Use Desktop Folder</button>
    </div>
    <span id="sync_status_msg" style="display:block; margin-top:10px; font-size:13px; font-weight:600;"></span>
  </div>

  <div class="card">
    <div class="card-header" style="margin-bottom:12px;">
      <div class="card-title"><span>🩺</span> System Engine Diagnostic</div>
      <button class="btn" id="doctor">Run Health Check</button>
    </div>
    <p style="font-size:13px; color:var(--text-muted); margin-bottom:12px;">
      Verifies FFmpeg, Intel QuickSync/NVIDIA GPU acceleration, yt-dlp, Streamlink, and Whisper speech models.
    </p>
    <pre class="doc" id="doc">Press "Run Health Check" to inspect installed tools and hardware encoders.</pre>
  </div>

  <div class="card">
    <div class="card-header" style="margin-bottom:12px;">
      <div class="card-title"><span>🧬</span> Creator DNA Profiler (Acting, Speaking &amp; Viral Outliers)</div>
      <button type="button" class="btn" id="btn_refresh_dna" onclick="loadCreatorDnas()">↻ Refresh</button>
    </div>
    <p style="font-size:13px; color:var(--text-muted); margin-bottom:12px;">
      Studies a YouTuber's top-viewed uploads &amp; spoken transcripts to learn how they act, how they speak, exact trigger catchphrases, and what clip format gets the most views.
    </p>
    <div style="display:flex; gap:10px; margin-bottom:10px;">
      <input id="dna_input" placeholder="https://www.youtube.com/@MrBeastGaming or @handle or video URL" style="flex:1;">
      <button type="button" class="btn primary" id="btn_study_dna" style="padding:8px 14px; white-space:nowrap;" onclick="studyCreatorDna(false)">🧬 Study Channel</button>
    </div>
    <div id="dna_status" style="font-size:12px; color:var(--accent-cyan); margin-bottom:10px;"></div>
    <div id="dna_list" style="display:grid; gap:10px;"></div>
  </div>

  <div class="card">
    <div class="card-header" style="margin-bottom:12px;">
      <div class="card-title"><span>📡</span> Channel Watchlist & Live Scout</div>
      <button type="button" class="btn" onclick="scoutWatchlist()">🔎 Scan Channels</button>
    </div>
    <p style="font-size:13px; color:var(--text-muted); margin-bottom:12px;">
      Save favorite YouTube channels or Twitch streamers to pull their newest streams into Create & Clip with one click.
    </p>
    <div style="display:flex; gap:10px; margin-bottom:12px;">
      <input id="wl_input" placeholder="https://www.youtube.com/@MrBeastGaming or Twitch channel" style="flex:1;">
      <button type="button" class="btn primary" style="padding:8px 14px;" onclick="addWatchlist()">+ Add</button>
    </div>
    <div id="wl_list" style="display:flex; gap:8px; flex-wrap:wrap; margin-bottom:12px;"></div>
    <div id="wl_scout" style="display:grid; gap:8px;"></div>
  </div>
</section>

</div>

<!-- In-Gallery Edit & Re-Render Studio Modal -->
<div id="edit_modal" class="hide" style="position:fixed; inset:0; background:rgba(3,7,18,0.82); backdrop-filter:blur(8px); z-index:999; display:flex; align-items:center; justify-content:center; padding:18px;">
  <div style="background:var(--card-bg); border:1px solid var(--border); border-radius:14px; width:100%; max-width:860px; max-height:92vh; overflow-y:auto; padding:22px; box-shadow:0 24px 60px rgba(0,0,0,0.6);">
    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:14px;">
      <div style="font-size:17px; font-weight:800; color:#f8fafc;">🎛 Studio Edit & Re-Render: <span id="ed_name" style="color:var(--accent-cyan);"></span></div>
      <button type="button" class="btn" style="padding:4px 10px;" onclick="closeEditor()">✕</button>
    </div>
    <div style="display:grid; grid-template-columns:280px 1fr; gap:18px;">
      <div>
        <img id="ed_preview_img" alt="Frame Preview" style="width:100%; aspect-ratio:16/9; object-fit:cover; border-radius:10px; background:#090d16; border:1px solid var(--border);">
        <div style="margin-top:10px; display:grid; grid-template-columns:1fr 1fr; gap:8px;">
          <div>
            <label for="ed_start" style="font-size:11px;">Start (sec)</label>
            <input id="ed_start" type="number" step="0.2" onchange="scrubPreviewFrame()">
          </div>
          <div>
            <label for="ed_end" style="font-size:11px;">End (sec)</label>
            <input id="ed_end" type="number" step="0.2">
          </div>
        </div>
        <button type="button" class="btn" style="width:100%; margin-top:8px; font-size:12px;" onclick="previewTighten()">✂️ Check Silence Tighten Savings</button>
        <div id="ed_tight_msg" style="font-size:11.5px; color:var(--accent-cyan); margin-top:6px;"></div>
      </div>
      <div style="display:grid; gap:10px;">
        <div>
          <label for="ed_title">On-Screen Hook Title</label>
          <input id="ed_title" placeholder="HOOK TITLE IN ALL CAPS">
        </div>
        <div style="display:grid; grid-template-columns:1fr 1fr; gap:10px;">
          <div>
            <label for="ed_layout">Layout (10 Modes)</label>
            <select id="ed_layout">
              <option value="crop">Full Vertical 9:16 (HoldMove)</option>
              <option value="split">Split: Facecam Top + Action</option>
              <option value="basecam">BaseCam PIP Card</option>
              <option value="half">Half 50/50 Stack</option>
              <option value="duo_split">Duo Split (2 Co-Streamers)</option>
              <option value="circle_cam">Circle Cam Bubble</option>
              <option value="podcast">Dual-Box Podcast Stack</option>
              <option value="podcast_cut">Speaker Shift (Active Speaker / Opposite Interview)</option>
              <option value="blur">Blurred 16:9</option>
              <option value="fit">Fit 16:9 Matte</option>
            </select>
          </div>
          <div>
            <label for="ed_cam">Camera Box / Corner</label>
            <select id="ed_cam">
              <option value="auto">Auto-detect Webcam</option>
              <option value="bottom-left-wide">Bottom Left - Wide (2-Person)</option>
              <option value="bottom-left">Bottom Left</option>
              <option value="mid-left">Middle Left</option>
              <option value="top-left">Top Left</option>
              <option value="bottom-right-wide">Bottom Right - Wide</option>
              <option value="bottom-right">Bottom Right</option>
              <option value="mid-right">Middle Right</option>
              <option value="top-right">Top Right</option>
            </select>
          </div>
          <div>
            <label for="ed_style">Caption Style</label>
            <select id="ed_style">
              <option value="bold">Bold</option>
              <option value="classic">Classic</option>
              <option value="neon">Neon</option>
              <option value="boxed">Boxed</option>
              <option value="minimal">Minimal</option>
            </select>
          </div>
          <div>
            <label for="ed_safe">Safe Zone</label>
            <select id="ed_safe">
              <option value="none">None</option>
              <option value="tiktok">TikTok</option>
              <option value="reels">Instagram Reels</option>
              <option value="shorts">YouTube Shorts</option>
            </select>
          </div>
          <div>
            <label for="ed_quality">Output Resolution</label>
            <select id="ed_quality">
              <option value="4k">4K UHD (2160p)</option>
              <option value="2k">2K QHD (1440p)</option>
              <option value="1080p">1080p FHD</option>
            </select>
          </div>
          <div>
            <label for="ed_enhance">AI Detail Engine</label>
            <select id="ed_enhance">
              <option value="shader">FSRCNNX Neural Shader (Fast)</option>
              <option value="ai">Real-ESRGAN AI Video</option>
              <option value="ai_max">Real-ESRGAN Max Photo Detail (x4plus)</option>
              <option value="off">Standard Fast</option>
            </select>
          </div>
        </div>
        <div style="display:flex; gap:16px; flex-wrap:wrap; font-size:12.5px;">
          <label style="display:flex; gap:6px; align-items:center;"><input type="checkbox" id="ed_zoom" style="width:auto;"> Reaction Punch-In Zoom</label>
          <label style="display:flex; gap:6px; align-items:center;"><input type="checkbox" id="ed_tighten" style="width:auto;"> Silence Tighten Cut</label>
          <label style="display:flex; gap:6px; align-items:center;"><input type="checkbox" id="ed_sync" checked style="width:auto;"> Auto-Sync to Drive</label>
        </div>
        <div>
          <label for="ed_caps">Editable Captions (<code>start --&gt; end | spoken line</code> per row)</label>
          <textarea id="ed_caps" rows="5" style="width:100%; background:#090d16; color:#e2e8f0; border:1px solid var(--border); border-radius:8px; padding:8px; font-family:monospace; font-size:12px;"></textarea>
        </div>
        <div style="display:flex; justify-content:space-between; align-items:center; margin-top:4px;">
          <span id="ed_status" style="font-size:12.5px; color:var(--accent-cyan); font-weight:600;"></span>
          <div style="display:flex; gap:10px;">
            <button type="button" class="btn" onclick="closeEditor()">Cancel</button>
            <button type="button" class="btn primary" id="ed_save_btn" onclick="saveRerender()">🎬 Re-Render & Save</button>
          </div>
        </div>
      </div>
    </div>
  </div>
</div>

<script>
// 3D Particle Depth Field & Horizon Perspective Grid
(() => {
  const cv = document.getElementById("studio3d");
  if (!cv) return;
  const ctx = cv.getContext("2d");
  let w = 0, h = 0, mx = 0.5, my = 0.5;
  const pts = Array.from({length: 52}, () => ({
    x: (Math.random() - 0.5) * 2, y: (Math.random() - 0.5) * 2,
    z: Math.random() * 1.4 + 0.2, hue: Math.random() > 0.5 ? "34,211,238" : "139,92,246",
  }));
  function resize() { w = cv.width = window.innerWidth; h = cv.height = window.innerHeight; }
  resize();
  window.addEventListener("resize", resize);
  window.addEventListener("mousemove", e => { mx = e.clientX / Math.max(1, w); my = e.clientY / Math.max(1, h); });
  function tick() {
    ctx.clearRect(0, 0, w, h);
    const ox = (mx - 0.5) * 60, oy = (my - 0.5) * 38;
    ctx.strokeStyle = "rgba(99, 102, 241, 0.08)";
    ctx.lineWidth = 1;
    const hy = h * 0.62 + oy * 0.25;
    for (let i = -8; i <= 8; i++) {
      ctx.beginPath(); ctx.moveTo(w / 2 + i * 38 + ox * 0.2, hy); ctx.lineTo(w / 2 + i * 190 - ox, h); ctx.stroke();
    }
    for (let r = 1; r <= 6; r++) {
      const y = hy + Math.pow(r / 6, 1.8) * (h - hy);
      ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(w, y); ctx.stroke();
    }
    for (const p of pts) {
      p.z -= 0.0022;
      if (p.z <= 0.15) p.z = 1.6;
      const sx = (p.x / p.z) * (w * 0.42) + w * 0.5 - ox / p.z * 0.5;
      const sy = (p.y / p.z) * (h * 0.42) + h * 0.5 - oy / p.z * 0.5;
      if (sx < -20 || sx > w + 20 || sy < -20 || sy > h + 20) continue;
      ctx.fillStyle = `rgba(${p.hue}, ${Math.min(0.65, 1.2 - p.z * 0.7)})`;
      ctx.beginPath(); ctx.arc(sx, sy, Math.max(0.8, 3.2 - p.z * 1.6), 0, Math.PI * 2); ctx.fill();
    }
    requestAnimationFrame(tick);
  }
  requestAnimationFrame(tick);
})();

// 3D Gimbal Tilt on Live Frame Monitor
(() => {
  const stage = document.getElementById("stage3d"), phone = document.getElementById("phone3d");
  if (!stage || !phone) return;
  stage.addEventListener("mousemove", e => {
    const r = stage.getBoundingClientRect();
    phone.style.transform = `rotateY(${((e.clientX - r.left) / r.width - 0.5) * 22}deg) rotateX(${-((e.clientY - r.top) / r.height - 0.5) * 16}deg)`;
  });
  stage.addEventListener("mouseleave", () => { phone.style.transform = "rotateY(-8deg) rotateX(4deg)"; });
})();

const TOKEN = "__TOKEN__";
const $ = s => document.querySelector(s);
const $$ = s => document.querySelectorAll(s);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));

async function api(path, body) {
  const res = await fetch(path, body !== undefined ? {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Token": TOKEN },
    body: JSON.stringify(body)
  } : {
    headers: { "X-Token": TOKEN }
  });
  return res.json();
}

const F = ["source","auto_pilot","top","range","url","url2","url3","url4","profile","category","layout","cam","quality","enhance","streamer","min_conf","min_rating","caption_style","style","extra","sync_dir","info_sync_dir",
           "safe_zone","reaction_zoom","tighten","focus","watermark","longform","auto_pilot1",
           "auto_pilot2","top2","range2","profile2","layout2","category2","streamer2","cam2","focus2","style2","reaction_zoom2","tighten2",
           "auto_pilot3","top3","range3","profile3","layout3","category3","streamer3","cam3","focus3","style3","reaction_zoom3","tighten3",
           "auto_pilot4","top4","range4","profile4","layout4","category4","streamer4","cam4","focus4","style4","reaction_zoom4","tighten4"];

let ACTIVE_SLOT = 1;
const LAST_INSPECT_PLANS = {};
const SHARED_CTRLS = new Set(["quality","enhance","safe_zone","caption_style","min_conf","min_rating","watermark","longform"]);
const slotSfx = slot => (slot === 1 ? "" : String(slot));
function slotField(base, slot = ACTIVE_SLOT) {
  return $("#" + base + slotSfx(slot));
}
function effVal(base, slot = ACTIVE_SLOT) {
  const el = slotField(base, slot);
  const v = el ? el.value : "";
  if (slot > 1 && (!v || v === "inherit")) {
    if (base === "category") return "auto";
    if (base === "streamer" || base === "range" || base === "top") return base === "top" ? "0" : "";
    const m = $("#" + base);
    return m ? m.value : "";
  }
  return v;
}
function isSlotAuto(slot = 1) {
  const globalOn = ($("#auto_pilot")?.value || "on") === "on";
  const apEl = $("#auto_pilot" + slot);
  const apVal = apEl ? (apEl.value || "inherit") : "inherit";
  const prof = (slotField("profile", slot)?.value || "");
  const lay = (slotField("layout", slot)?.value || "");
  if (prof === "auto" || lay === "auto") return true;
  if (apVal === "on") return true;
  if (apVal === "off") return false;
  return globalOn;
}
function openSlots() {
  const out = [1];
  for (let i = 2; i <= 4; i++) {
    const box = $("#channel" + i + "_box");
    if (box && !box.classList.contains("hide")) out.push(i);
  }
  return out;
}
function activeLinkCount() {
  let n = 0;
  for (let i = 1; i <= 4; i++) {
    if ((slotField("url", i)?.value || "").trim()) n++;
  }
  return n;
}
function shortUrlBadge(slot) {
  const u = (slotField("url", slot)?.value || "").trim();
  const st = (slotField("streamer", slot)?.value || "").trim();
  if (st) return st.slice(0, 14);
  const p = LAST_INSPECT_PLANS[slot];
  if (p && p.creator_name) return String(p.creator_name).slice(0, 14);
  const m = u.match(/(?:v=|youtu\.be\/|twitch\.tv\/|kick\.com\/|youtube\.com\/@)([\w.-]{2,14})/i);
  if (m) return m[1].slice(0, 12);
  return slot === 1 ? "Main" : `Link ${slot}`;
}

function tab(t) {
  $$("section").forEach(s => s.classList.add("hide"));
  $("#t-" + t).classList.remove("hide");
  $$("nav button").forEach(b => b.classList.toggle("on", b.dataset.t == t));
  location.hash = t;
  if (t == "clips") { loadClips(); pollEnhanceStatus(); }
  if (t == "setup") { loadKeys(); loadWatchlist(); loadCreatorDnas(); }
}

$$("nav button").forEach(b => b.onclick = () => tab(b.dataset.t));

function dockTab(name, btn) {
  ["frame", "ai", "export"].forEach(k => $("#dock-" + k).classList.toggle("hide", k !== name));
  $$(".dock-tab").forEach(b => b.classList.toggle("on", b === btn));
}

function selectStudioSlot(slot, openDock = false) {
  ACTIVE_SLOT = slot;
  if (openDock) SHOW_MANUAL = true;
  syncVisualControls();
  renderPhone3D();
  if (openDock && $("#manual_dock_wrap")) {
    $("#manual_dock_wrap").scrollIntoView({ behavior: "smooth", block: "nearest" });
  }
}

function copySlotToAll() {
  const srcSlot = ACTIVE_SLOT;
  const slots = openSlots();
  const keys = ["profile","layout","cam","focus","style","reaction_zoom","tighten","category"];
  const srcAuto = $("#auto_pilot" + srcSlot)?.value || "inherit";
  for (const s of slots) {
    if (s === srcSlot) continue;
    const apEl = $("#auto_pilot" + s);
    if (apEl) apEl.value = isSlotAuto(srcSlot) ? "on" : (srcAuto === "inherit" ? "inherit" : "off");
    for (const k of keys) {
      const val = effVal(k, srcSlot);
      setSelectOrInput(slotField(k, s), val);
    }
  }
  syncVisualControls();
  renderPhone3D();
  api("/api/settings", form());
}

function setSlotManual(slot) {
  const apEl = $("#auto_pilot" + slot);
  if (apEl) apEl.value = "off";
  if ((slotField("profile", slot)?.value || "") === "auto") slotField("profile", slot).value = slot === 1 ? "highlights" : "";
  if ((slotField("layout", slot)?.value || "") === "auto") slotField("layout", slot).value = slot === 1 ? "crop" : "";
}

function toggleSlotAuto(slot) {
  const currentlyAuto = isSlotAuto(slot);
  const apEl = $("#auto_pilot" + slot);
  if (currentlyAuto) {
    setSlotManual(slot);
    ACTIVE_SLOT = slot;
  } else {
    if (apEl) apEl.value = "on";
  }
  syncVisualControls();
  renderPhone3D();
  api("/api/settings", form());
}

function enableAiAutoAll() {
  $("#auto_pilot").value = "on";
  for (let i = 1; i <= 4; i++) {
    const ap = $("#auto_pilot" + i);
    if (ap) ap.value = "inherit";
  }
  syncVisualControls();
  renderPhone3D();
  api("/api/settings", form());
}

function onInlineSlotChange(slot, key, val) {
  if (key === "top" || key === "range") {
    if ($("#msg")) $("#msg").textContent = "";
    syncVisualControls();
    if (ACTIVE_SLOT === slot) renderPhone3D();
    api("/api/settings", form());
    return;
  }
  if ((key === "profile" || key === "layout")) {
    const apEl = $("#auto_pilot" + slot);
    const profV = (slotField("profile", slot)?.value || "");
    const layV = (slotField("layout", slot)?.value || "");
    if (val === "auto") {
      if (apEl) apEl.value = "on";
    } else if (!profV && !layV) {
      if (apEl) apEl.value = "inherit";
    } else {
      if (apEl) apEl.value = "off";
    }
  }
  if (ACTIVE_SLOT === slot) renderPhone3D();
  syncVisualControls();
  api("/api/settings", form());
}

function onDockSlotInput(key, val) {
  const el = slotField(key, ACTIVE_SLOT);
  if (el) el.value = val;
  if ($("#msg")) $("#msg").textContent = "";
  syncVisualControls();
  renderPhone3D();
  api("/api/settings", form());
}

function onDockStreamerInput(val) {
  const el = slotField("streamer", ACTIVE_SLOT);
  if (el) el.value = val;
  syncVisualControls();
  api("/api/settings", form());
}

function setSelectOrInput(el, val) {
  if (!el) return;
  if (el.tagName === "SELECT") {
    const opt = Array.from(el.options || []).find(o => o.value.toLowerCase() === String(val ?? "").toLowerCase());
    if (opt) { el.value = opt.value; return; }
  }
  el.value = val;
}

function setCtrl(id, val) {
  if (SHARED_CTRLS.has(id)) {
    setSelectOrInput($("#" + id), val);
  } else {
    setSelectOrInput(slotField(id, ACTIVE_SLOT), val);
    if ((id === "layout" || id === "profile") && val !== "auto" && isSlotAuto(ACTIVE_SLOT)) {
      setSlotManual(ACTIVE_SLOT);
    }
  }
  syncVisualControls();
  renderPhone3D();
  api("/api/settings", form());
}

function toggleSw(id, swId) {
  if (id === "longform") {
    const el = $("#" + id);
    el.value = el.value === "on" ? "off" : "on";
  } else {
    const cur = effVal(id, ACTIVE_SLOT) || (id === "reaction_zoom" ? "on" : "off");
    const next = cur === "on" ? "off" : "on";
    const el = slotField(id, ACTIVE_SLOT);
    if (el) el.value = next;
  }
  syncVisualControls();
  renderPhone3D();
  api("/api/settings", form());
}

let SHOW_MANUAL = false;
function toggleAutoPilot() {
  const ap = $("#auto_pilot");
  ap.value = ap.value === "on" ? "off" : "on";
  for (let i = 1; i <= 4; i++) {
    const apEl = $("#auto_pilot" + i);
    if (apEl) apEl.value = "inherit";
  }
  if (ap.value === "off") SHOW_MANUAL = true;
  syncVisualControls();
  renderPhone3D();
  api("/api/settings", form());
}
function toggleManualDock() {
  SHOW_MANUAL = !SHOW_MANUAL;
  syncVisualControls();
}

function applyPlanToSlot(slot, p) {
  const setVal = (key, v) => {
    const el = slotField(key, slot);
    if (el && v !== undefined && v !== null && v !== "") {
      if (key === "category" && slot > 1) {
        const cap = String(v).charAt(0).toUpperCase() + String(v).slice(1).toLowerCase();
        const opt = Array.from(el.options || []).find(o => o.value.toLowerCase() === String(v).toLowerCase());
        el.value = opt ? opt.value : "";
      } else {
        el.value = String(v);
      }
    }
  };
  setVal("profile", p.profile);
  setVal("layout", p.layout);
  setVal("category", (p.category || "").toLowerCase());
  setVal("focus", p.focus);
  setVal("style", p.style);
  setVal("cam", p.cam);
  const stEl = slotField("streamer", slot);
  if (p.creator_name && stEl && !stEl.value.trim()) stEl.value = p.creator_name;
  const rzEl = slotField("reaction_zoom", slot);
  if (rzEl) rzEl.value = p.reaction_zoom ? "on" : "off";
  const tigEl = slotField("tighten", slot);
  if (tigEl) tigEl.value = p.tighten ? "on" : "off";
}

function applyDetectedCreator(slot, name) {
  const stEl = slotField("streamer", slot);
  if (stEl) stEl.value = name;
  if (LAST_INSPECT_PLANS[slot]) {
    renderSlotInspectCard(slot, LAST_INSPECT_PLANS[slot], { prevAuto: isSlotAuto(slot), matched: true, prevStreamer: name });
  }
  syncVisualControls();
  api("/api/settings", form());
}

function renderSlotInspectCard(slot, p, cmp) {
  const card = $("#inspect_card_" + slot);
  if (!card) return;
  card.classList.remove("hide");
  const titleHtml = p.video_title ? `<div style="font-weight:700; color:#fff; margin-bottom:3px;">📺 ${esc(p.video_title)}${p.creator_name ? ` <span style="color:var(--cyan);">· ${esc(p.creator_name)}</span>` : ""}</div>` : "";
  const dnaNote = p.creator_dna && p.creator_dna.acting_style
    ? `<div style="margin-top:4px; color:var(--cyan);"><b>🧬 Creator DNA:</b> ${esc(p.creator_dna.acting_style)} (${(p.creator_dna.catchphrases || []).slice(0, 4).map(esc).join(", ")})</div>`
    : "";
  let checkHtml = "";
  if (cmp.prevAuto) {
    checkHtml = `<span style="color:#34d399; font-weight:700;">✅ AI Auto-Director active — this link will be configured automatically.</span>`;
  } else if (cmp.matched) {
    checkHtml = `<span style="color:#34d399; font-weight:700;">✅ Your manual settings matched AI!</span>`;
  } else {
    checkHtml = `<span style="color:#fbbf24; font-weight:700;">✨ AI updated from [${esc(cmp.prevLabel)}] → [${esc((p.profile||"").toUpperCase())} · ${esc((p.layout||"").toUpperCase())}]</span>`;
  }
  let creatorWarn = "";
  const curSt = (slotField("streamer", slot)?.value || "").trim();
  if (p.creator_name && curSt && !curSt.toLowerCase().includes(p.creator_name.toLowerCase()) && !p.creator_name.toLowerCase().includes(curSt.toLowerCase())) {
    creatorWarn = `<div style="margin-top:5px; color:#fbbf24; display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
      <span>⚠️ Streamer is set to <b>"${esc(curSt)}"</b>, but this video's creator is <b>"${esc(p.creator_name)}"</b>.</span>
      <button type="button" class="btn" style="padding:2px 8px; font-size:11px; border-color:rgba(251,191,36,0.5); color:#fde68a;" onclick="applyDetectedCreator(${slot}, ${esc(JSON.stringify(p.creator_name))})">Use "${esc(p.creator_name)}"</button>
    </div>`;
  }
  card.innerHTML = `
    ${titleHtml}
    <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap; margin-bottom:3px;">
      <span><b>🤖 AI Choice (${esc((p.profile||"").toUpperCase())} · ${esc((p.layout||"").toUpperCase())} · ${esc((p.category||"auto").toUpperCase())}):</b> ${esc(p.reason || "Optimized automatically")}</span>
      <button type="button" class="btn" style="padding:2px 8px; font-size:11px; border-color:rgba(34,211,238,0.4); color:var(--cyan);" onclick="selectStudioSlot(${slot})">👁️ Preview 3D</button>
    </div>
    <div>${checkHtml}</div>
    ${creatorWarn}
    ${dnaNote}
  `;
}

async function runAutoInspect(onlySlot) {
  const src = $("#source").value;
  const targets = [];
  const slots = onlySlot ? [onlySlot] : openSlots();
  for (const s of slots) {
    const u = (slotField("url", s)?.value || "").trim();
    if (u) targets.push({ slot: s, url: u, source: src });
  }
  if (!targets.length) {
    $("#msg").textContent = onlySlot ? `Paste Video / Stream ${onlySlot} link or file path first.` : "Paste a video link or file path first.";
    return;
  }
  $("#msg").textContent = "";
  const btn = $("#btn_auto_inspect");
  const slotBtn = onlySlot ? $("#btn_inspect_" + onlySlot) : null;
  btn.disabled = true;
  if (slotBtn) { slotBtn.disabled = true; slotBtn.textContent = "⏳..."; }
  btn.textContent = `⏳ Inspecting ${targets.length} link${targets.length > 1 ? "s" : ""}...`;
  $("#ap_reason").classList.remove("hide");
  $("#ap_reason").textContent = `Inspecting frames, webcam layout, audio & title for ${targets.length} video(s) in parallel with Gemini Vision + OpenCV...`;

  // Snapshot current manual settings per target before applying AI recommendations
  const before = {};
  for (const t of targets) {
    const p0 = effVal("profile", t.slot) || "highlights";
    const l0 = effVal("layout", t.slot) || "crop";
    const c0 = effVal("category", t.slot) || "auto";
    before[t.slot] = {
      prevAuto: isSlotAuto(t.slot),
      prevProf: p0,
      prevLay: l0,
      prevCat: c0,
      prevLabel: `${p0} · ${l0} · ${c0}`,
    };
  }

  try {
    const res = await api("/api/auto-configure-batch", { targets, source: src });
    const rows = (res && res.results) || [];
    if (!rows.length) {
      $("#ap_reason").textContent = (res && res.error) || "Could not inspect targets yet.";
      return;
    }
    const summaries = [];
    for (const row of rows) {
      if (row.ok && row.plan) {
        const p = row.plan;
        const b = before[row.slot] || {};
        LAST_INSPECT_PLANS[row.slot] = p;
        applyPlanToSlot(row.slot, p);
        const matched = (b.prevProf === p.profile) && (b.prevLay === p.layout) &&
          ((b.prevCat || "").toLowerCase() === (p.category || "").toLowerCase() || b.prevCat === "auto");
        renderSlotInspectCard(row.slot, p, { ...b, matched });
        summaries.push(`<b>Link ${row.slot}:</b> ${esc((p.profile||"").toUpperCase())} · ${esc((p.layout||"").toUpperCase())}${p.creator_name ? " (" + esc(p.creator_name) + ")" : ""}`);
      } else {
        const card = $("#inspect_card_" + row.slot);
        if (card) {
          card.classList.remove("hide");
          card.innerHTML = `<span style="color:#fb7185;">⚠️ Could not inspect Link ${row.slot}: ${esc(row.error || "Unknown error")}</span>`;
        }
        summaries.push(`<b>Link ${row.slot}:</b> failed`);
      }
    }
    if (onlySlot) ACTIVE_SLOT = onlySlot;
    syncVisualControls();
    renderPhone3D();
    api("/api/settings", form());
    const apOff = ($("#auto_pilot")?.value || "on") !== "on";
    const fixAllBtn = apOff ? ` <button type="button" class="btn" style="padding:3px 9px; font-size:11px; margin-left:6px; border-color:rgba(34,211,238,0.45); color:var(--cyan);" onclick="enableAiAutoAll()">🤖 Turn On Equal AI Auto for All</button>` : "";
    $("#ap_reason").innerHTML = `<div><b>Inspected ${rows.length} link(s) equally:</b> ${summaries.join(" &nbsp;|&nbsp; ")}${fixAllBtn}</div>`;
  } finally {
    btn.disabled = false;
    if (slotBtn) { slotBtn.disabled = false; slotBtn.textContent = "✨ Inspect"; }
    syncVisualControls();
  }
}

function syncVisualControls() {
  const slots = openSlots();
  if (!slots.includes(ACTIVE_SLOT)) ACTIVE_SLOT = 1;
  const nLinks = activeLinkCount();
  const srcMode = $("#source")?.value || "live";
  const apOn = ($("#auto_pilot")?.value || "on") === "on";
  const allAuto = slots.every(s => isSlotAuto(s));
  const anyAuto = slots.some(s => isSlotAuto(s));
  if ($("#sw_auto")) $("#sw_auto").classList.toggle("on", apOn);
  if ($("#ap_badge")) {
    $("#ap_badge").textContent = apOn
      ? (allAuto ? `ACTIVE · EQUAL AI FOR ALL ${slots.length} LINK${slots.length>1?"S":""}` : "ACTIVE (MIXED OVERRIDES)")
      : (anyAuto ? "MANUAL · SOME LINKS AI" : "MANUAL OVERRIDE");
  }
  if ($("#btn_auto_inspect") && !$("#btn_auto_inspect").disabled) {
    $("#btn_auto_inspect").textContent = nLinks > 1 ? `✨ Inspect All (${nLinks})` : "✨ Inspect & Preview";
  }
  if ($("#manual_dock_wrap")) $("#manual_dock_wrap").classList.toggle("hide", apOn && !SHOW_MANUAL);
  if ($("#btn_toggle_manual")) $("#btn_toggle_manual").textContent = (apOn && !SHOW_MANUAL) ? "🎛 Customize" : "▲ Hide Studio";

  // Studio Target Switcher Bar + 3D Stage Quick Switcher
  const tbar = $("#studio_target_bar");
  const stgPills = $("#stage_slot_pills");
  if (stgPills) {
    stgPills.innerHTML = slots.length > 1
      ? slots.map(s => `<button type="button" class="seg-pill ${ACTIVE_SLOT === s ? "on" : ""}" style="padding:2px 8px; font-size:10.5px; border-radius:7px;" onclick="selectStudioSlot(${s})">#${s}</button>`).join("")
      : "";
  }
  if (tbar) {
    const pills = slots.map(s => {
      const autoS = isSlotAuto(s);
      return `<button type="button" class="seg-pill ${ACTIVE_SLOT === s ? "on" : ""}" style="padding:5px 10px; font-size:11.5px;" onclick="selectStudioSlot(${s})">#${s} · ${esc(shortUrlBadge(s))} ${autoS ? "🤖" : "🎛"}</button>`;
    }).join("");
    const activeAuto = isSlotAuto(ACTIVE_SLOT);
    const copyBtn = slots.length > 1
      ? `<button type="button" class="btn" style="padding:4px 9px; font-size:11px;" onclick="copySlotToAll()" title="Apply Link ${ACTIVE_SLOT} framing/clips to all open links">📋 Copy to All</button>`
      : "";
    tbar.innerHTML = `<div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;"><span style="font-size:11px; color:var(--muted); font-weight:700;">EDITING:</span>${pills}</div>
      <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">${copyBtn}<button type="button" class="seg-pill ${activeAuto ? "on" : ""}" style="padding:4px 9px; font-size:11px;" onclick="toggleSlotAuto(${ACTIVE_SLOT})">${activeAuto ? "🤖 Link " + ACTIVE_SLOT + ": AI Auto" : "🎛 Link " + ACTIVE_SLOT + ": Manual"}</button></div>`;
  }

  // Per-slot card highlight, mode pill & zero-congestion summary chipstrip
  for (let s = 1; s <= 4; s++) {
    const box = $("#channel" + s + "_box");
    if (box) box.classList.toggle("selected", ACTIVE_SLOT === s);
    const autoS = isSlotAuto(s);
    const mbtn = $("#slot_mode_btn_" + s);
    if (mbtn) {
      mbtn.classList.toggle("on", autoS);
      mbtn.textContent = autoS ? "🤖 AI" : "🎛 Manual";
    }
    const sbtn = $("#btn_studio_" + s);
    if (sbtn) {
      sbtn.style.borderColor = ACTIVE_SLOT === s ? "var(--cyan)" : "";
      sbtn.style.color = ACTIVE_SLOT === s ? "var(--cyan)" : "";
    }
    const stat = $("#slot_status_" + s);
    if (stat) {
      const chips = [];
      if (autoS) {
        chips.push(`<span class="cfg-chip ai">🤖 AI Auto</span>`);
      } else {
        const pr = effVal("profile", s) || "highlights";
        const la = effVal("layout", s) || "crop";
        const ca = effVal("category", s) || "auto";
        chips.push(`<span class="cfg-chip acc">${esc(pr)}</span>`);
        chips.push(`<span class="cfg-chip">${esc(la)}</span>`);
        chips.push(`<span class="cfg-chip">📁 ${esc(ca)}</span>`);
      }
      const stN = (slotField("streamer", s)?.value || "").trim();
      if (stN) chips.push(`<span class="cfg-chip">👤 ${esc(stN)}</span>`);
      const topNum = parseInt((slotField("top", s)?.value || "0").trim() || "0", 10) || 0;
      const urlSet = Boolean((slotField("url", s)?.value || "").trim());
      const topWrap = $("#top_wrap_" + s);
      if (topWrap) topWrap.classList.toggle("needs-clips", srcMode !== "live" && urlSet && topNum < 1);
      if (srcMode !== "live") {
        const rgV = (slotField("range", s)?.value || "").trim();
        if (topNum > 0) {
          chips.push(`<span class="cfg-chip acc">🎞 ${topNum} clip${topNum === 1 ? "" : "s"}</span>`);
        } else {
          chips.push(`<span class="cfg-chip warn">⚠️ Set clips (0)</span>`);
        }
        if (rgV) chips.push(`<span class="cfg-chip">⏱ ${esc(rgV)}</span>`);
      }
      stat.innerHTML = chips.join("");
    }
  }

  const lay = effVal("layout", ACTIVE_SLOT) || "crop";
  $$("#lay_tiles .lay-tile").forEach(t => t.classList.toggle("on", t.dataset.lay === lay));
  const cam = effVal("cam", ACTIVE_SLOT) || "auto";
  $$("#cam_map .cam-dot").forEach(d => d.classList.toggle("on", d.dataset.cam === cam));
  if ($("#cam_auto_btn")) $("#cam_auto_btn").classList.toggle("on", cam === "auto");
  const prof = effVal("profile", ACTIVE_SLOT) || "highlights";
  $$("#prof_pills .seg-pill").forEach(p => p.classList.toggle("on", p.dataset.prof === prof));
  const sty = effVal("style", ACTIVE_SLOT) || "bold";
  $$("#style_pills .seg-pill").forEach(p => p.classList.toggle("on", p.dataset.style === sty));
  $$("#capstyle_pills .seg-pill").forEach(p => p.classList.toggle("on", p.dataset.cap === $("#caption_style").value));
  const foc = effVal("focus", ACTIVE_SLOT) || "viral";
  $$("#focus_pills .seg-pill").forEach(p => p.classList.toggle("on", p.dataset.foc === foc));
  $$("#conf_pills .seg-pill").forEach(p => p.classList.toggle("on", p.dataset.conf === $("#min_conf").value));
  $$("#qual_pills .seg-pill").forEach(p => p.classList.toggle("on", p.dataset.q === $("#quality").value));
  $$("#enh_pills .seg-pill").forEach(p => p.classList.toggle("on", p.dataset.enh === ($("#enhance").value || "shader")));
  $$("#safe_pills .seg-pill").forEach(p => p.classList.toggle("on", p.dataset.sz === $("#safe_zone").value));
  const cat = (effVal("category", ACTIVE_SLOT) || "auto").toLowerCase();
  $$("#cat_pills .seg-pill").forEach(p => p.classList.toggle("on", p.dataset.cat === cat));
  if ($("#sw_zoom")) $("#sw_zoom").classList.toggle("on", (effVal("reaction_zoom", ACTIVE_SLOT) || "on") === "on");
  if ($("#sw_tighten")) $("#sw_tighten").classList.toggle("on", (effVal("tighten", ACTIVE_SLOT) || "off") === "on");
  if ($("#sw_longform")) $("#sw_longform").classList.toggle("on", $("#longform").value === "on");
  if ($("#dock_streamer") && document.activeElement !== $("#dock_streamer")) $("#dock_streamer").value = (slotField("streamer", ACTIVE_SLOT)?.value || "");
  if ($("#dock_streamer_lbl")) $("#dock_streamer_lbl").textContent = `Streamer Name (Link ${ACTIVE_SLOT})`;
  if ($("#dock_cat_lbl")) $("#dock_cat_lbl").textContent = `Drive Category (Link ${ACTIVE_SLOT})`;
  if ($("#dock_top")) {
    if (document.activeElement !== $("#dock_top")) $("#dock_top").value = (slotField("top", ACTIVE_SLOT)?.value || "0");
    $("#dock_top").placeholder = "0";
  }
  if ($("#dock_top_lbl")) $("#dock_top_lbl").textContent = `Max Clips (Link ${ACTIVE_SLOT})`;
  if ($("#dock_range") && document.activeElement !== $("#dock_range")) $("#dock_range").value = (slotField("range", ACTIVE_SLOT)?.value || "");
  if ($("#dock_range_lbl")) $("#dock_range_lbl").textContent = `Time Range (Link ${ACTIVE_SLOT})`;
  const mr = $("#min_rating").value || "5";
  if ($("#rating_slider")) $("#rating_slider").value = mr;
  if ($("#rating_lbl")) $("#rating_lbl").textContent = mr + "/10";
  if ($("#add_channel_btn")) $("#add_channel_btn").disabled = slots.length >= 4;
}

function renderPhone3D() {
  const lay = effVal("layout", ACTIVE_SLOT) || "crop", sz = $("#safe_zone").value || "none", st = effVal("style", ACTIVE_SLOT) || "bold";
  const zoomOn = (effVal("reaction_zoom", ACTIVE_SLOT) || "on") === "on", c = $("#p3d_canvas");
  if (!c) return;
  let html = "";
  if (lay === "split" || lay === "half") {
    const ch = lay === "half" ? 50 : 36;
    html = `<div style="height:${ch}%;background:linear-gradient(135deg,#0f766e,#1d4ed8);display:flex;align-items:center;justify-content:center;font-size:28px;border-bottom:2px solid rgba(255,255,255,0.2);">😎</div>
            <div style="flex:1;background:linear-gradient(160deg,#1e1b4b,#090d16);display:flex;align-items:center;justify-content:center;font-size:11px;color:#94a3b8;font-weight:700;">GAMEPLAY ACTION</div>`;
  } else if (lay === "duo_split") {
    html = `<div style="height:36%;display:flex;gap:2px;"><div style="flex:1;background:linear-gradient(135deg,#0284c7,#1d4ed8);display:flex;align-items:center;justify-content:center;font-size:24px;">🧑</div><div style="flex:1;background:linear-gradient(135deg,#6d28d9,#4338ca);display:flex;align-items:center;justify-content:center;font-size:24px;">🧔</div></div>
            <div style="flex:1;background:linear-gradient(160deg,#1e1b4b,#090d16);display:flex;align-items:center;justify-content:center;font-size:11px;color:#94a3b8;font-weight:700;">2-PLAYER GAMEPLAY</div>`;
  } else if (lay === "podcast") {
    html = `<div style="height:49%;background:linear-gradient(135deg,#0369a1,#1e3a8a);display:flex;align-items:center;justify-content:center;font-size:32px;margin-bottom:2px;">🎙️🧑</div>
            <div style="height:50%;background:linear-gradient(135deg,#6b21a8,#312e81);display:flex;align-items:center;justify-content:center;font-size:32px;">🧔🎙️</div>`;
  } else if (lay === "circle_cam") {
    html = `<div style="flex:1;background:linear-gradient(160deg,#0f172a,#1e1b4b);display:flex;align-items:center;justify-content:center;font-size:11px;color:#94a3b8;font-weight:700;">FULL GAMEPLAY</div><div class="prev-circle-cam">😎</div>`;
  } else if (lay === "basecam") {
    html = `<div style="flex:1;background:linear-gradient(160deg,#0f172a,#1e1b4b);display:flex;align-items:center;justify-content:center;font-size:11px;color:#94a3b8;font-weight:700;">78% GAMEPLAY</div><div class="prev-pip-cam">😎</div>`;
  } else if (lay === "blur" || lay === "fit") {
    html = `<div style="flex:1;background:${lay==="blur"?"linear-gradient(180deg,#1e293b,#090d16)":"#05070e"};display:flex;align-items:center;justify-content:center;"><div style="width:100%;height:122px;background:linear-gradient(135deg,#1d4ed8,#4f46e5);display:flex;align-items:center;justify-content:center;font-size:11px;font-weight:800;">16:9 FULL FRAME</div></div>`;
  } else {
    html = `<div style="flex:1;background:linear-gradient(155deg,#1e1b4b,#0f172a);display:flex;flex-direction:column;align-items:center;justify-content:center;gap:6px;"><div style="font-size:34px;">🔥🎬</div><div style="font-size:10px;color:#67e8f9;font-weight:700;">${lay==="podcast_cut"?"ACTIVE SPEAKER SHIFT · INTERVIEW":"HOLDMOVE AUTO-TRACK"}</div></div>`;
  }
  c.innerHTML = html;
  $("#p3d_wm").textContent = ($("#watermark").value || "").trim();
  const subs = $("#p3d_subs");
  subs.style.bottom = sz === "none" ? "52px" : "86px";
  subs.style.color = st === "neon" ? "#f472b6" : "#fff";
  subs.style.background = st === "boxed" ? "rgba(0,0,0,0.75)" : "transparent";
  subs.style.borderRadius = st === "boxed" ? "6px" : "0";
  subs.style.padding = st === "boxed" ? "3px 6px" : "0";
  $("#p3d_safe").innerHTML = sz !== "none" ? `<div style="position:absolute;right:8px;bottom:78px;display:flex;flex-direction:column;gap:8px;opacity:0.55;font-size:14px;"><span>❤️</span><span>💬</span><span>↗️</span></div><div style="position:absolute;inset:auto 8px 10px 8px;height:44px;border:1px dashed rgba(251,191,36,0.55);border-radius:8px;display:flex;align-items:center;justify-content:center;font-size:9px;color:#fbbf24;font-weight:700;">${sz.toUpperCase()} SAFE BAR</div>` : "";
  const linkPrefix = openSlots().length > 1 ? `LINK ${ACTIVE_SLOT} · ` : "";
  const srcMode = $("#source")?.value || "live";
  const topActive = parseInt((slotField("top", ACTIVE_SLOT)?.value || "0").trim() || "0", 10) || 0;
  const clipTag = srcMode !== "live" ? (topActive > 0 ? ` · ${topActive} CLIP${topActive === 1 ? "" : "S"}` : " · 0 CLIPS") : "";
  const autoTag = (isSlotAuto(ACTIVE_SLOT) && !LAST_INSPECT_PLANS[ACTIVE_SLOT]) ? " · AI AUTO" : "";
  $("#stage_badge").textContent = `${linkPrefix}${lay.toUpperCase()}${clipTag}${zoomOn?" · 12% ZOOM":""}${sz!=="none"?" · "+sz.toUpperCase():""}${autoTag}`;
}

$$("#lay_tiles .lay-tile").forEach(el => el.onclick = () => setCtrl("layout", el.dataset.lay));
$$("#cam_map .cam-dot").forEach(el => el.onclick = () => setCtrl("cam", el.dataset.cam));
$$("#prof_pills .seg-pill").forEach(el => el.onclick = () => setCtrl("profile", el.dataset.prof));
$$("#style_pills .seg-pill").forEach(el => el.onclick = () => setCtrl("style", el.dataset.style));
$$("#capstyle_pills .seg-pill").forEach(el => el.onclick = () => setCtrl("caption_style", el.dataset.cap));
$$("#focus_pills .seg-pill").forEach(el => el.onclick = () => setCtrl("focus", el.dataset.foc));
$$("#conf_pills .seg-pill").forEach(el => el.onclick = () => setCtrl("min_conf", el.dataset.conf));
$$("#qual_pills .seg-pill").forEach(el => el.onclick = () => setCtrl("quality", el.dataset.q));
$$("#enh_pills .seg-pill").forEach(el => el.onclick = () => setCtrl("enhance", el.dataset.enh));
$$("#safe_pills .seg-pill").forEach(el => el.onclick = () => setCtrl("safe_zone", el.dataset.sz));
$$("#cat_pills .seg-pill").forEach(el => el.onclick = () => setCtrl("category", el.dataset.cat));

let since = 0, running = false, activeStreamFilter = "ALL";

function addNextChannel() {
  for (let i = 2; i <= 4; i++) {
    const box = $("#channel" + i + "_box");
    if (box && box.classList.contains("hide")) {
      box.classList.remove("hide");
      if ($("#auto_pilot" + i)) $("#auto_pilot" + i).value = "inherit";
      if ($("#top" + i) && !$("#top" + i).value.trim()) $("#top" + i).value = "0";
      syncVisualControls();
      renderPhone3D();
      $("#url" + i).focus();
      break;
    }
  }
}

function removeChannel(n) {
  const box = $("#channel" + n + "_box");
  if (box) {
    box.classList.add("hide");
    ["url","range","profile","layout","category","streamer","cam","focus","style","reaction_zoom","tighten"].forEach(k => {
      if ($("#" + k + n)) $("#" + k + n).value = "";
    });
    if ($("#top" + n)) $("#top" + n).value = "0";
    if ($("#auto_pilot" + n)) $("#auto_pilot" + n).value = "inherit";
    if ($("#inspect_card_" + n)) { $("#inspect_card_" + n).classList.add("hide"); $("#inspect_card_" + n).innerHTML = ""; }
    delete LAST_INSPECT_PLANS[n];
    if (ACTIVE_SLOT === n) ACTIVE_SLOT = 1;
    syncVisualControls();
    renderPhone3D();
    api("/api/settings", form());
  }
}

function syncChannelVisibility() {
  for (let i = 2; i <= 4; i++) {
    const el = $("#url" + i);
    if (el && el.value.trim()) {
      $("#channel" + i + "_box").classList.remove("hide");
    }
  }
}

["url","url2","url3","url4"].forEach(id => {
  const el = $("#" + id);
  if (el) el.addEventListener("input", () => syncVisualControls());
});

function filterConsole() {
  const lg = $("#log");
  const children = Array.from(lg.children);
  children.forEach(c => {
    if (activeStreamFilter === "ALL") {
      c.style.display = "";
    } else {
      const txt = c.textContent || "";
      const matches = txt.includes("[" + activeStreamFilter + "]");
      c.style.display = matches || txt.startsWith("---") ? "" : "none";
    }
  });
}


// Source selection UI synchronization
function setSource(v) {
  $("#source").value = v;
  $$(".source-pill").forEach(p => p.classList.toggle("active", p.dataset.src == v));
  srcUI();
  api("/api/settings", form());
}

$$(".source-pill").forEach(p => {
  p.onclick = () => setSource(p.dataset.src);
});

function srcUI() {
  const v = $("#source").value;
  const u = $("#url");
  $$(".vod-only-slot").forEach(el => el.classList.toggle("hide", v === "live"));
  if ($("#dock_vod_row")) $("#dock_vod_row").classList.toggle("hide", v === "live");
  
  if (v == "live") {
    if ($("#urllabel")) $("#urllabel").textContent = "Up to 4 simultaneous live streams · Independent AI & Studio per link";
    u.placeholder = "https://www.youtube.com/watch?v=... or Twitch channel like shroud";
    $("#start").innerHTML = "<span>⚡</span> Start Live Clipping";
  } else if (v == "vod") {
    if ($("#urllabel")) $("#urllabel").textContent = "Up to 4 VODs / links · Set Clips, Range & AI independently per link";
    u.placeholder = "https://www.youtube.com/watch?v=... or twitch.tv/videos/...";
    $("#start").innerHTML = "<span>⚡</span> Find Viral Moments";
  } else {
    if ($("#urllabel")) $("#urllabel").textContent = "Up to 4 local video files · Set Clips, Range & AI independently per file";
    u.placeholder = "C:\\Videos\\recording.mp4 (Windows: Shift + right-click, 'Copy as path')";
    $("#start").innerHTML = "<span>⚡</span> Process Video Files";
  }
  syncVisualControls();
}

$("#source").addEventListener("change", () => {
  setSource($("#source").value);
});

// Quick Presets (apply to currently selected Link in Studio without downgrading 4K clarity)
function applyPreset(name, btn) {
  $$(".preset-chip").forEach(b => b.classList.toggle("on", b === btn));
  const setP = (k, v) => { const el = slotField(k, ACTIVE_SLOT); if (el) el.value = v; };
  if (!$("#quality").value) $("#quality").value = "4k";
  if (name === "cricket") {
    setP("profile", "cricket"); setP("layout", "crop"); setP("focus", "viral"); setP("style", "bold");
    $("#caption_style").value = "words";
  } else if (name === "podcast") {
    setP("profile", "podcast"); setP("layout", "podcast"); setP("style", "bold");
    $("#caption_style").value = "words";
  } else if (name === "podcast_cut") {
    setP("profile", "podcast"); setP("layout", "podcast_cut"); setP("style", "bold");
    $("#caption_style").value = "words";
  } else if (name === "gaming_split") {
    setP("profile", "gaming"); setP("layout", "split"); setP("cam", "mid-left"); setP("style", "bold");
    $("#caption_style").value = "words";
  } else if (name === "duo_gaming") {
    setP("profile", "gaming"); setP("layout", "duo_split"); setP("cam", "bottom-left-wide"); setP("style", "bold");
    $("#caption_style").value = "words";
  } else if (name === "circle_cam") {
    setP("profile", "gaming"); setP("layout", "circle_cam"); setP("cam", "auto"); setP("style", "bold");
  } else if (name === "drama") {
    setP("profile", "highlights"); setP("layout", "crop"); setP("focus", "trending"); setP("style", "bold");
  } else if (name === "viral_strict") {
    setP("profile", "highlights"); setP("layout", "crop");
    $("#min_conf").value = "high"; $("#min_rating").value = "7";
  }
  if (isSlotAuto(ACTIVE_SLOT)) setSlotManual(ACTIVE_SLOT);
  syncVisualControls(); renderPhone3D(); api("/api/settings", form());
}

function form() {
  const o = {};
  F.forEach(k => { const el = $("#" + k); if (el) o[k] = el.value; });
  return o;
}

async function init() {
  const s = await api("/api/state");
  F.forEach(k => {
    if (s.settings[k] !== undefined && $("#" + k)) {
      let v = s.settings[k];
      if (/^top[234]?$/.test(k) && String(v).trim() === "") v = "0";
      setSelectOrInput($("#" + k), v);
    }
  });
  setSource($("#source").value || "live"); syncChannelVisibility(); syncVisualControls(); renderPhone3D(); loadCreatorDnas();
  poll(); pollEnhanceStatus();
  setInterval(poll, 1000);
  const h = location.hash.slice(1);
  if (["clips", "setup"].includes(h)) tab(h);
}

function cls(t) {
  if (/ CLIP /.test(t)) return "clip";
  if (/ title: /.test(t)) return "title";
  if (/error|failed|Traceback|Missing/i.test(t)) return "err";
  if (t.startsWith("---") || /clip-watcher \d/i.test(t)) return "sys";
  return "";
}

async function poll() {
  const d = await api("/api/log?since=" + since);
  const lg = $("#log");
  const stick = lg.scrollHeight - lg.scrollTop - lg.clientHeight < 70;
  d.lines.forEach(l => {
    const e = document.createElement("div");
    e.className = cls(l.t);
    e.textContent = l.t;
    lg.appendChild(e);
    since = l.n;
  });
  if (d.lines.length && activeStreamFilter !== "ALL") filterConsole();
  while (lg.children.length > 2000) lg.removeChild(lg.firstChild);
  if (stick) lg.scrollTop = lg.scrollHeight;

  const st = d.state;
  running = st.running;
  $("#start").disabled = running;
  $("#stop").disabled = !running || st.stopping;
  if ($("#live_controls")) {
    $("#live_controls").classList.toggle("hide", !(running && st.source_mode === "live"));
  }
  const pc = $("#prog_cards");
  if (pc) {
    const items = st.progress || [];
    if (running && items.length) {
      pc.classList.remove("hide");
      pc.innerHTML = items.map(it => `
        <div style="background:rgba(15,23,42,0.8); border:1px solid var(--border); border-radius:10px; padding:10px 12px;">
          <div style="display:flex; justify-content:space-between; font-size:11.5px; font-weight:700; color:#e2e8f0; margin-bottom:6px;">
            <span>${it.stream ? `<span style="color:#818cf8;">[${esc(it.stream)}]</span> ` : ""}${esc(it.clip || "Working")}</span>
            <span style="color:var(--accent-cyan);">${esc(it.stage || "")} (${it.pct || 0}%)</span>
          </div>
          <div style="height:6px; background:rgba(255,255,255,0.08); border-radius:4px; overflow:hidden;">
            <div style="height:100%; width:${Math.min(100, Math.max(4, it.pct || 0))}%; background:linear-gradient(90deg, #06b6d4, #6366f1);"></div>
          </div>
        </div>
      `).join("");
    } else {
      pc.classList.add("hide");
      pc.innerHTML = "";
    }
  }

  const p = $("#pill");
  p.className = "status-pill " + (st.stopping ? "stop" : running ? "run" : "");
  $("#pilltxt").textContent = st.stopping ? "Finishing Final Clips..." : running ? "Clipping Live Stream" : "Engine Idle";
  
  $("#live").textContent = running 
    ? (st.status || "processing...") + " · " + (st.clips || 0) + " clips generated"
    : (st.exit_code !== null && st.exit_code !== undefined ? "Last session finished" : "");

  // Update dynamic channel filter pills in terminal header
  const bar = $("#stream_filter_bar");
  if (bar && st.active_streams && st.active_streams.length > 1) {
    bar.innerHTML = `<button class="filter-btn ${activeStreamFilter=='ALL'?'active':''}" style="padding:2px 8px; font-size:11px;" onclick="activeStreamFilter='ALL';filterConsole()">All Streams (${st.active_streams.length})</button>` +
      st.active_streams.map(s => `<button class="filter-btn ${activeStreamFilter==s?'active':''}" style="padding:2px 8px; font-size:11px;" onclick="activeStreamFilter='${s}';filterConsole()">${s}</button>`).join("");
  } else if (bar) {
    bar.innerHTML = "";
  }
}

$("#start").onclick = async () => {
  $("#msg").textContent = "";
  if ($("#source").value !== "live") {
    for (let s = 1; s <= 4; s++) {
      const u = (slotField("url", s)?.value || "").trim();
      if (!u) continue;
      const n = parseInt((slotField("top", s)?.value || "0").trim(), 10);
      if (!(n >= 1 && n <= 200)) {
        selectStudioSlot(s);
        const tp = slotField("top", s);
        if (tp) tp.focus();
        $("#msg").textContent = `Set Clips (1-200) for Link #${s} before starting.`;
        return;
      }
    }
  }
  const r = await api("/api/start", form());
  if (!r.ok) {
    $("#msg").textContent = r.error || "Could not start";
  } else {
    $("#log").textContent = "";
    since = 0;
    poll();
  }
};

$("#stop").onclick = async () => {
  await api("/api/stop", {});
  poll();
};

// Clips Management
let CLIPS = [], GONE = [], FILTER = "all", SORT = "score", ENH_LAST_MODE = "shader";
let ENH_STATUS = { running: false }, ENH_POLL_TMR = null, ENH_LAST_DONE = -1, ENH_WAS_RUNNING = false;

async function loadClips() {
  const d = await api("/api/clips");
  CLIPS = d.clips || [];
  GONE = d.deleted || [];
  $("#clipcountbadge").textContent = CLIPS.length;
  $("#tips").innerHTML = (d.tips || []).map(t => `<div style="background:rgba(99,102,241,0.1); border:1px solid rgba(99,102,241,0.3); border-radius:12px; padding:12px 18px; margin-bottom:18px; color:#cbd5e1; font-size:13.5px;">💡 ${esc(t)}</div>`).join("");
  renderClips();
}

function renderClips() {
  const kept = CLIPS.filter(c => c.decision == "keep").length;
  const todo = CLIPS.filter(c => !c.decision).length;
  const sel = $("#enh_all_mode");
  if (sel && sel.value) ENH_LAST_MODE = sel.value;
  
  $("#bar").innerHTML = `
    <div style="font-size:14px; font-weight:700; color:#fff;">${CLIPS.length} Clips</div>
    <div class="filter-group">
      <button class="filter-btn ${FILTER == 'all' ? 'active' : ''}" onclick="FILTER='all';renderClips()">All (${CLIPS.length})</button>
      <button class="filter-btn ${FILTER == 'to review' ? 'active' : ''}" onclick="FILTER='to review';renderClips()">To Review (${todo})</button>
      <button class="filter-btn ${FILTER == 'kept' ? 'active' : ''}" onclick="FILTER='kept';renderClips()">Kept (${kept})</button>
    </div>
    <select style="width:auto; padding:6px 12px; font-size:13px;" onchange="SORT=this.value;renderClips()">
      <option value="score" ${SORT == 'score' ? 'selected' : ''}>🔥 Highest Score First</option>
      <option value="new" ${SORT == 'new' ? 'selected' : ''}>⏱ Newest First</option>
    </select>
    <a href="/api/export-zip?token=${encodeURIComponent(TOKEN)}" class="btn" style="padding:7px 14px; font-size:13px; text-decoration:none; display:inline-flex; align-items:center; gap:6px; background:linear-gradient(135deg, #10b981, #059669); color:#fff; border:none; font-weight:600; border-radius:8px;" download>📦 Download All (ZIP)</a>
    <div style="display:inline-flex; align-items:center; gap:5px; background:rgba(245,158,11,0.12); border:1px solid rgba(245,158,11,0.38); border-radius:10px; padding:3px 6px;">
      <select id="enh_all_mode" onchange="ENH_LAST_MODE=this.value" style="width:auto; padding:4px 8px; font-size:12px; background:transparent; border:none; color:#fde68a; font-weight:700;">
        <option value="shader" ${ENH_LAST_MODE == 'shader' ? 'selected' : ''} style="background:#0f172a;">⚡ Neural 4K (Fast)</option>
        <option value="ai" ${ENH_LAST_MODE == 'ai' ? 'selected' : ''} style="background:#0f172a;">🧬 AI 4K Video (30fps AI)</option>
        <option value="ai_max" ${ENH_LAST_MODE == 'ai_max' ? 'selected' : ''} style="background:#0f172a;">👑 AI Max Detail (Slow)</option>
      </select>
      <button id="btn_enhance_all" type="button" class="btn" style="padding:5px 11px; font-size:12.5px; background:linear-gradient(135deg, #f59e0b, #ea580c); color:#fff; border:none; font-weight:700; border-radius:7px;" onclick="enhanceAllClips()">✨ 4K Enhance All</button>
      <button id="btn_enhance_stop" type="button" class="btn danger hide" style="padding:5px 10px; font-size:12px; border-radius:7px;" onclick="stopEnhanceBatch()">⏹ Cancel</button>
      <span id="enh_bar_msg" style="font-size:11.5px; color:#fde68a; font-weight:700;"></span>
    </div>
    <button id="btn-sync-drive" class="btn" style="padding:7px 14px; font-size:13px; display:inline-flex; align-items:center; gap:6px; background:linear-gradient(135deg, #3b82f6, #1d4ed8); color:#fff; border:none; font-weight:600; border-radius:8px;" onclick="syncToDrive()">☁️ Sync to Drive</button>
    <button id="btn-rename-clips" class="btn" style="padding:7px 12px; font-size:13px;" onclick="renameExistingClips('bar')">🏷️ Clean Rename</button>
    <button class="btn" style="padding:7px 14px; font-size:13px;" onclick="api('/api/open-folder',{})">📁 Open Folder</button>
    ${GONE.length ? `<button class="btn" style="padding:7px 14px; font-size:13px;" onclick="showGone()">Deleted (${GONE.length})</button>` : ''}
  `;

  let list = CLIPS.filter(c => FILTER == "all" || (FILTER == "kept" ? c.decision == "keep" : !c.decision));
  if (SORT == "new") {
    list = [...list].sort((a, b) => (b.time || "").localeCompare(a.time || ""));
  }
  
  $("#grid").innerHTML = list.length 
    ? list.map(card).join("") 
    : `<div class="empty">No clips matching filter. Start clipping to generate viral moments!</div>`;
  applyEnhanceOverlay(ENH_STATUS);
}

function card(c) {
  const src = (c.sources || []).map(s => `<span class="signal-chip">${esc(s)}</span>`).join("");
  const tags = (c.hashtags || []).join(" ");
  const post = [c.title, c.description, tags].filter(Boolean).join("\n\n");
  const virality = c.virality_score || Math.min(98, Math.max(50, Math.round(50 + (c.score || 1) * 12.5)));
  const hook = c.hook_strength || (5.0 + (c.score || 1) * 1.1).toFixed(1);
  const pacing = c.pacing_score || (6.0 + (c.score || 1) * 0.8).toFixed(1);
  const tier = c.retention_tier || (virality >= 90 ? "Top 5% (Viral Outlier)" : (virality >= 80 ? "Top 15% (Strong)" : "Standard"));
  const reason = c.virality_reason || c.ai_reason || "";

  let badgeGrad = "background:linear-gradient(135deg, #f59e0b, #d97706);";
  let badgeIcon = "📊";
  if (virality >= 90) {
    badgeGrad = "background:linear-gradient(135deg, #10b981, #059669);";
    badgeIcon = "🔥";
  } else if (virality >= 78) {
    badgeGrad = "background:linear-gradient(135deg, #06b6d4, #0284c7);";
    badgeIcon = "⚡";
  }

  return `
    <div class="clip-card ${c.decision == 'keep' ? 'kept' : ''}" data-clip="${esc(c.clip)}">
      <div class="video-wrap">
        <video controls preload="none" ${c.thumb ? `poster="/thumb/${encodeURIComponent(c.thumb)}"` : ""} src="/clips/${encodeURIComponent(c.video)}"></video>
        <div class="score-badge" style="${badgeGrad} color:#fff; font-weight:700; box-shadow:0 4px 12px rgba(0,0,0,0.4);">${badgeIcon} ${virality}/100</div>
        <div class="duration-badge">${Math.round(c.length_s || 0)}s</div>
        <div class="enh-slot"></div>
      </div>
      <div class="clip-content">
        <div class="clip-title">${esc(c.title || "(Untitled Moment)")} ${c.enhanced ? `<span style="background:linear-gradient(135deg,#f59e0b,#ea580c);color:#fff;font-size:10px;padding:2px 7px;border-radius:999px;vertical-align:middle;margin-left:4px;">👑 ${esc(c.enhanced)}</span>` : ""}</div>
        
        <div style="display:flex; gap:6px; flex-wrap:wrap; margin:8px 0;">
          <span style="background:rgba(56,189,248,0.12); color:#38bdf8; border:1px solid rgba(56,189,248,0.3); padding:2px 8px; border-radius:6px; font-size:11.5px; font-weight:700;">🎣 Hook: ${hook}/10</span>
          <span style="background:rgba(167,139,250,0.12); color:#a78bfa; border:1px solid rgba(167,139,250,0.3); padding:2px 8px; border-radius:6px; font-size:11.5px; font-weight:700;">⚡ Pacing: ${pacing}/10</span>
          <span style="background:rgba(52,211,153,0.12); color:#34d399; border:1px solid rgba(52,211,153,0.3); padding:2px 8px; border-radius:6px; font-size:11.5px; font-weight:700;">⏱️ ${esc(tier)}</span>
        </div>

        <div class="signal-chips">${src}</div>

        ${reason ? `
        <div style="background:rgba(99,102,241,0.08); border-left:3px solid #6366f1; border-radius:4px; padding:7px 10px; font-size:12px; color:#cbd5e1; margin:8px 0; line-height:1.4;">
          <span style="color:#818cf8; font-weight:700;">💡 Virality Insight:</span> ${esc(reason)}
        </div>` : ''}

        ${c.description ? `<div style="font-size:12px; color:var(--text-muted); line-height:1.4; margin-bottom:8px;">${esc(c.description)} ${esc(tags)}</div>` : ''}
        
        <div class="clip-actions">
          <button class="btn" style="${c.decision == 'keep' ? 'background:rgba(16,185,129,0.2); border-color:var(--success); color:#34d399;' : ''}" onclick="act('${esc(c.clip)}','keep')">
            ${c.decision == 'keep' ? '✓ Kept' : 'Keep'}
          </button>
          <button class="btn danger" onclick="act('${esc(c.clip)}','delete')">Delete</button>
          <button class="btn" style="${post ? '' : 'grid-column:span 2; '}background:rgba(6,182,212,0.14); border-color:rgba(6,182,212,0.4); color:#38bdf8; font-weight:600;" onclick="openEditor('${esc(c.clip)}')">✏️ Studio Edit</button>
          ${post ? `<button class="btn" style="background:rgba(99,102,241,0.15); border-color:rgba(99,102,241,0.4); color:#a5b4fc; font-weight:600;" onclick="navigator.clipboard.writeText(${esc(JSON.stringify(post))});this.textContent='✓ Copied!';setTimeout(()=>this.textContent='📋 Copy Post',2000)">📋 Copy Post</button>` : ''}
          <div style="grid-column:span 2; display:flex; gap:6px; align-items:center; background:rgba(245,158,11,0.10); border:1px solid rgba(245,158,11,0.38); border-radius:10px; padding:4px 6px;">
            <select class="card-enh-mode" aria-label="4K model for ${esc(c.clip)}" style="flex:1; min-width:0; padding:5px 7px; font-size:11.5px; background:transparent; border:none; color:#fde68a; font-weight:700;">
              <option value="shader" ${(c.enhance || ENH_LAST_MODE) == 'shader' ? 'selected' : ''} style="background:#0f172a;">⚡ Neural 4K (Fast)</option>
              <option value="ai" ${(c.enhance || ENH_LAST_MODE) == 'ai' ? 'selected' : ''} style="background:#0f172a;">🧬 AI 4K (30fps AI)</option>
              <option value="ai_max" ${(c.enhance || ENH_LAST_MODE) == 'ai_max' ? 'selected' : ''} style="background:#0f172a;">👑 AI Max (x4plus)</option>
            </select>
            <button class="btn" style="width:auto; flex:0 0 auto; padding:6px 11px; font-size:12px; background:linear-gradient(135deg,#f59e0b,#ea580c); color:#fff; border:none; font-weight:700; border-radius:7px;" onclick="enhanceSingleClip('${esc(c.clip)}',this)">✨ Enhance</button>
          </div>
        </div>
      </div>
    </div>
  `;
}

async function act(n, d) {
  await api("/api/decision", { clip: n, decision: d });
  loadClips();
}

function applyEnhanceOverlay(st) {
  ENH_STATUS = st || { running: false };
  const running = Boolean(ENH_STATUS.running);
  const pct = Math.max(0, Math.min(100, Number(ENH_STATUS.pct || 0)));
  const circ = 226.19;
  const dash = (circ * (1 - pct / 100)).toFixed(2);
  const curClip = ENH_STATUS.current_clip || "";

  $$("#grid .clip-card").forEach(cardEl => {
    const slot = cardEl.querySelector(".enh-slot");
    if (!slot) return;
    if (running && curClip && cardEl.dataset.clip === curClip) {
      slot.innerHTML = `
        <div class="enh-overlay">
          <div class="enh-ring-badge">4K VIDEO ${Number(ENH_STATUS.index || 1)} / ${Number(ENH_STATUS.total || 1)}</div>
          <div class="enh-ring-box">
            <div class="enh-ring-orbit"></div>
            <svg width="96" height="96" viewBox="0 0 96 96" style="transform:rotate(-90deg);">
              <circle cx="48" cy="48" r="36" fill="none" stroke="rgba(255,255,255,0.14)" stroke-width="7"></circle>
              <circle cx="48" cy="48" r="36" fill="none" stroke="#22d3ee" stroke-width="7" stroke-linecap="round"
                stroke-dasharray="${circ}" stroke-dashoffset="${dash}" style="transition:stroke-dashoffset .35s ease;"></circle>
            </svg>
            <div style="position:absolute; inset:0; display:flex; align-items:center; justify-content:center;">
              <span class="enh-ring-pct">${pct}%</span>
            </div>
          </div>
          <div class="enh-ring-detail">${esc(ENH_STATUS.detail || "Enhancing to 4K...")}</div>
        </div>
      `;
    } else {
      slot.innerHTML = "";
    }
  });

  const btnAll = $("#btn_enhance_all"), btnStop = $("#btn_enhance_stop"), msg = $("#enh_bar_msg");
  if (btnAll) {
    btnAll.disabled = running;
    btnAll.textContent = running ? `⏳ ${Number(ENH_STATUS.index || 1)}/${Number(ENH_STATUS.total || 1)} (${pct}%)` : "✨ 4K Enhance All";
  }
  if (btnStop) btnStop.classList.toggle("hide", !running);
  if (msg) {
    if (running) {
      msg.textContent = ENH_STATUS.detail || `${pct}%`;
    } else if (ENH_STATUS.summary) {
      msg.textContent = ENH_STATUS.summary;
    }
  }
}

async function pollEnhanceStatus() {
  if (ENH_POLL_TMR) { clearTimeout(ENH_POLL_TMR); ENH_POLL_TMR = null; }
  try {
    const st = await api("/api/enhance-status");
    const prevRunning = ENH_WAS_RUNNING;
    const prevDone = ENH_LAST_DONE;
    ENH_WAS_RUNNING = Boolean(st && st.running);
    const curDone = Number((st && st.completed) || 0);
    if (curDone > prevDone && prevDone >= 0) {
      await loadClips();
    } else if (prevRunning && !ENH_WAS_RUNNING) {
      await loadClips();
    }
    ENH_LAST_DONE = curDone;
    applyEnhanceOverlay(st);
    if (ENH_WAS_RUNNING) {
      ENH_POLL_TMR = setTimeout(pollEnhanceStatus, 700);
    }
  } catch (e) {
    if (ENH_WAS_RUNNING) ENH_POLL_TMR = setTimeout(pollEnhanceStatus, 1500);
  }
}

async function enhanceSingleClip(clipName, btn) {
  const cardSel = btn && btn.parentElement ? btn.parentElement.querySelector(".card-enh-mode") : null;
  const mode = (cardSel && cardSel.value) || ($("#enh_all_mode") && $("#enh_all_mode").value) || ENH_LAST_MODE || "shader";
  if (btn) { btn.disabled = true; btn.textContent = "⏳ Queued..."; }
  const res = await api("/api/enhance-batch", { clips: [clipName], mode, quality: "4k", sync_drive: true });
  if (!res || !res.ok) {
    alert((res && res.error) || "Could not start 4K enhancement.");
    if (btn) { btn.disabled = false; btn.textContent = "✨ Enhance"; }
    return;
  }
  ENH_LAST_DONE = 0; ENH_WAS_RUNNING = true;
  pollEnhanceStatus();
}

async function enhanceAllClips() {
  const targets = CLIPS.filter(c => FILTER == "all" || (FILTER == "kept" ? c.decision == "keep" : !c.decision));
  if (!targets.length) { alert("No clips in this view yet."); return; }
  const mode = ($("#enh_all_mode") && $("#enh_all_mode").value) || ENH_LAST_MODE || "shader";
  ENH_LAST_MODE = mode;
  const todo = targets.filter(c => !(c.out_height >= 3800 && c.enhance === mode));
  if (!todo.length) { alert("All clips in this view are already enhanced to this 4K mode!"); return; }
  const res = await api("/api/enhance-batch", { clips: todo.map(c => c.clip), mode, quality: "4k", sync_drive: true });
  if (!res || !res.ok) {
    alert((res && res.error) || "Could not start batch enhancement.");
    return;
  }
  ENH_LAST_DONE = 0; ENH_WAS_RUNNING = true;
  pollEnhanceStatus();
}

async function stopEnhanceBatch() {
  await api("/api/enhance-stop", {});
  pollEnhanceStatus();
}

function showGone() {
  $("#grid").innerHTML = GONE.map(g => `
    <div class="clip-card" style="opacity:0.75;">
      <div class="clip-content">
        <div class="clip-title">${esc(g.title || g.clip)}</div>
        <div style="font-size:12px; color:var(--text-dim); margin:8px 0;">${esc(g.clip)}</div>
        <button class="btn" onclick="act('${esc(g.clip)}','undo')">Restore Clip</button>
      </div>
    </div>
  `).join("");
}

// Setup Tab
async function loadKeys() {
  const k = (await api("/api/state")).keys || {};
  ["gemini", "anthropic"].forEach(n => {
    $("#s_" + n).textContent = k[n] ? "(Configured & Saved)" : "(Not Set)";
  });
}

$("#savekeys").onclick = async () => {
  const r = await api("/api/keys", {
    gemini: $("#k_gemini").value.trim(),
    anthropic: $("#k_anthropic").value.trim()
  });
  $("#kmsg").textContent = r.ok ? "Keys saved securely!" : "Error saving key format.";
  $("#k_gemini").value = "";
  $("#k_anthropic").value = "";
  loadKeys();
  setTimeout(() => $("#kmsg").textContent = "", 3000);
};

$("#clearkeys").onclick = async () => {
  await api("/api/keys", { gemini: "", anthropic: "", clear: true });
  $("#kmsg").textContent = "Keys cleared.";
  loadKeys();
  setTimeout(() => $("#kmsg").textContent = "", 3000);
};

$("#doctor").onclick = async () => {
  $("#doc").textContent = "Running diagnostic inspection...";
  $("#doc").textContent = (await api("/api/doctor")).text;
};

function setSyncPreset(type) {
  const input = $("#sync_dir");
  const infoInput = $("#info_sync_dir");
  if (!input) return;
  let base = "";
  if (type === 'gdrive') base = "G:\\My Drive\\";
  else if (type === 'onedrive') base = "C:\\Users\\vinay\\OneDrive\\";
  else if (type === 'desktop') base = "C:\\Users\\vinay\\Desktop\\";
  if (base) {
    input.value = base + "Clips";
    if (infoInput && (!infoInput.value.trim() || /\\(Clip_Info|Clips\\info)$/i.test(infoInput.value.trim()))) {
      infoInput.value = base + "Clip_Info";
    }
  }
  api("/api/settings", form());
  const msg = $("#sync_status_msg");
  if (msg) {
    msg.style.color = "var(--accent-cyan)";
    msg.textContent = `Preset set — Videos: ${input.value}${infoInput && infoInput.value ? ' | Info: ' + infoInput.value : ''}`;
  }
}

async function testDriveSync() {
  const msg = $("#sync_status_msg");
  const val = ($("#sync_dir").value || "").trim();
  const infoEl = $("#info_sync_dir");
  const infoVal = infoEl ? (infoEl.value || "").trim() : "";
  if (val.startsWith("http://") || val.startsWith("https://") || infoVal.startsWith("http://") || infoVal.startsWith("https://")) {
    if (msg) {
      msg.style.color = "var(--danger)";
      msg.innerHTML = "⚠️ You pasted a web browser link! Auto-sync needs your local folder on Windows (e.g. <code>G:\\My Drive\\Clips</code>).<br>Install <b>Google Drive for Desktop</b> to get a G:\\ drive, or click <b>Use OneDrive</b> which is already active on your PC.";
    }
    return;
  }
  if (msg) { msg.style.color = "var(--text-muted)"; msg.textContent = "Testing & syncing (MP4s separate from info)..."; }
  await api("/api/settings", form());
  const res = await api("/api/sync-drive", { sync_dir: val, info_sync_dir: infoVal });
  if (msg) {
    if (res.ok) {
      msg.style.color = "var(--success)";
      const vc = res.video_count ?? res.count ?? 0;
      const ic = res.info_count ?? 0;
      msg.textContent = `✅ Synced ${vc} MP4s → ${res.path || 'none'} | ${ic} info files → ${res.info_path || 'info subfolder'} (${res.summary || ''})`;
    } else {
      msg.style.color = "var(--danger)";
      msg.textContent = `❌ Error: ${res.error}`;
    }
  }
}

async function syncToDrive() {
  const btn = $("#btn-sync-drive");
  const orig = btn ? btn.textContent : "";
  if (btn) btn.textContent = "⏳ Syncing...";
  try {
    const res = await api("/api/sync-drive", {});
    if (res.ok) {
      const vc = res.video_count ?? res.count ?? 0;
      const ic = res.info_count ?? 0;
      alert(`✅ Synced ${vc} videos + ${ic} info files!\nCategories: ${res.summary || 'Synced'}\nVideos (MP4 only): ${res.path || 'none'}\nInfo (JPG/SRT/Text): ${res.info_path || 'none'}`);
    } else {
      alert(`⚠️ Sync failed: ${res.error}\n\nTip: Enter your Google Drive folders in the 'Setup & Scout' tab (e.g. G:\\My Drive\\Clips and G:\\My Drive\\Clip_Info).`);
    }
  } catch (e) {
    alert(`⚠️ Sync error: ${e}`);
  } finally {
    if (btn) btn.textContent = orig;
  }
}

async function renameExistingClips(source) {
  const msg = $("#sync_status_msg");
  const btn = source === "bar" ? $("#btn-rename-clips") : null;
  const orig = btn ? btn.textContent : "";
  if (btn) btn.textContent = "⏳ Renaming...";
  try {
    const res = await api("/api/rename-clips", {});
    if (res.ok) {
      const text = `✅ Renamed ${res.renamed || 0} clips to Category_NN_Streamer_Title_Date & cleaned ${res.cleaned_temps || 0} temp files.`;
      if (msg) { msg.style.color = "var(--success)"; msg.textContent = text; }
      if (source === "bar") alert(text);
      if (typeof loadClips === "function") await loadClips();
    } else {
      if (msg) { msg.style.color = "var(--danger)"; msg.textContent = `❌ Rename failed: ${res.error || 'Unknown'}`; }
      if (source === "bar") alert(`⚠️ Rename failed: ${res.error || 'Unknown'}`);
    }
  } catch (e) {
    if (source === "bar") alert(`⚠️ Rename error: ${e}`);
  } finally {
    if (btn && orig) btn.textContent = orig;
  }
}

// Live Controls (Clip Now / Mark Cut)
let MARKED_START = false;
async function sendClipNow(durSec) {
  const res = await api("/api/clip-now", { dur: durSec });
  $("#msg").style.color = res.ok ? "var(--accent-cyan)" : "#f87171";
  $("#msg").textContent = res.ok ? `⚡ Queued Clip Now (${durSec}s)` : (res.error || "Failed");
  setTimeout(() => { if ($("#msg").textContent.includes("Clip Now")) $("#msg").textContent = ""; }, 3000);
}
async function toggleMarkCut() {
  const btn = $("#btn_mark_cut");
  const action = MARKED_START ? "mark_end" : "mark_start";
  const res = await api("/api/mark-cut", { action });
  if (res.ok) {
    MARKED_START = !MARKED_START;
    if (btn) {
      btn.textContent = MARKED_START ? "🛑 Cut Marked Clip" : "📍 Mark Start";
      btn.style.background = MARKED_START ? "rgba(239,68,68,0.22)" : "rgba(245,158,11,0.14)";
      btn.style.color = MARKED_START ? "#fca5a5" : "#fbbf24";
    }
  }
}

// Channel Watchlist & Live Scout
async function loadWatchlist() {
  const r = await api("/api/watchlist");
  const box = $("#wl_list");
  if (!box) return;
  const items = r.items || [];
  box.innerHTML = items.length ? items.map(u => `
    <span style="display:inline-flex; align-items:center; gap:6px; background:rgba(99,102,241,0.12); border:1px solid rgba(99,102,241,0.3); padding:4px 10px; border-radius:20px; font-size:12px; color:#c7d2fe;">
      <span>${esc(u)}</span>
      <button type="button" style="background:none; border:none; color:#f87171; cursor:pointer; font-weight:700;" onclick="removeWatchlist('${esc(u)}')">✕</button>
    </span>
  `).join("") : `<span style="font-size:12px; color:var(--text-dim);">No saved channels yet.</span>`;
}
async function addWatchlist() {
  const u = ($("#wl_input").value || "").trim();
  if (!u) return;
  await api("/api/watchlist", { action: "add", url: u });
  $("#wl_input").value = "";
  loadWatchlist();
}
async function removeWatchlist(u) {
  await api("/api/watchlist", { action: "remove", url: u });
  loadWatchlist();
}
async function scoutWatchlist() {
  const box = $("#wl_scout");
  if (!box) return;
  box.innerHTML = `<div style="font-size:12.5px; color:var(--text-muted);">Scanning watchlist channels for latest streams/videos...</div>`;
  const r = await api("/api/scout");
  const items = r.results || [];
  box.innerHTML = items.length ? items.map(it => `
    <div style="display:flex; justify-content:space-between; align-items:center; gap:10px; background:rgba(15,23,42,0.7); border:1px solid var(--border); padding:9px 12px; border-radius:8px;">
      <div style="min-width:0;">
        <div style="font-size:12.5px; font-weight:700; color:#f8fafc; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">${esc(it.title || it.url)}</div>
        <div style="font-size:11px; color:var(--text-muted);">${esc(it.channel || "")} ${it.duration ? "· " + Math.round(it.duration/60) + " min" : ""}</div>
      </div>
      <button type="button" class="btn" style="padding:4px 10px; font-size:11.5px; white-space:nowrap;" onclick="useScoutUrl('${esc(it.url)}')">⚡ Load VOD</button>
    </div>
  `).join("") : `<div style="font-size:12px; color:var(--text-dim);">No videos found. Add YouTube @handle channels above and try again.</div>`;
}
function useScoutUrl(url) {
  tab("run");
  setSource("vod");
  $("#url").value = url;
  syncVisualControls(); renderPhone3D();
  api("/api/settings", form());
}

// Creator DNA Profiler UI
let CREATOR_DNAS = [];
function fmtViews(n) {
  n = Number(n || 0);
  if (n >= 1e6) return (n / 1e6).toFixed(1) + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(1) + "K";
  return String(n);
}
async function loadCreatorDnas() {
  const box = $("#dna_list");
  if (!box) return;
  const r = await api("/api/creator-dna");
  CREATOR_DNAS = (r && r.creators) || [];
  if (!CREATOR_DNAS.length) {
    box.innerHTML = `<div style="font-size:12.5px; color:var(--text-dim);">No Creator DNA profiles learned yet. Paste any YouTube @handle above (e.g. @MrBeastGaming) and click <b>Study Channel</b>.</div>`;
    return;
  }
  box.innerHTML = CREATOR_DNAS.map(c => {
    const d = c.dna || {};
    const trig = (d.catchphrases || []).slice(0, 8).map(t =>
      `<span style="background:rgba(34,211,238,0.12); border:1px solid rgba(34,211,238,0.3); color:#a5f3fc; padding:2px 8px; border-radius:12px; font-size:11px;">${esc(t)}</span>`
    ).join(" ");
    const fmts = (d.top_viral_formats || []).slice(0, 2).map(f => esc(f)).join(" · ");
    return `
      <div style="background:rgba(15,23,42,0.78); border:1px solid rgba(99,102,241,0.32); border-radius:12px; padding:12px 14px;">
        <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap; margin-bottom:8px;">
          <div>
            <span style="font-size:14.5px; font-weight:800; color:#f8fafc;">🧬 ${esc(c.display_name || c.creator_id)}</span>
            <span style="margin-left:8px; font-size:11px; padding:2px 8px; border-radius:10px; background:rgba(168,85,247,0.18); color:#e9d5ff;">${esc((d.ideal_profile || "highlights").toUpperCase())} · ${esc((d.ideal_layout || "crop").toUpperCase())}</span>
            <span style="margin-left:6px; font-size:11px; color:var(--text-muted);">Top: ${fmtViews(d.max_views)} · Med: ${fmtViews(d.median_views)} · ~${Number(d.best_clip_len_s || 32)}s clips</span>
          </div>
          <div style="display:flex; gap:6px;">
            <button type="button" class="btn" style="padding:4px 9px; font-size:11.5px; border-color:rgba(34,211,238,0.45); color:var(--cyan);" onclick="applyCreatorDnaToStudio('${esc(c.creator_id)}')">⚡ Use in Studio</button>
            <button type="button" class="btn" style="padding:4px 8px; font-size:11.5px;" onclick="studyCreatorDna(true, '${esc(c.channel_url || c.creator_id)}')">↻</button>
            <button type="button" class="btn" style="padding:4px 8px; font-size:11.5px; color:#f87171;" onclick="deleteCreatorDna('${esc(c.creator_id)}')">✕</button>
          </div>
        </div>
        <div style="font-size:12px; color:#cbd5e1; margin-bottom:4px;"><b>🎭 Acting:</b> ${esc(d.acting_style || "")}</div>
        <div style="font-size:12px; color:#cbd5e1; margin-bottom:4px;"><b>🗣️ Speaking:</b> ${esc(d.speaking_style || "")}</div>
        ${fmts ? `<div style="font-size:12px; color:#fde68a; margin-bottom:7px;"><b>📈 Most-Viewed Blueprint:</b> ${fmts}</div>` : ""}
        ${trig ? `<div style="display:flex; gap:5px; flex-wrap:wrap; align-items:center;"><span style="font-size:11px; color:var(--text-muted);">Triggers:</span>${trig}</div>` : ""}
      </div>
    `;
  }).join("");
}
async function studyCreatorDna(force, overrideTarget) {
  const target = (overrideTarget || ($("#dna_input") ? $("#dna_input").value : "") || "").trim();
  if (!target) { if ($("#dna_status")) $("#dna_status").textContent = "Enter a YouTube @handle, channel link, or video URL first."; return; }
  const btn = $("#btn_study_dna");
  if (btn) { btn.disabled = true; btn.textContent = "⏳ Studying channel..."; }
  if ($("#dna_status")) $("#dna_status").textContent = "Scanning top-viewed videos, Shorts & spoken transcripts via yt-dlp + Gemini...";
  try {
    const res = await api("/api/creator-dna", { action: "analyze", target, force: Boolean(force) });
    if (res && res.ok) {
      if ($("#dna_input") && !overrideTarget) $("#dna_input").value = "";
      if ($("#dna_status")) $("#dna_status").textContent = `✅ Learned Creator DNA for ${res.display_name} (${res.cached ? "cached" : res.ai_status || "analyzed"}).`;
      loadCreatorDnas();
    } else {
      if ($("#dna_status")) $("#dna_status").textContent = `❌ ${(res && res.error) || "Could not analyze channel."}`;
    }
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "🧬 Study Channel"; }
  }
}
function applyCreatorDnaToStudio(cid) {
  const c = CREATOR_DNAS.find(x => x.creator_id === cid);
  if (!c) return;
  const d = c.dna || {};
  if (slotField("streamer", ACTIVE_SLOT)) slotField("streamer", ACTIVE_SLOT).value = c.display_name || cid;
  if (d.ideal_profile) setSelectOrInput(slotField("profile", ACTIVE_SLOT), d.ideal_profile);
  if (d.ideal_layout) setSelectOrInput(slotField("layout", ACTIVE_SLOT), d.ideal_layout);
  if (d.focus) setSelectOrInput(slotField("focus", ACTIVE_SLOT), d.focus);
  syncVisualControls(); renderPhone3D(); api("/api/settings", form());
  tab("run");
  if ($("#ap_reason")) {
    $("#ap_reason").classList.remove("hide");
    $("#ap_reason").innerHTML = `<b>🧬 Loaded Creator DNA (${esc(c.display_name || cid)}) for Link ${ACTIVE_SLOT}:</b> ${esc(d.acting_style || "")} · Trigger catchphrases (${(d.catchphrases || []).slice(0, 5).map(esc).join(", ")}) armed!`;
  }
}
async function deleteCreatorDna(cid) {
  await api("/api/creator-dna", { action: "delete", creator_id: cid });
  loadCreatorDnas();
}

// Studio Edit & Re-Render Modal
let ED_CLIP = null;
function openEditor(clipName) {
  const c = CLIPS.find(x => x.clip === clipName);
  if (!c) return;
  ED_CLIP = c;
  $("#ed_name").textContent = c.clip;
  $("#ed_title").value = c.title || "";
  const s0 = Number(c.raw_start_s ?? c.rec_start_s ?? 0);
  const len = Number(c.length_s || 25);
  const e0 = Number(c.raw_end_s ?? (s0 + len));
  $("#ed_start").value = s0.toFixed(1);
  $("#ed_end").value = e0.toFixed(1);
  $("#ed_layout").value = c.layout || $("#layout").value || "crop";
  $("#ed_cam").value = c.cam || "auto";
  $("#ed_style").value = c.style || "bold";
  $("#ed_safe").value = c.safe_zone || "none";
  if ($("#ed_quality")) $("#ed_quality").value = c.quality || (c.out_height >= 3800 ? "4k" : ($("#quality").value || "2k"));
  if ($("#ed_enhance")) $("#ed_enhance").value = c.enhance || $("#enhance").value || "shader";
  $("#ed_zoom").checked = c.reaction_zoom !== false;
  $("#ed_tighten").checked = Boolean(c.tighten);
  const lines = (c.caption_lines || []).map(l => `${l.tc || "00:00:00,000 --> 00:00:02,000"} | ${l.text || ""}`);
  $("#ed_caps").value = lines.join("\n");
  $("#ed_tight_msg").textContent = "";
  $("#ed_status").textContent = "";
  scrubPreviewFrame();
  $("#edit_modal").classList.remove("hide");
}
function closeEditor() {
  $("#edit_modal").classList.add("hide");
  ED_CLIP = null;
}
function scrubPreviewFrame() {
  if (!ED_CLIP) return;
  const t = parseFloat($("#ed_start").value || "0") + 0.5;
  $("#ed_preview_img").src = `/api/preview-frame?clip=${encodeURIComponent(ED_CLIP.clip)}&t=${encodeURIComponent(t.toFixed(2))}&token=${encodeURIComponent(TOKEN)}&cb=${Date.now()}`;
}
async function previewTighten() {
  if (!ED_CLIP) return;
  $("#ed_tight_msg").textContent = "Analyzing speech silences...";
  const res = await api("/api/tighten-preview", {
    clip: ED_CLIP.clip,
    start_s: parseFloat($("#ed_start").value || "0"),
    end_s: parseFloat($("#ed_end").value || "0"),
  });
  $("#ed_tight_msg").textContent = res.ok
    ? `Estimated: ${res.orig_s}s -> ${res.new_s}s (cuts ${res.saved_s}s across ${res.cuts} jump-cuts)`
    : (res.error || "Could not analyze silence");
}
async function saveRerender() {
  if (!ED_CLIP) return;
  const btn = $("#ed_save_btn");
  btn.disabled = true;
  $("#ed_status").textContent = "Rendering with FFmpeg Studio...";
  const res = await api("/api/rerender", {
    clip: ED_CLIP.clip,
    title: $("#ed_title").value.trim(),
    start_s: parseFloat($("#ed_start").value || "0"),
    end_s: parseFloat($("#ed_end").value || "0"),
    layout: $("#ed_layout").value,
    cam: $("#ed_cam").value,
    style: $("#ed_style").value,
    safe_zone: $("#ed_safe").value,
    quality: $("#ed_quality") ? $("#ed_quality").value : ($("#quality").value || "2k"),
    enhance: $("#ed_enhance") ? $("#ed_enhance").value : ($("#enhance").value || "shader"),
    reaction_zoom: $("#ed_zoom").checked,
    tighten: $("#ed_tighten").checked,
    sync_drive: $("#ed_sync").checked,
    captions_text: $("#ed_caps").value,
  });
  btn.disabled = false;
  if (res.ok) {
    $("#ed_status").textContent = `✅ Re-rendered (${res.length_s}s)!`;
    await loadClips();
    setTimeout(closeEditor, 600);
  } else {
    $("#ed_status").textContent = `❌ ${res.error || "Re-render failed"}`;
  }
}

// Form Auto-save
F.forEach(k => {
  const el = $("#" + k);
  if (el) el.addEventListener("change", () => api("/api/settings", form()));
});

init();
</script>
</body>
</html>"""


def export_clips_zip(clip_dir: Path) -> bytes:
    """Creates a complete production ZIP archive containing clips, thumbnails, SRTs, and social captions."""
    import zipfile, io
    buf = io.BytesIO()
    clips = review.load_clips(clip_dir)
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        caption_lines = [
            "==================================================================",
            "CLIPWATCHER AI PRO STUDIO - VIRAL EXPORT BUNDLE",
            "Ready-to-Post Captions, Hook Titles & Ranked Hashtags",
            "==================================================================\n"
        ]
        for idx, c in enumerate(clips, 1):
            v_name = c.get("video") or c.get("clip")
            if not v_name:
                continue
            v_path = clip_dir / v_name
            if not v_path.exists():
                continue
            clean_title = re.sub(r'[^a-zA-Z0-9_-]', '_', c.get("title") or f"Clip_{idx}")[:40]
            arc_video_name = f"{idx:02d}_{clean_title}.mp4"
            zf.write(v_path, arc_video_name)

            stem = v_path.stem
            t_path = clip_dir / "info" / f"{stem}.jpg"
            if t_path.exists():
                zf.write(t_path, f"{idx:02d}_{clean_title}_thumb.jpg")

            srt_path = clip_dir / "info" / f"{stem}.srt"
            if srt_path.exists():
                zf.write(srt_path, f"{idx:02d}_{clean_title}.srt")

            title_txt = c.get("title") or f"Viral Moment #{idx}"
            desc_txt = c.get("description") or "Wait until the end to see what happens next! Like & Follow for more."
            tags_txt = " ".join(c.get("hashtags") or ["#shorts", "#trending", "#viral", "#fyp"])
            virality = c.get("virality_score", 85)
            hook = c.get("hook_strength", 8.5)
            pacing = c.get("pacing_score", 8.2)

            caption_lines.append(f"--- CLIP {idx:02d} [Virality Score: {virality}/100 | Hook: {hook}/10 | Pacing: {pacing}/10] ---")
            caption_lines.append(f"FILE: {arc_video_name}")
            caption_lines.append(f"TITLE: {title_txt}")
            caption_lines.append(f"CAPTION: {desc_txt}")
            caption_lines.append(f"HASHTAGS: {tags_txt}")
            if c.get("virality_reason"):
                caption_lines.append(f"INSIGHT: {c['virality_reason']}")
            caption_lines.append("\n" + "-" * 60 + "\n")

        zf.writestr("social_post_captions.txt", "\n".join(caption_lines).encode("utf-8"))
    return buf.getvalue()


# --------------------------------------------------------------------------- #
# Studio backend helpers (Watchlist, Preview Frame, Tighten, Rerender, Control)
# --------------------------------------------------------------------------- #
def load_watchlist(here: Path) -> list[str]:
    try:
        d = json.loads((here / "watchlist.json").read_text(encoding="utf-8"))
        if isinstance(d, list):
            return [str(x).strip() for x in d if str(x).strip()][:30]
    except (OSError, ValueError):
        pass
    return []


def save_watchlist(here: Path, items: list[str]) -> list[str]:
    clean = []
    for x in items:
        s = str(x).strip()
        if s and s not in clean:
            clean.append(s)
    (here / "watchlist.json").write_text(json.dumps(clean[:30], indent=2), encoding="utf-8")
    return clean[:30]


def write_studio_control(here: Path, payload: dict) -> bool:
    ctrl_dir = here / "rec" / ".controls"
    ctrl_dir.mkdir(parents=True, exist_ok=True)
    fn = ctrl_dir / f"ctrl_{int(time.time() * 1000)}_{secrets.token_hex(3)}.json"
    fn.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return True


def _resolve_source_media(here: Path, clip_dir: Path, entry: dict) -> tuple[Path | None, bool]:
    """Return (source_path, is_raw_recording). Falls back to rendered clip if raw rec was deleted."""
    rp = str(entry.get("recording_path") or "").strip()
    if rp and Path(rp).is_file():
        return Path(rp), True
    rname = str(entry.get("recording") or "").strip()
    if rname:
        cand = here / "rec" / rname
        if cand.is_file():
            return cand, True
    vname = entry.get("video") or entry.get("clip") or ""
    if vname and (clip_dir / "_originals" / vname).is_file():
        return clip_dir / "_originals" / vname, False
    if vname and (clip_dir / vname).is_file():
        return clip_dir / vname, False
    return None, False


def _parse_srt_clock(txt: str) -> float:
    txt = txt.strip().replace(",", ".")
    parts = [float(p) for p in txt.split(":")]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    return parts[0]


def _parse_edited_captions(raw_text: str, total_len: float) -> list[tuple[float, float, str]]:
    cues: list[tuple[float, float, str]] = []
    lines = [ln.strip() for ln in (raw_text or "").splitlines() if ln.strip()]
    for ln in lines:
        if "|" in ln and "-->" in ln.split("|", 1)[0]:
            tc_s, txt = ln.split("|", 1)
            a_s, _, b_s = tc_s.partition("-->")
            try:
                st = max(0.0, _parse_srt_clock(a_s))
                en = max(st + 0.2, _parse_srt_clock(b_s))
                if txt.strip():
                    cues.append((st, en, txt.strip()))
                continue
            except ValueError:
                pass
        if txt := ln.lstrip("| ").strip():
            idx = len(cues)
            step = max(1.2, total_len / max(len(lines), 1))
            cues.append((round(idx * step, 2), round(min(total_len, (idx + 1) * step), 2), txt))
    return cues


def studio_preview_frame(here: Path, clip_dir: Path, clip_name: str, t_s: float) -> bytes | None:
    clips = review.load_clips(clip_dir)
    entry = next((c for c in clips if c.get("clip") == clip_name), None)
    if not entry:
        return None
    src, is_raw = _resolve_source_media(here, clip_dir, entry)
    if not src:
        return None
    seek = max(0.0, t_s if is_raw else max(0.0, t_s - float(entry.get("raw_start_s", entry.get("rec_start_s", 0.0)))))
    r = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", f"{seek:.2f}", "-i", str(src),
         "-frames:v", "1", "-vf", "scale=640:-2", "-q:v", "4", "-f", "image2", "pipe:1"],
        capture_output=True, timeout=15,
    )
    return r.stdout if (r.returncode == 0 and len(r.stdout) > 200) else None


def studio_tighten_preview(here: Path, clip_dir: Path, body: dict) -> dict:
    import clipwatcher
    clips = review.load_clips(clip_dir)
    entry = next((c for c in clips if c.get("clip") == body.get("clip")), None)
    if not entry:
        return {"ok": False, "error": "Clip not found"}
    src, is_raw = _resolve_source_media(here, clip_dir, entry)
    if not src:
        return {"ok": False, "error": "Source video not found"}
    s0 = float(body.get("start_s", entry.get("raw_start_s", 0.0)))
    e0 = float(body.get("end_s", s0 + float(entry.get("length_s", 20.0))))
    length = max(3.0, e0 - s0)
    seek = s0 if is_raw else 0.0
    sil = clipwatcher.detect_silence_intervals(src, seek, length)
    keeps = clipwatcher.keep_intervals_from_silences(length, sil)
    new_len = round(sum(b - a0 for a0, b in keeps), 1)
    return {"ok": True, "orig_s": round(length, 1), "new_s": new_len, "saved_s": round(max(0.0, length - new_len), 1), "cuts": max(0, len(keeps) - 1)}


def studio_rerender_clip(here: Path, clip_dir: Path, body: dict, progress_cb=None, cancel_ev=None) -> dict:
    import clipwatcher
    try:
        import framing_engine
    except Exception:
        framing_engine = None
    name = review._safe_name(clip_dir, str(body.get("clip", "")))
    if not name:
        return {"ok": False, "error": "Invalid clip name"}
    entry = next((c for c in review.load_clips(clip_dir) if c.get("clip") == name), None)
    if not entry:
        return {"ok": False, "error": "Clip metadata not found"}
    src, is_raw = _resolve_source_media(here, clip_dir, entry)
    if not src:
        return {"ok": False, "error": "Raw recording file no longer exists on disk"}

    orig_s = float(entry.get("raw_start_s", entry.get("rec_start_s", 0.0)))
    start_req = max(0.0, float(body.get("start_s", orig_s)))
    end_req = max(start_req + 3.0, float(body.get("end_s", orig_s + float(entry.get("length_s", 20.0)))))
    render_start = start_req if is_raw else max(0.0, start_req - orig_s)
    render_len = max(3.0, end_req - start_req)

    layout = str(body.get("layout") or entry.get("layout") or "crop")
    if layout not in LAYOUTS and layout != "podcast-split":
        layout = "crop"
    cam = str(body.get("cam") or entry.get("cam") or "auto")
    style = str(body.get("style") or entry.get("style") or "bold")
    safe_zone = str(body.get("safe_zone") or entry.get("safe_zone") or "none")
    reaction_zoom = bool(body.get("reaction_zoom", True))
    tighten = bool(body.get("tighten", False))
    title = clipwatcher.clean_title(str(body.get("title") if body.get("title") is not None else entry.get("title", "")))

    settings = load_settings(here)
    qual_req = str(body.get("quality") or settings.get("quality") or "2k").lower()
    enh_req = str(body.get("enhance") or settings.get("enhance") or "shader").lower()
    out_h = 3840 if qual_req == "4k" else (2560 if qual_req == "2k" else (1280 if qual_req == "720p" else 1920))
    out_w = int(out_h * 9 / 16) // 2 * 2
    cat_txt = f"{entry.get('profile', '')} {entry.get('category', '')} {title} {entry.get('stream_title', '')}".lower()
    is_sports = any(w in cat_txt for w in ("cricket", "sports", "wicket", "lbw", "ipl", "t20", "odi", "football", "soccer"))

    def _step(stage: str, pct: int, detail: str) -> None:
        if progress_cb is not None:
            try:
                progress_cb(stage, pct, detail)
            except Exception:
                pass

    cues = _parse_edited_captions(str(body.get("captions_text", "")), render_len)
    tight_tmp = None
    render_src = src
    if tighten and render_len > 8.0:
        _step("analyzing", 3, "Detecting silence gaps...")
        sil = clipwatcher.detect_silence_intervals(src, render_start, render_len)
        keeps = clipwatcher.keep_intervals_from_silences(render_len, sil)
        if len(keeps) >= 2 and (render_len - sum(b - a0 for a0, b in keeps)) >= 1.5:
            tight_tmp = clip_dir / f".{Path(name).stem}_re_tight.mp4"
            ok_t, t_len = clipwatcher.build_tightened_source(src, render_start, keeps, tight_tmp)
            if ok_t and t_len >= 4.0:
                render_src, render_start, render_len = tight_tmp, 0.0, t_len
                cues, _ = clipwatcher.remap_captions_for_tighten(cues, None, keeps)
            else:
                tight_tmp.unlink(missing_ok=True)
                tight_tmp = None

    dynamic_vf = None
    pre_crop_vf = None
    split = {"safe_zone": safe_zone}
    if layout == "crop" and framing_engine is not None:
        _step("analyzing", 5, "Scanning faces & tracking camera...")
        if enh_req in ("ai", "ai_max"):
            pre_crop_vf = framing_engine.build_pre_upscale_crop_filter(
                render_src, render_start, render_len, sports_mode=is_sports,
            )
        dynamic_vf = framing_engine.build_dynamic_crop_filter(
            render_src, render_start, render_len, out_w, out_h,
            reaction_zoom=reaction_zoom, sports_mode=is_sports,
            enhance="shader" if enh_req in ("shader", "ai", "ai_max") else enh_req,
            content_hint=cat_txt,
        )
    elif layout == "podcast_cut" and framing_engine is not None:
        _step("analyzing", 5, "Detecting speakers & dialogue shifts...")
        turns = framing_engine.extract_speech_turns_from_words(cues, clip_start_s=0.0)
        if enh_req in ("ai", "ai_max"):
            pre_crop_vf = framing_engine.build_pre_upscale_podcast_cut_filter(
                render_src, render_start, render_len, speech_turns=turns,
            )
        dynamic_vf = framing_engine.build_podcast_cut_filter(
            render_src, render_start, render_len, out_w, out_h,
            reaction_zoom=reaction_zoom,
            enhance="shader" if enh_req in ("shader", "ai", "ai_max") else enh_req,
            content_hint=cat_txt,
            speech_turns=turns,
        )
    elif layout in ("split", "basecam", "half", "duo_split", "circle_cam", "podcast", "podcast-split"):
        _step("analyzing", 5, "Locking webcam & split layout...")
        info = {}
        if cam == "auto" and framing_engine is not None:
            info = framing_engine.detect_webcam_and_dual(render_src, render_start, render_len, 0.36) or {}
        cam_tuple = info.get("cam") if cam == "auto" else clipwatcher.parse_cam(cam)
        if not cam_tuple:
            cam_tuple = clipwatcher.CAM_PRESETS["mid-left"]
        split = {
            "cam": cam_tuple, "cam2": (info.get("cam2") if cam == "auto" else None), "share": 0.36, "game_x": 0.5, "safe_zone": safe_zone,
            "speaker1": info.get("speaker1", 0.25), "speaker2": info.get("speaker2", 0.75),
            "is_duo_cam": bool(info.get("is_duo_cam", False)),
        }

    _step("shader", 8, "Launching 4K GPU pipeline...")

    stem = Path(name).stem
    ass_path = clip_dir / f".{stem}_edit.ass"
    if title or cues or settings.get("watermark"):
        ass_path.write_text(clipwatcher.make_ass(
            cues, title, layout, out_h, 0.36, render_len, layout == "split", None, style,
            hook_banner=True, language=entry.get("language", ""), safe_zone=safe_zone,
            watermark=settings.get("watermark", ""),
            two_tone_speakers=layout in ("podcast", "podcast-split", "podcast_cut", "duo_split"),
        ), encoding="utf-8")
    else:
        ass_path = None

    tmp_out = clip_dir / f".{stem}_rerender.mp4"
    ok, err = clipwatcher.cut_vertical(
        render_src, render_start, render_len, tmp_out, layout, out_h, 14 if out_h >= 2560 else 16, "fast",
        split, ass_path, 0, True, dynamic_vf=dynamic_vf, safe_zone=safe_zone,
        enhance=enh_req, content_hint=cat_txt, pre_crop_vf=pre_crop_vf,
        progress_cb=progress_cb, cancel_ev=cancel_ev,
    )
    if ass_path is not None:
        ass_path.unlink(missing_ok=True)
    if tight_tmp is not None:
        tight_tmp.unlink(missing_ok=True)
    if not ok or not tmp_out.exists():
        tmp_out.unlink(missing_ok=True)
        return {"ok": False, "error": err or "FFmpeg re-render failed"}

    dst = clip_dir / name
    # Preserve the untouched original file in clips/_originals/ before first re-render overwrite
    orig_dir = clip_dir / "_originals"
    if dst.exists() and not (orig_dir / dst.name).exists():
        orig_dir.mkdir(exist_ok=True)
        shutil.copy2(str(dst), str(orig_dir / dst.name))
        for ext_info in (".meta.json", ".srt", ".jpg"):
            cand_inf = clip_dir / "info" / f"{stem}{ext_info}"
            if cand_inf.exists() and not (orig_dir / cand_inf.name).exists():
                shutil.copy2(str(cand_inf), str(orig_dir / cand_inf.name))
    shutil.move(str(tmp_out), str(dst))
    (clip_dir / f"{stem}_final.mp4").unlink(missing_ok=True)

    info_d = clip_dir / "info"
    info_d.mkdir(exist_ok=True)
    clipwatcher.run_ffmpeg([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{min(1.0, render_len * 0.2):.2f}",
        "-i", str(dst), "-frames:v", "1", "-q:v", "3", str(info_d / f"{stem}.jpg"),
    ])
    if cues:
        clipwatcher.write_srt(cues, info_d / f"{stem}.srt")

    cap_meta = [{"tc": f"{clipwatcher.srt_time(s0)} --> {clipwatcher.srt_time(e0)}", "text": tx} for s0, e0, tx in cues]
    review.update_clip_meta(clip_dir, name, {
        "title": title, "layout": layout, "cam": cam, "style": style,
        "safe_zone": safe_zone, "reaction_zoom": reaction_zoom, "tighten": tighten,
        "quality": qual_req, "enhance": enh_req, "out_height": out_h,
        "enhanced": ("4K AI" if enh_req in ("ai", "ai_max") and out_h >= 3800 else ("4K Neural" if out_h >= 3800 else ("2K AI" if enh_req in ("ai", "ai_max") else ""))),
        "raw_start_s": round(start_req, 2), "raw_end_s": round(end_req, 2),
        "length_s": round(render_len, 2), "caption_lines": cap_meta,
    })

    if body.get("sync_drive") and (settings.get("sync_dir") or settings.get("info_sync_dir")):
        _step("sync", 99, "Syncing clip to Drive...")
        sd_val = (settings.get("sync_dir") or "").strip()
        isd_val = (settings.get("info_sync_dir") or "").strip()
        ns = types.SimpleNamespace(
            sync_dir=Path(sd_val) if sd_val else None,
            info_sync_dir=Path(isd_val) if isd_val else None,
            category=entry.get("category") or "auto",
            profile=entry.get("profile") or "",
            channel=entry.get("channel") or "",
        )
        t_sync = threading.Thread(
            target=clipwatcher.sync_clip_to_drive,
            args=(ns, dst, stem, entry.get("category") or ""),
            daemon=True,
        )
        t_sync.start()
        t_sync.join(timeout=25.0)

    return {"ok": True, "length_s": round(render_len, 2), "out_height": out_h}


def studio_enhance_clip(here: Path, clip_dir: Path, body: dict, progress_cb=None, cancel_ev=None) -> dict:
    """One-click AI Super-Resolution (Real-ESRGAN NCNN 4K/2K or Neural Shader) upgrade on an existing clip."""
    import enhancer_engine
    name = review._safe_name(clip_dir, str(body.get("clip", "")))
    if not name:
        return {"ok": False, "error": "Invalid clip name"}
    entry = next((c for c in review.load_clips(clip_dir) if c.get("clip") == name), None)
    if not entry:
        return {"ok": False, "error": "Clip metadata not found"}

    mode = str(body.get("mode") or "shader").lower()
    qual = str(body.get("quality") or "4k").lower()
    if mode in ("ai", "ai_max") and not enhancer_engine.realesrgan_available():
        enhancer_engine.ensure_enhancer_assets(include_realesrgan=True)
    if mode in ("ai", "ai_max") and not enhancer_engine.realesrgan_available():
        mode = "shader"

    cap_txt = "\n".join(f"{l.get('tc', '')} | {l.get('text', '')}" for l in (entry.get("caption_lines") or []))
    return studio_rerender_clip(here, clip_dir, {
        "clip": name,
        "quality": qual,
        "enhance": mode,
        "captions_text": cap_txt,
        "sync_drive": body.get("sync_drive", True),
    }, progress_cb=progress_cb, cancel_ev=cancel_ev)


_ENH_LOCK = threading.Lock()
_ENH_CANCEL = threading.Event()
_ENH_JOB: dict = {
    "running": False, "total": 0, "index": 0, "completed": 0, "failed": 0,
    "current_clip": "", "stage": "idle", "pct": 0, "detail": "", "summary": "",
}


def _set_keep_awake(active: bool) -> None:
    """Prevent Windows Modern Standby/idle sleep from freezing long enhance batches."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        flags = 0x80000003 if active else 0x80000000  # ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_AWAYMODE_REQUIRED
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
    except Exception:
        pass


def _cleanup_enhance_temps(clip_dir: Path) -> None:
    """Remove leftover interrupted hidden temp files so retries always start clean."""
    for pat in (".*_rerender.mp4", ".*_edit.ass", ".*_re_tight.mp4"):
        for tf in clip_dir.glob(pat):
            try:
                tf.unlink()
            except OSError:
                pass


def get_enhance_status() -> dict:
    with _ENH_LOCK:
        return dict(_ENH_JOB)


def stop_enhance_batch() -> dict:
    _ENH_CANCEL.set()
    with _ENH_LOCK:
        if _ENH_JOB["running"]:
            _ENH_JOB["detail"] = "Stopping after current frame..."
    return {"ok": True}


def start_enhance_batch(here: Path, clip_dir: Path, body: dict) -> dict:
    with _ENH_LOCK:
        if _ENH_JOB["running"]:
            return {"ok": False, "error": "4K enhancement is already running."}
        mode = str(body.get("mode") or "shader").lower()
        qual = str(body.get("quality") or "4k").lower()
        sync_drv = bool(body.get("sync_drive", True))
        req_clips = body.get("clips")
        if isinstance(req_clips, list) and req_clips:
            targets = [str(x) for x in req_clips if str(x).strip()]
        else:
            targets = [c.get("clip", "") for c in review.load_clips(clip_dir) if c.get("clip")]
        if not targets:
            return {"ok": False, "error": "No clips to enhance."}
        _cleanup_enhance_temps(clip_dir)
        _ENH_CANCEL.clear()
        _ENH_JOB.update({
            "running": True, "total": len(targets), "index": 1, "completed": 0, "failed": 0,
            "current_clip": targets[0], "stage": "starting", "pct": 2,
            "detail": f"Starting {mode.upper()} 4K...", "summary": "",
        })

    def _worker():
        done = 0
        failed = 0
        _set_keep_awake(True)
        try:
            for idx, cname in enumerate(targets, 1):
                if _ENH_CANCEL.is_set():
                    break
                with _ENH_LOCK:
                    _ENH_JOB.update({
                        "index": idx, "current_clip": cname,
                        "stage": "starting", "pct": 2,
                        "detail": f"Preparing clip {idx} / {len(targets)}...",
                    })

                def _cb(stage: str, pct: int, detail: str) -> None:
                    with _ENH_LOCK:
                        _ENH_JOB["stage"] = stage
                        _ENH_JOB["pct"] = max(int(_ENH_JOB.get("pct") or 0), max(0, min(100, int(pct))))
                        _ENH_JOB["detail"] = detail

                try:
                    res = studio_enhance_clip(
                        here, clip_dir,
                        {"clip": cname, "mode": mode, "quality": qual, "sync_drive": sync_drv},
                        progress_cb=_cb, cancel_ev=_ENH_CANCEL,
                    )
                    if res.get("ok"):
                        done += 1
                    else:
                        failed += 1
                except Exception as exc:
                    failed += 1
                    with _ENH_LOCK:
                        _ENH_JOB["detail"] = f"Error on {cname}: {str(exc)[:80]}"
                with _ENH_LOCK:
                    _ENH_JOB["completed"] = done
                    _ENH_JOB["failed"] = failed
        finally:
            _set_keep_awake(False)
            _cleanup_enhance_temps(clip_dir)
            cancelled = _ENH_CANCEL.is_set()
            msg = f"⏹ Cancelled ({done}/{len(targets)} done)" if cancelled else (
                f"✅ 4K Complete: {done} upgraded" + (f", {failed} failed" if failed else "")
            )
            with _ENH_LOCK:
                _ENH_JOB.update({
                    "running": False, "current_clip": "", "stage": "cancelled" if cancelled else "done",
                    "pct": 100 if not cancelled else _ENH_JOB.get("pct", 0),
                    "detail": msg, "summary": msg, "completed": done, "failed": failed,
                })

    threading.Thread(target=_worker, daemon=True).start()
    return {"ok": True, "total": len(targets), "mode": mode}


def inspect_target_plan(here: Path, url: str, src_m: str = "vod") -> dict:
    """Inspect one link or file with AI Auto-Director + Creator DNA lookup."""
    try:
        import viral_engine
        u = str(url or "").strip()
        if not u:
            return {"ok": False, "error": "Provide a link or file path first."}
        vpath = Path(u.strip('"').strip("'")).expanduser() if src_m == "file" else None
        env_m = read_env(here)
        gem = env_m.get("GEMINI_API_KEY") or env_m.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY") or ""
        plan = viral_engine.auto_direct_video(video_path=vpath, url="" if src_m == "file" else u, api_key=gem)
        if not plan.get("creator_dna"):
            try:
                import creator_dna
                hit = creator_dna.lookup_creator_dna(plan.get("creator_id") or plan.get("channel_url") or u)
                if hit and isinstance(hit.get("dna"), dict):
                    d = hit["dna"]
                    plan["creator_dna"] = {
                        "acting_style": d.get("acting_style", ""),
                        "speaking_style": d.get("speaking_style", ""),
                        "catchphrases": (d.get("catchphrases") or [])[:6],
                        "top_viral_formats": (d.get("top_viral_formats") or [])[:3],
                        "best_clip_len_s": d.get("best_clip_len_s", 32),
                    }
                    if not plan.get("creator_name") and hit.get("display_name"):
                        plan["creator_name"] = hit["display_name"]
            except Exception:
                pass
        plan.pop("cam_info", None)
        return {"ok": True, "plan": plan}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# --------------------------------------------------------------------------- #
# server
# --------------------------------------------------------------------------- #
def make_handler(here: Path, clip_dir: Path, token: str, runner: Runner):
    class H(BaseHTTPRequestHandler):
        server_version = "ClipWatcherUI"

        def log_message(self, *a):
            pass

        def _json(self, obj, code=200):
            data = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _host_ok(self) -> bool:
            return self.headers.get("Host", "").split(":")[0] in ("127.0.0.1", "localhost")

        def _ok(self) -> bool:
            u = urlparse(self.path)
            q_tok = parse_qs(u.query).get("token", [""])[0]
            return self._host_ok() and (self.headers.get("X-Token") == token or q_tok == token)

        def do_GET(self):
            u = urlparse(self.path)
            path = unquote(u.path)
            if not self._host_ok():
                return self._json({"error": "bad host"}, 403)
            if path == "/":
                data = PAGE.replace("__TOKEN__", token).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if path.startswith("/clips/"):
                return self._file(path[len("/clips/"):])
            if path.startswith("/thumb/"):
                return self._file(path[len("/thumb/"):], thumb=True)
            if not self._ok():
                return self._json({"error": "forbidden"}, 403)
            if path == "/api/export-zip":
                zip_data = export_clips_zip(clip_dir)
                date_str = datetime.now().strftime("%Y%m%d_%H%M%S")
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", f'attachment; filename="clipwatcher_viral_clips_{date_str}.zip"')
                self.send_header("Content-Length", str(len(zip_data)))
                self.end_headers()
                self.wfile.write(zip_data)
                return
            if path == "/api/state":
                return self._json({"settings": load_settings(here), "keys": key_state(here), **runner.state()})
            if path == "/api/log":
                try:
                    since = int(parse_qs(u.query).get("since", ["0"])[0])
                except ValueError:
                    since = 0
                d = runner.log_since(since)
                d["state"] = runner.state()
                return self._json(d)
            if path == "/api/clips":
                return self._json({"clips": review.load_clips(clip_dir), "deleted": review.deleted_clips(clip_dir),
                                   "tips": review.advice(review.stats(clip_dir))})
            if path == "/api/doctor":
                return self._json({"text": run_doctor(here)})
            if path == "/api/watchlist":
                return self._json({"items": load_watchlist(here)})
            if path == "/api/enhance-status":
                return self._json(get_enhance_status())
            if path == "/api/creator-dna":
                try:
                    import creator_dna
                    return self._json({"ok": True, "creators": creator_dna.list_creator_dnas()})
                except Exception as e:
                    return self._json({"ok": False, "creators": [], "error": str(e)})
            if path == "/api/scout":
                try:
                    import hype_signals
                    res = []
                    for wu in load_watchlist(here)[:8]:
                        res.extend(hype_signals.fetch_channel_latest(wu, max_items=3))
                    return self._json({"ok": True, "results": res})
                except Exception as e:
                    return self._json({"ok": False, "results": [], "error": str(e)})
            if path == "/api/preview-frame":
                q = parse_qs(u.query)
                cname = q.get("clip", [""])[0]
                t_val = float(q.get("t", ["0"])[0] or 0)
                jpg = studio_preview_frame(here, clip_dir, cname, t_val)
                if not jpg:
                    return self._json({"error": "no frame"}, 404)
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(jpg)))
                self.end_headers()
                self.wfile.write(jpg)
                return
            self._json({"error": "not found"}, 404)

        def _file(self, name: str, thumb: bool = False):
            ext = ".jpg" if thumb else ".mp4"
            base_dir = clip_dir / "info" if thumb else clip_dir
            if name != Path(name).name or not name.endswith(ext) or not (base_dir / name).is_file():
                return self._json({"error": "not found"}, 404)
            f = base_dir / name
            size = f.stat().st_size
            start, end, code = 0, size - 1, 200
            m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else size - 1
                else:
                    start = max(0, size - int(m.group(2)))
                end = min(end, size - 1)
                if start > end:
                    self.send_response(416)
                    self.end_headers()
                    return
                code = 206
            self.send_response(code)
            self.send_header("Content-Type", mimetypes.guess_type(name)[0] or "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if code == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            try:
                with open(f, "rb") as fh:
                    fh.seek(start)
                    left = end - start + 1
                    while left > 0:
                        buf = fh.read(min(65536, left))
                        if not buf:
                            break
                        self.wfile.write(buf)
                        left -= len(buf)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_POST(self):
            if not self._ok():
                return self._json({"error": "forbidden"}, 403)
            path = urlparse(self.path).path
            try:
                n = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(min(n, 250000)).decode() or "{}")
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return self._json({"error": "bad request"}, 400)
            if path == "/api/start":
                jobs, err = build_jobs(body, here)
                if not jobs:
                    return self._json({"ok": False, "error": err})
                save_settings(here, body)
                runner.source_mode = str(body.get("source") or "live")
                ok, err = runner.start_multi(jobs)
                return self._json({"ok": ok, "error": err})
            if path == "/api/auto-configure":
                res = inspect_target_plan(here, str(body.get("url") or ""), str(body.get("source") or "vod"))
                return self._json(res)
            if path == "/api/auto-configure-batch":
                from concurrent.futures import ThreadPoolExecutor
                raw_targets = body.get("targets") if isinstance(body.get("targets"), list) else []
                default_src = str(body.get("source") or "vod")
                clean_targets = []
                for item in raw_targets[:4]:
                    if not isinstance(item, dict):
                        continue
                    try:
                        slot_n = int(item.get("slot") or 1)
                    except (TypeError, ValueError):
                        slot_n = 1
                    u_str = str(item.get("url") or "").strip()
                    src_i = str(item.get("source") or default_src)
                    if u_str and 1 <= slot_n <= 4:
                        clean_targets.append((slot_n, u_str, src_i))
                if not clean_targets:
                    return self._json({"ok": False, "error": "Paste at least one link or file path first.", "results": []})

                def _inspect_one(item):
                    slot_n, u_str, src_i = item
                    r = inspect_target_plan(here, u_str, src_i)
                    return {"slot": slot_n, "url": u_str, **r}

                with ThreadPoolExecutor(max_workers=min(4, len(clean_targets))) as pool:
                    results = list(pool.map(_inspect_one, clean_targets))
                return self._json({"ok": True, "results": results})
            if path == "/api/creator-dna":
                try:
                    import creator_dna
                    act = str(body.get("action") or "analyze")
                    if act == "delete":
                        cid = str(body.get("creator_id") or "").strip()
                        ok = creator_dna.delete_creator_dna(cid)
                        return self._json({"ok": ok, "creators": creator_dna.list_creator_dnas()})
                    target = str(body.get("target") or body.get("url") or "").strip()
                    if not target:
                        return self._json({"ok": False, "error": "Provide a YouTube @handle, channel link, or video URL."})
                    env_m = read_env(here)
                    gem = env_m.get("GEMINI_API_KEY") or env_m.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY") or ""
                    res = creator_dna.analyze_creator_dna(
                        target,
                        creator_hint=str(body.get("hint") or "").strip(),
                        api_key=gem,
                        force=bool(body.get("force")),
                    )
                    res["creators"] = creator_dna.list_creator_dnas()
                    return self._json(res)
                except Exception as e:
                    return self._json({"ok": False, "error": str(e)})
            if path == "/api/clip-now":
                dur_req = float(body.get("dur") or 45.0)
                return self._json({"ok": write_studio_control(here, {"action": "clip_now", "dur": dur_req, "target": "all"})})
            if path == "/api/mark-cut":
                act = str(body.get("action") or "mark_start")
                if act not in ("mark_start", "mark_end"):
                    return self._json({"ok": False, "error": "bad action"}, 400)
                return self._json({"ok": write_studio_control(here, {"action": act, "target": "all"})})
            if path == "/api/watchlist":
                items = load_watchlist(here)
                u_val = str(body.get("url") or "").strip()
                act = str(body.get("action") or "add")
                if act == "add" and u_val:
                    items = save_watchlist(here, items + [u_val])
                elif act == "remove" and u_val:
                    items = save_watchlist(here, [x for x in items if x != u_val])
                return self._json({"ok": True, "items": items})
            if path == "/api/tighten-preview":
                return self._json(studio_tighten_preview(here, clip_dir, body))
            if path == "/api/rerender":
                return self._json(studio_rerender_clip(here, clip_dir, body))
            if path == "/api/enhance-clip":
                return self._json(studio_enhance_clip(here, clip_dir, body))
            if path == "/api/enhance-batch":
                return self._json(start_enhance_batch(here, clip_dir, body))
            if path == "/api/enhance-stop":
                return self._json(stop_enhance_batch())
            if path == "/api/stop":
                runner.stop()
                return self._json({"ok": True})
            if path == "/api/settings":
                save_settings(here, body)
                return self._json({"ok": True})
            if path == "/api/keys":
                ok = True
                for name in KEY_NAMES:
                    val = str(body.get(name, ""))
                    if val or body.get("clear"):
                        ok = save_key(here, name, val) and ok
                return self._json({"ok": ok})
            if path == "/api/decision":
                ok = review.decide(clip_dir, str(body.get("clip", "")), str(body.get("decision", "")))
                return self._json({"ok": ok}, 200 if ok else 400)
            if path == "/api/rename-clips":
                return self._json(review.rename_existing_clips(clip_dir))
            if path == "/api/sync-drive":
                cur_cfg = load_settings(here)
                sync_target = str(body.get("sync_dir") if "sync_dir" in body else cur_cfg.get("sync_dir", "") or "").strip()
                info_target = str(body.get("info_sync_dir") if "info_sync_dir" in body else cur_cfg.get("info_sync_dir", "") or "").strip()
                if not sync_target and not info_target:
                    return self._json({"ok": False, "error": "No cloud sync folder configured in Setup tab."})
                for cand_url in (sync_target, info_target):
                    if cand_url.startswith("http://") or cand_url.startswith("https://"):
                        return self._json({
                            "ok": False,
                            "error": "You entered a web browser link! Google Drive auto-sync requires the local folder path on your computer (e.g. 'G:\\My Drive\\Clips'). Install Google Drive for Desktop to get a G:\\ drive, or click 'Use OneDrive' which is already active."
                        })
                try:
                    sync_p = Path(sync_target) if sync_target else None
                    info_p = Path(info_target) if info_target else None
                    if sync_p:
                        sync_p.mkdir(parents=True, exist_ok=True)
                    if info_p:
                        info_p.mkdir(parents=True, exist_ok=True)

                    def _resolve_cat_dir(root_p: Path, sub_name: str) -> Path:
                        chosen = sub_name
                        if chosen and root_p.exists():
                            for sf in root_p.iterdir():
                                if sf.is_dir() and sf.name.lower() == chosen.lower():
                                    chosen = sf.name
                                    break
                        out_d = root_p / chosen if chosen else root_p
                        out_d.mkdir(parents=True, exist_ok=True)
                        return out_d

                    clips = review.load_clips(clip_dir)
                    video_count = 0
                    info_count = 0
                    cat_counts = collections.defaultdict(int)

                    def get_clip_cat(c: dict) -> str:
                        cat = (c.get("category") or "").strip().lower()
                        if cat and cat != "auto":
                            return cat
                        prof = (c.get("profile") or "").strip().lower()
                        text = f"{c.get('title','')} {c.get('description','')} {c.get('clip','')} {c.get('channel','')} {c.get('stream_title','')}".lower()
                        if prof == "cricket" or any(w in text for w in ("cricket", "wicket", "six", "ipl", "t20", "bowled", "catch")):
                            return "cricket"
                        if prof == "gaming" or any(w in text for w in ("game", "gaming", "valorant", "minecraft", "gta", "speed", "streamer")):
                            return "gaming"
                        if prof == "movies" or any(w in text for w in ("movie", "film", "cinema", "scene", "trailer", "dialogue", "actor", "hero")):
                            return "movies"
                        return prof if prof in ("cricket", "gaming", "movies") else ""

                    for c in clips:
                        vname = c.get("video") or c.get("clip")
                        if not vname or Path(vname).name.startswith("."):
                            continue
                        src_vid = clip_dir / vname
                        if not src_vid.exists():
                            continue
                        cat = get_clip_cat(c)
                        dest_d = _resolve_cat_dir(sync_p, cat) if sync_p else None
                        if dest_d is not None:
                            shutil.copy2(str(src_vid), str(dest_d / src_vid.name))
                            video_count += 1
                            if cat:
                                cat_counts[cat] += 1

                        if info_p is not None:
                            info_dest = _resolve_cat_dir(info_p, cat)
                        elif dest_d is not None:
                            info_dest = dest_d / "info"
                            info_dest.mkdir(parents=True, exist_ok=True)
                        else:
                            info_dest = None

                        if info_dest is not None:
                            stem = Path(vname).stem
                            for cand_list in (
                                (clip_dir / "info" / f"{stem}.jpg", clip_dir / ".info" / f"{stem}.jpg", clip_dir / f"{stem}.jpg"),
                                (clip_dir / "info" / f"{stem}.srt", clip_dir / ".info" / f"{stem}.srt", clip_dir / f"{stem}.srt"),
                                (clip_dir / "info" / f"{stem}_post.txt", clip_dir / ".info" / f"{stem}_post.txt", clip_dir / f"{stem}_post.txt"),
                            ):
                                for cand in cand_list:
                                    if cand.exists():
                                        shutil.copy2(str(cand), str(info_dest / cand.name))
                                        info_count += 1
                                        break

                    if not clips:
                        fallback_info = info_p if info_p else ((sync_p / "info") if sync_p else None)
                        for f in clip_dir.glob("*"):
                            if not f.is_file() or f.name.startswith("."):
                                continue
                            suf = f.suffix.lower()
                            if suf == ".mp4" and sync_p:
                                shutil.copy2(str(f), str(sync_p / f.name))
                                video_count += 1
                            elif suf in (".jpg", ".srt", ".txt", ".json") and fallback_info:
                                fallback_info.mkdir(parents=True, exist_ok=True)
                                shutil.copy2(str(f), str(fallback_info / f.name))
                                info_count += 1

                    summary = ", ".join(f"{k}: {v} reels" for k, v in cat_counts.items()) if cat_counts else f"{video_count} videos, {info_count} info"
                    out_info_path = str(info_p) if info_p else (str(sync_p / "info") if sync_p else "")
                    return self._json({
                        "ok": True,
                        "count": video_count + info_count,
                        "video_count": video_count,
                        "info_count": info_count,
                        "summary": summary,
                        "path": str(sync_p) if sync_p else "",
                        "info_path": out_info_path,
                    })
                except Exception as e:
                    return self._json({"ok": False, "error": str(e)})
            if path == "/api/open-folder":
                return self._json({"ok": open_folder(clip_dir)})
            self._json({"error": "not found"}, 404)

    return H


def serve(here: Path, clip_dir: Path, port: int = 8765, tab: str = "run", open_browser: bool = True) -> int:
    here, clip_dir = Path(here), Path(clip_dir)
    clip_dir.mkdir(exist_ok=True)
    token = secrets.token_urlsafe(16)
    runner = Runner(here)
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(here, clip_dir, token, runner))
    except OSError as e:
        print(f"can't start on port {port}: {e}. Try --port 8800")
        return 1
    url = f"http://127.0.0.1:{port}/#{tab}"
    print(f"Clip Watcher is open at {url}   (Ctrl-C here to quit)")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    if runner.running:
        print("stopping the run (finishing pending clips)...")
        runner.stop()
        for _ in range(180):
            if not runner.running:
                break
            time.sleep(1)
    return 0
