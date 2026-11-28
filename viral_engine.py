"""
viral_engine.py - Professional AI Video-First Clipping Engine
Turns long pre-recorded videos into viral 9:16 vertical clips with:
  1. Semantic Storyline & Hook Scoring (Whisper + Gemini 1.5/2.0 Flash)
  2. Word-by-word Animated Karaoke Subtitles (TikTok / Reels style)
  3. Dynamic Virtual Cameraman (Face-tracking 9:16 auto-framing)
  4. GPU-Accelerated Video Rendering (NVENC / QSV / AMF / libx264)
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


# --------------------------------------------------------------------------- #
# 1. GPU Acceleration & Hardware Encoder Detection
# --------------------------------------------------------------------------- #
_CACHED_ENCODER = None


def detect_gpu_encoder() -> tuple[str, list[str]]:
    """
    Detects hardware-accelerated H.264 encoders:
      - NVIDIA: h264_nvenc
      - Intel:  h264_qsv
      - AMD:    h264_amf
      - CPU:    libx264 (fallback)
    Returns: (encoder_name, extra_ffmpeg_args)
    """
    global _CACHED_ENCODER
    if _CACHED_ENCODER is not None:
        return _CACHED_ENCODER

    try:
        r = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            capture_output=True, text=True, timeout=5
        )
        out = r.stdout.lower()
        if "h264_nvenc" in out:
            # Test if NVENC actually initialises on this hardware
            test = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                 "-i", "color=c=black:s=64x64", "-frames:v", "1", "-c:v", "h264_nvenc", "-f", "null", "-"],
                capture_output=True, timeout=5
            )
            if test.returncode == 0:
                _CACHED_ENCODER = ("h264_nvenc", ["-preset", "p4", "-cq", "16", "-b:v", "18M", "-maxrate", "30M", "-bufsize", "40M"])
                return _CACHED_ENCODER

        if "h264_qsv" in out:
            test = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                 "-i", "color=c=black:s=64x64", "-frames:v", "1", "-c:v", "h264_qsv", "-f", "null", "-"],
                capture_output=True, timeout=5
            )
            if test.returncode == 0:
                _CACHED_ENCODER = ("h264_qsv", ["-preset", "veryfast", "-global_quality", "16", "-b:v", "18M", "-maxrate", "30M"])
                return _CACHED_ENCODER

        if "h264_amf" in out:
            test = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                 "-i", "color=c=black:s=64x64", "-frames:v", "1", "-c:v", "h264_amf", "-f", "null", "-"],
                capture_output=True, timeout=5
            )
            if test.returncode == 0:
                _CACHED_ENCODER = ("h264_amf", ["-quality", "quality", "-rc", "cbr", "-b:v", "18M", "-maxrate", "30M"])
                return _CACHED_ENCODER
    except Exception:
        pass

    _CACHED_ENCODER = ("libx264", ["-preset", "medium", "-crf", "16"])
    return _CACHED_ENCODER


def encoder_args_for_height(target_h: int = 1920) -> tuple[str, list[str]]:
    """Return GPU encoder + high-bitrate args scaled appropriately for 1080p, 2K, or 4K."""
    enc, args = detect_gpu_encoder()
    if target_h < 2500:
        return enc, args
    if target_h >= 3800:
        if enc == "h264_qsv":
            return enc, ["-preset", "veryfast", "-global_quality", "13", "-b:v", "30M", "-maxrate", "48M", "-bufsize", "64M"]
        if enc == "h264_nvenc":
            return enc, ["-preset", "p4", "-cq", "13", "-b:v", "30M", "-maxrate", "48M", "-bufsize", "64M"]
        if enc == "h264_amf":
            return enc, ["-quality", "quality", "-rc", "cbr", "-b:v", "30M", "-maxrate", "48M"]
        return enc, ["-preset", "medium", "-crf", "14"]
    if enc == "h264_qsv":
        return enc, ["-preset", "veryfast", "-global_quality", "14", "-b:v", "22M", "-maxrate", "34M", "-bufsize", "48M"]
    if enc == "h264_nvenc":
        return enc, ["-preset", "p4", "-cq", "14", "-b:v", "22M", "-maxrate", "34M", "-bufsize", "48M"]
    return enc, args


# --------------------------------------------------------------------------- #
# 2. Modern Word-Level Animated Karaoke Subtitles
# --------------------------------------------------------------------------- #
INDIC_CJK_FONTS = {
    "hi": "Nirmala UI", "mr": "Nirmala UI", "ne": "Nirmala UI", "sa": "Nirmala UI",
    "ta": "Nirmala UI", "te": "Nirmala UI", "bn": "Nirmala UI", "kn": "Nirmala UI",
    "ml": "Nirmala UI", "gu": "Nirmala UI", "pa": "Nirmala UI", "or": "Nirmala UI",
    "ja": "Yu Gothic UI", "ko": "Malgun Gothic", "zh": "Microsoft YaHei", "yue": "Microsoft YaHei",
    "ar": "Segoe UI", "ur": "Segoe UI",
}


def script_font_for_text(text: str, language: str = "", default: str = "Montserrat") -> str:
    """Choose a Windows system font capable of rendering Indic, CJK, or Latin scripts."""
    lang = (language or "").split("-")[0].strip().lower()
    if lang in INDIC_CJK_FONTS:
        return INDIC_CJK_FONTS[lang]
    if text:
        if any("\u0900" <= ch <= "\u0dff" for ch in text):
            return "Nirmala UI"
        if any("\u3040" <= ch <= "\u30ff" for ch in text):
            return "Yu Gothic UI"
        if any("\uac00" <= ch <= "\ud7af" for ch in text):
            return "Malgun Gothic"
        if any("\u4e00" <= ch <= "\u9fff" for ch in text):
            return "Microsoft YaHei"
    return default


def _build_ass_header(font_name: str, cap_margin: int = 460, title_margin: int = 160) -> str:
    return (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: ViralActive,{font_name},72,&H0000FFFF,&H00FFFFFF,&H00000000,&H90000000,-1,0,0,0,100,100,2,0,1,6,2,2,40,40,{cap_margin},1\n"
        f"Style: ViralActive2,{font_name},72,&H00FFE15C,&H00FFE15C,&H00000000,&H90000000,-1,0,0,0,100,100,2,0,1,6,2,2,40,40,{cap_margin},1\n"
        f"Style: ViralTitle,{font_name},64,&H00FFFFFF,&H0000FFFF,&H00000000,&HB0000000,-1,0,0,0,100,100,3,0,1,7,3,8,40,40,{title_margin},1\n"
        f"Style: Watermark,{font_name},34,&H75FFFFFF,&H00000000,&H55000000,&H00000000,-1,0,0,0,100,100,1,0,1,2,0,9,40,40,56,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )


ASS_HEADER = _build_ass_header("Montserrat")


def _sec_to_ass(seconds: float) -> str:
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    return f"{h:d}:{m:02d}:{s:05.2f}"


def generate_karaoke_ass(
    words: list[dict],
    dst_path: Path,
    hook_title: str = "",
    clip_start_s: float = 0.0,
    max_words_per_chunk: int = 3,
    language: str = "",
    safe_zone: str = "none",
    watermark: str = "",
) -> None:
    """
    Generates high-retention karaoke subtitles:
      - Auto-selects Nirmala UI / CJK font for Indic or Asian scripts
      - Adjusts safe-zone vertical margins for TikTok/Reels/Shorts UI chrome
      - Supports 2nd speaker Cyan (&H00FFE15C) styling & optional watermark
    """
    events = []
    cap_margin = {"tiktok": 540, "reels": 520, "shorts": 490}.get(safe_zone or "none", 460)
    title_margin = {"tiktok": 220, "reels": 210, "shorts": 190}.get(safe_zone or "none", 160)

    sample_text = (hook_title or "") + " " + " ".join(str(w.get("word", "")) for w in words[:40])
    font_name = script_font_for_text(sample_text, language=language, default="Montserrat")
    header = _build_ass_header(font_name, cap_margin=cap_margin, title_margin=title_margin)

    # Optional top hook header (shown during the first 4-5 seconds)
    tot_dur = max(5.0, (words[-1]["end"] - clip_start_s) if words else 5.0)
    if hook_title:
        t_end = _sec_to_ass(min(5.0, tot_dur))
        clean_title = re.sub(r'[\r\n]+', ' ', hook_title).upper()[:50]
        events.append(f"Dialogue: 1,0:00:00.00,{t_end},ViralTitle,,0,0,0,,{clean_title}")
    if watermark:
        wm = re.sub(r"[\\\r\n{}]", "", watermark.strip())[:40]
        if wm:
            events.append(f"Dialogue: 2,0:00:00.00,{_sec_to_ass(tot_dur)},Watermark,,0,0,0,,{wm}")

    # Re-zero timestamps relative to the clip start
    rel_words = []
    for w in words:
        s0 = max(0.0, w.get("start", 0.0) - clip_start_s)
        e0 = max(s0 + 0.1, w.get("end", 0.0) - clip_start_s)
        text = str(w.get("word", "")).strip()
        if text:
            rel_words.append({"word": text, "start": s0, "end": e0, "speaker": int(w.get("speaker", 0) or 0)})

    if not rel_words:
        dst_path.write_text(header + "\n".join(events) + ("\n" if events else ""), encoding="utf-8")
        return

    # Group into punchy 2-3 word visual chunks
    chunks = []
    curr = []
    for w in rel_words:
        curr.append(w)
        if len(curr) >= max_words_per_chunk or curr[-1]["word"].endswith((".", "!", "?", ",")):
            chunks.append(curr)
            curr = []
    if curr:
        chunks.append(curr)

    for chunk in chunks:
        if not chunk:
            continue
        spk = chunk[0].get("speaker", 0)
        style_name = "ViralActive2" if spk == 1 else "ViralActive"
        base_col = "&H00FFE15C" if spk == 1 else "&H00FFFFFF"
        for active_idx, active_word in enumerate(chunk):
            w_start = _sec_to_ass(active_word["start"])
            w_end = _sec_to_ass(active_word["end"])

            rendered_tokens = []
            for j, token in enumerate(chunk):
                raw_word = token["word"].upper().replace("{", "").replace("}", "")
                if j == active_idx:
                    rendered_tokens.append(
                        f"{{\\c&H0000FFFF\\fscx112\\fscy112}}{raw_word}{{\\fscx100\\fscy100\\c{base_col}}}"
                    )
                else:
                    rendered_tokens.append(f"{{\\c{base_col}}}{raw_word}")

            line_text = " ".join(rendered_tokens)
            events.append(f"Dialogue: 0,{w_start},{w_end},{style_name},,0,0,0,,{line_text}")

    content = header + "\n".join(events) + "\n"
    dst_path.write_text(content, encoding="utf-8")


# --------------------------------------------------------------------------- #
# 3. Dynamic Virtual Cameraman (Face-Tracking 9:16 Auto-Reframing)
# --------------------------------------------------------------------------- #
class DynamicAutoFramer:
    """
    Samples frames from 16:9 video, detects face coordinates, and computes a smoothly
    moving 9:16 crop box using exponential smoothing.
    """

    def __init__(self, target_w: int = 1080, target_h: int = 1920, smoothing: float = 0.2):
        self.target_w, self.target_h = target_w, target_h
        self.smoothing = smoothing
        self.cascade = None
        self._init_cascade()

    def _init_cascade(self):
        try:
            import cv2
            xml = Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml"
            if xml.exists():
                self.cascade = cv2.CascadeClassifier(str(xml))
        except Exception:
            self.cascade = None

    def compute_crop_box(self, video_path: Path, start_s: float, length_s: float) -> str:
        """
        Returns an FFmpeg crop expression, e.g. 'crop=607:1080:120:0,scale=1080:1920'
        """
        # Probe video dimensions
        try:
            r = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=width,height", "-of", "csv=p=0", str(video_path)],
                capture_output=True, text=True, timeout=5
            )
            w_str, h_str = r.stdout.strip().splitlines()[0].split(",")[:2]
            src_w, src_h = int(w_str), int(h_str)
        except Exception:
            src_w, src_h = 1920, 1080

        crop_w = int(src_h * (9 / 16))
        if crop_w % 2 != 0:
            crop_w -= 1
        max_x = max(0, src_w - crop_w)
        default_x = max(0, (src_w - crop_w) // 2)

        if not self.cascade:
            return f"crop={crop_w}:{src_h}:{default_x}:0,scale={self.target_w}:{self.target_h}"

        # Sample 10 frames across the clip to locate the primary speaker's face
        sample_n = 8
        step = max(1.0, length_s / sample_n)
        detected_x = []

        with tempfile.TemporaryDirectory() as d:
            pattern = Path(d) / "sample_%02d.jpg"
            subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                 "-ss", f"{max(0.0, start_s):.2f}", "-t", f"{length_s:.2f}", "-i", str(video_path),
                 "-vf", f"fps={sample_n / max(1.0, length_s):.4f},scale=640:-2",
                 "-frames:v", str(sample_n), "-q:v", "4", str(pattern)],
                capture_output=True, timeout=15
            )
            import cv2
            for f in sorted(Path(d).glob("sample_*.jpg")):
                img = cv2.imread(str(f), cv2.IMREAD_GRAYSCALE)
                if img is None:
                    continue
                h_img, w_img = img.shape
                faces = self.cascade.detectMultiScale(img, scaleFactor=1.2, minNeighbors=4, minSize=(30, 30))
                if len(faces) > 0:
                    # Pick largest face
                    largest = max(faces, key=lambda b: b[2] * b[3])
                    # Scale back to original video dimensions
                    fx = largest[0] * (src_w / w_img)
                    fw = largest[2] * (src_w / w_img)
                    center_x = fx + fw / 2.0
                    crop_left = center_x - (crop_w / 2.0)
                    clamped_x = max(0, min(max_x, int(crop_left)))
                    detected_x.append(clamped_x)

        if detected_x:
            # Use median to avoid glitchy outlier frames
            chosen_x = int(sorted(detected_x)[len(detected_x) // 2])
        else:
            chosen_x = default_x

        if chosen_x % 2 != 0:
            chosen_x -= 1

        return f"crop={crop_w}:{src_h}:{chosen_x}:0,scale={self.target_w}:{self.target_h}:flags=lanczos,format=yuv420p,setsar=1"


class MultiFaceClusterer:
    """
    Detects and clusters multiple speaker faces (e.g. Host on left, Guest on right)
    for podcast, interview, debate, and co-stream videos.
    Produces a dual-box stacked 9:16 vertical video layout.
    """

    def __init__(self, target_w: int = 1080, target_h: int = 1920):
        self.target_w, self.target_h = target_w, target_h
        self.cascade = None
        self._init_cascade()

    def _init_cascade(self):
        try:
            import cv2
            xml = Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml"
            pxml = Path(cv2.data.haarcascades) / "haarcascade_profileface.xml"
            if xml.exists():
                self.cascade = cv2.CascadeClassifier(str(xml))
            self.prof_cascade = cv2.CascadeClassifier(str(pxml)) if pxml.exists() else None
        except Exception:
            self.cascade = None
            self.prof_cascade = None

    def detect_speakers(self, video_path: Path, start_s: float, length_s: float) -> tuple[float, float, bool]:
        """
        Samples frames to detect horizontal positions of two primary speakers (frontal + left/right profile).
        Returns (x1_norm, x2_norm, multi_found).
        If only one speaker is detected, returns (center_norm, center_norm, False).
        """
        try:
            r = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=width,height", "-of", "csv=p=0", str(video_path)],
                capture_output=True, text=True, timeout=5
            )
            w_str, h_str = r.stdout.strip().splitlines()[0].split(",")[:2]
            src_w, src_h = int(w_str), int(h_str)
        except Exception:
            src_w, src_h = 1920, 1080

        if not self.cascade and not getattr(self, "prof_cascade", None):
            return 0.25, 0.75, True

        sample_n = 10
        left_faces, right_faces = [], []
        with tempfile.TemporaryDirectory() as d:
            pattern = Path(d) / "sample_%02d.jpg"
            subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                 "-ss", f"{max(0.0, start_s):.2f}", "-t", f"{length_s:.2f}", "-i", str(video_path),
                 "-vf", f"fps={sample_n / max(1.0, length_s):.4f},scale=640:-2",
                 "-frames:v", str(sample_n), "-q:v", "4", str(pattern)],
                capture_output=True, timeout=15
            )
            import cv2
            prof_c = getattr(self, "prof_cascade", None)
            for f in sorted(Path(d).glob("sample_*.jpg")):
                img = cv2.imread(str(f), cv2.IMREAD_GRAYSCALE)
                if img is None:
                    continue
                eq = cv2.equalizeHist(img)
                h_img, w_img = img.shape
                boxes = []
                if self.cascade is not None:
                    for (fx, fy, fw, fh) in self.cascade.detectMultiScale(eq, scaleFactor=1.15, minNeighbors=3, minSize=(28, 28)):
                        if (fy + fh * 0.5) / h_img <= 0.72 or fw / w_img >= 0.14:
                            boxes.append((fx, fy, fw, fh))
                if prof_c is not None:
                    for (fx, fy, fw, fh) in prof_c.detectMultiScale(eq, scaleFactor=1.12, minNeighbors=5, minSize=(26, 26)):
                        if (fy + fh * 0.5) / h_img <= 0.72 or fw / w_img >= 0.14:
                            boxes.append((fx, fy, fw, fh))
                    for (fx, fy, fw, fh) in prof_c.detectMultiScale(cv2.flip(eq, 1), scaleFactor=1.12, minNeighbors=5, minSize=(26, 26)):
                        if (fy + fh * 0.5) / h_img <= 0.72 or fw / w_img >= 0.14:
                            boxes.append((max(0, w_img - (fx + fw)), fy, fw, fh))
                for (fx, fy, fw, fh) in boxes:
                    cx = (fx + fw / 2.0) / w_img
                    if cx < 0.48:
                        left_faces.append(cx)
                    elif cx > 0.52:
                        right_faces.append(cx)

        if left_faces and right_faces:
            x1 = sorted(left_faces)[len(left_faces) // 2]
            x2 = sorted(right_faces)[len(right_faces) // 2]
            return float(x1), float(x2), True
        elif left_faces:
            x1 = sorted(left_faces)[len(left_faces) // 2]
            return float(x1), float(x1), False
        elif right_faces:
            x2 = sorted(right_faces)[len(right_faces) // 2]
            return float(x2), float(x2), False
        return 0.25, 0.75, True

    def compute_dual_box_filter(self, video_path: Path, start_s: float, length_s: float) -> str:
        """
        Generates an FFmpeg complex filter that stacks Speaker 1 on top and Speaker 2 on bottom.
        """
        x1, x2, multi = self.detect_speakers(video_path, start_s, length_s)
        w, h = self.target_w, self.target_h
        half_h = h // 2
        fc = (
            f"[0:v]split=2[cam1][cam2];"
            f"[cam1]crop=w='min(iw,trunc(ih*0.95*{w}/{half_h}/2)*2)':h='trunc(ih*0.95/2)*2':"
            f"x='max(0,min(iw-ow,trunc((iw*{x1:.3f}-ow/2)/2)*2))':y='max(0,trunc((ih*0.05)/2)*2)',"
            f"scale={w}:{half_h}:flags=lanczos,unsharp=5:5:0.5:5:5:0.0[top];"
            f"[cam2]crop=w='min(iw,trunc(ih*0.95*{w}/{half_h}/2)*2)':h='trunc(ih*0.95/2)*2':"
            f"x='max(0,min(iw-ow,trunc((iw*{x2:.3f}-ow/2)/2)*2))':y='max(0,trunc((ih*0.05)/2)*2)',"
            f"scale={w}:{half_h}:flags=lanczos,unsharp=5:5:0.5:5:5:0.0[bot];"
            f"[top][bot]vstack=inputs=2,format=yuv420p,setsar=1[v]"
        )
        return fc


# --------------------------------------------------------------------------- #
# 4. Semantic Storyline & Virality Engine (Full Transcript Segmentation)
# --------------------------------------------------------------------------- #
# 3b. Lightweight Creator Knowledge Base (creator_kb.json)
# --------------------------------------------------------------------------- #
DEFAULT_KB_PATH = Path(__file__).resolve().parent / "creator_kb.json"


def _norm_creator_id(creator_id: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "_", (creator_id or "").strip().lower()).strip("_")


def load_creator_kb(path: Path | None = None) -> dict:
    p = path or DEFAULT_KB_PATH
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("creators"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"creators": {}}


def save_creator_kb(kb: dict, path: Path | None = None) -> None:
    p = path or DEFAULT_KB_PATH
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(kb, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def update_creator_kb(creator_id: str, clip_meta: dict, path: Path | None = None) -> None:
    """Persist high-signal themes, hooks, and preferred camera/language per creator."""
    cid = _norm_creator_id(creator_id)
    if not cid or cid in ("video", "file"):
        return
    p = path or DEFAULT_KB_PATH
    kb = load_creator_kb(p)
    entry = kb["creators"].setdefault(cid, {
        "display_name": creator_id,
        "categories": [],
        "topics": [],
        "winning_hooks": [],
        "cam": "",
        "language": "",
        "updated_at": "",
    })
    if creator_id and len(creator_id) > len(entry.get("display_name", "")):
        entry["display_name"] = creator_id
    for src_key, list_key, cap in (("category", "categories", 6), ("topic", "topics", 12)):
        val = str(clip_meta.get(src_key) or "").strip()
        if val and val.lower() not in ("auto", ""):
            cur = [x for x in entry.get(list_key, []) if x.lower() != val.lower()]
            entry[list_key] = ([val] + cur)[:cap]
    title_or_hook = str(clip_meta.get("title") or clip_meta.get("hook") or "").strip()
    rating = clip_meta.get("ai_rating") or clip_meta.get("virality_score") or 0
    is_winner = (isinstance(rating, (int, float)) and ((rating >= 7 and rating <= 10) or rating >= 75))
    if title_or_hook and is_winner:
        cur = [x for x in entry.get("winning_hooks", []) if x != title_or_hook]
        entry["winning_hooks"] = ([title_or_hook] + cur)[:10]
    if clip_meta.get("cam") and clip_meta["cam"] != "auto":
        entry["cam"] = str(clip_meta["cam"])
    if clip_meta.get("language"):
        entry["language"] = str(clip_meta["language"])
    entry["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    save_creator_kb(kb, p)


def creator_context_text(creator_id: str, path: Path | None = None) -> str:
    """Concise creator personality, speaking style, viral format & memory summary for AI prompts."""
    cid = _norm_creator_id(creator_id)
    if not cid:
        return ""
    creators = load_creator_kb(path).get("creators", {})
    entry = creators.get(cid)
    if not entry:
        low = (creator_id or "").strip().lower().lstrip("@")
        compact = re.sub(r"[^a-z0-9]", "", low)
        for k, v in creators.items():
            disp = str(v.get("display_name") or "").strip().lower().lstrip("@")
            disp_c = re.sub(r"[^a-z0-9]", "", disp)
            k_c = re.sub(r"[^a-z0-9]", "", k)
            if (low and (low == disp or low == k)) or (compact and compact in (disp_c, k_c)):
                entry = v
                cid = k
                break
    if not entry:
        return ""
    parts = [f"Creator: {entry.get('display_name') or cid}"]
    if entry.get("categories"):
        parts.append("Style/Category: " + ", ".join(entry["categories"][:3]))
    if entry.get("topics"):
        parts.append("Recurring topics: " + ", ".join(entry["topics"][:5]))
    if entry.get("winning_hooks"):
        parts.append("Past high-performing hooks: " + " | ".join(entry["winning_hooks"][:3]))
    dna = entry.get("dna")
    if isinstance(dna, dict):
        if dna.get("acting_style"):
            parts.append(f"Acting style: {dna['acting_style']}")
        if dna.get("speaking_style"):
            parts.append(f"Speaking cadence: {dna['speaking_style']}")
        if dna.get("catchphrases"):
            parts.append("Signature trigger catchphrases: " + ", ".join(str(x) for x in dna["catchphrases"][:8]))
        if dna.get("top_viral_formats"):
            parts.append("What gets most views: " + " | ".join(str(x) for x in dna["top_viral_formats"][:3]))
        if dna.get("hook_formulas"):
            parts.append("Proven 3s hook formulas: " + " | ".join(str(x) for x in dna["hook_formulas"][:2]))
        if dna.get("best_clip_len_s"):
            parts.append(f"Sweet-spot clip length: ~{dna['best_clip_len_s']}s")
    return " ; ".join(parts)


# --------------------------------------------------------------------------- #
VIRAL_PROMPT = """You are an elite short-form content director and viral video editor for TikTok, YouTube Shorts, and Instagram Reels.
Below is the full transcript of a video, formatted with timestamps: [start_s] text.

YOUR OBJECTIVE:
Identify the top {top_k} most viral, engaging, and standalone clips from this video (each strictly between 30 to 110 seconds long — between 30s minimum and under 120s maximum, never under 30s).

{focus_instruction}
CRITICAL VIRALITY CRITERIA:
1. THE HOOK (0-4s): Must start with an immediate curiosity hook, bold/trending take, surprising question, emotional shock, or high-stakes action.
2. STANDALONE NARRATIVE: The clip must be 100% understandable and satisfying on its own without needing the full video. It must have: Hook -> Setup/Tension -> Climax/Payoff.
3. CLEAN SENTENCE BOUNDARIES: start_s MUST align with the start of a complete sentence/thought. end_s MUST finish the punchline or reaction cleanly. NEVER cut mid-sentence!
4. HYPE & ENGAGEMENT: Prioritize moments where viewer retention spikes (Most Replayed heatmap peaks, live chat surges, audio excitement, drama/debate, clutch wins or chaotic fails).
5. QUOTE GROUNDING: Base suggested_title and hook strictly on real words/events present in this segment—no generic clickbait adjectives like INSANE/EPIC.

{creator_context}{events_block}
Respond ONLY with valid JSON with this exact schema:
{{
  "clips": [
    {{
      "start_s": 12.0,
      "end_s": 48.5,
      "hook": "Exact opening hook line or punchy summary grounded in the clip",
      "topic": "Concise 4-word summary of the clip",
      "virality_score": 94,
      "hook_strength": 9,
      "reason": "Why viewers will watch until the end and share this clip",
      "suggested_title": "PUNCHY SPECIFIC TITLE IN ALL CAPS",
      "hashtags": ["#viral", "#shorts", "#trending"]
    }}
  ]
}}

Transcript:
{transcript}
"""

RERANK_PROMPT = """You are choosing which short-form vertical clips to publish from the same video so only the strongest, non-redundant hooks ship.
{creator_context}
Given candidate clips (JSON), compare them head-to-head on:
1. Immediate 0-3s curiosity/drama/emotion hook strength.
2. Standalone payoff clarity and binge/share potential.
3. Uniqueness (penalize repetitive filler over sharp distinct moments).

Assign revised integer virality_score (1-100) and order by best overall short first.
Respond ONLY with JSON: {{"ranking": [{{"idx": 0, "virality_score": 95}}]}}

Candidates:
{candidates}
"""


class SemanticSegmenter:
    """
    Analyzes full speech-to-text transcripts with Gemini 2.5 Flash to locate
    complete viral story segments with hook, heatmap weighting, and head-to-head reranking.
    """

    def __init__(self, api_key: str, model: str = "gemini-2.5-flash"):
        self.key = api_key
        self.model = model or "gemini-2.5-flash"

    def is_available(self) -> bool:
        return bool(
            self.key
            and "your-key" not in self.key
            and (self.key.startswith("AIzaSy") or self.key.startswith("AQ.") or len(self.key) >= 20)
        )

    def _call_gemini_json(self, prompt_text: str, temperature: float = 0.2, timeout: int = 45) -> dict | None:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
        headers = {"x-goog-api-key": self.key, "Content-Type": "application/json"}
        body = {
            "contents": [{"parts": [{"text": prompt_text}]}],
            "generationConfig": {
                "temperature": temperature,
                "response_mime_type": "application/json",
            },
        }
        try:
            req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                res = json.loads(r.read().decode("utf-8", "replace"))
            cands = res.get("candidates") or []
            if not cands:
                return None
            parts = cands[0].get("content", {}).get("parts") or []
            text_out = "".join(p.get("text", "") for p in parts if not p.get("thought"))
            return json.loads(text_out)
        except Exception:
            return None

    def rerank_segments(self, segments: list[dict], creator_context: str = "") -> list[dict]:
        """Head-to-head comparative LLM reranking across candidate clips."""
        if not self.is_available() or len(segments) <= 2:
            return segments
        compact = [
            {
                "idx": i,
                "start_s": s.get("start_s"),
                "end_s": s.get("end_s"),
                "hook": s.get("hook", "")[:120],
                "topic": s.get("topic", ""),
                "suggested_title": s.get("suggested_title", ""),
                "reason": s.get("reason", "")[:140],
                "initial_score": s.get("virality_score", 75),
            }
            for i, s in enumerate(segments)
        ]
        ctx_line = f"Channel/Creator Context: {creator_context}\n" if creator_context else ""
        data = self._call_gemini_json(
            RERANK_PROMPT.format(creator_context=ctx_line, candidates=json.dumps(compact, ensure_ascii=False)),
            temperature=0.15,
            timeout=30,
        )
        ranking = (data or {}).get("ranking") if isinstance(data, dict) else None
        if not isinstance(ranking, list) or not ranking:
            return segments
        score_map: dict[int, int] = {}
        order: list[int] = []
        for item in ranking:
            if not isinstance(item, dict):
                continue
            try:
                idx = int(item["idx"])
                sc = max(1, min(100, int(item.get("virality_score", segments[idx]["virality_score"]))))
            except (KeyError, IndexError, TypeError, ValueError):
                continue
            if 0 <= idx < len(segments) and idx not in score_map:
                score_map[idx] = sc
                order.append(idx)
        if not order:
            return segments
        out = []
        for idx in order:
            c = dict(segments[idx])
            c["virality_score"] = score_map[idx]
            out.append(c)
        for i, seg in enumerate(segments):
            if i not in score_map:
                out.append(seg)
        out.sort(key=lambda x: -x["virality_score"])
        return out

    def extract_viral_segments(
        self,
        word_segments: list[dict],
        top_k: int = 5,
        events_timeline: list[str] | None = None,
        creator_context: str = "",
        focus: str = "viral",
    ) -> list[dict]:
        """
        word_segments: list of dicts [{'word': str, 'start': float, 'end': float}, ...]
        events_timeline: optional hype/heatmap/audio/motion annotations like '[142.0s] YouTube Most Replayed peak (0.95)'
        Returns a list of scored, optionally head-to-head reranked clip segments.
        """
        if not self.is_available() or not word_segments:
            return []

        # Format transcript into compact timestamped lines (~6 words per line)
        lines = []
        chunk = []
        for w in word_segments:
            chunk.append(w.get("word", ""))
            if len(chunk) >= 6 or w.get("word", "").endswith((".", "?", "!")):
                t0 = w.get("start", 0.0)
                lines.append(f"[{t0:.1f}s] {' '.join(chunk)}")
                chunk = []
        if chunk:
            lines.append(f"[{word_segments[-1].get('start', 0.0):.1f}s] {' '.join(chunk)}")

        formatted_transcript = "\n".join(lines)
        if len(formatted_transcript) < 30:
            return []

        ask_k = min(top_k + 4, 15) if top_k >= 2 else max(top_k, 1)
        focus_map = {
            "trending": "FOCUS WEIGHTING: Heavily prioritize heated drama, shocking reveals, hot takes, controversies, and fast high-retention reactions.",
            "comedy": "FOCUS WEIGHTING: Prioritize punchlines, comedic timing, laughs, fails, and awkward deadpan moments.",
            "gaming": "FOCUS WEIGHTING: Prioritize clutch plays, hilarious fails, proximity reactions, jumpscares, and chaotic comms.",
        }
        focus_instruction = focus_map.get((focus or "").lower(), "")
        if focus_instruction:
            focus_instruction += "\n"
        ctx_block = f"Creator/Channel Memory:\n{creator_context}\n\n" if creator_context else ""
        ev_block = ""
        if events_timeline:
            ev_block = "Audience Hype & Audio/Visual Peaks (prefer aligning clips with these timestamps):\n" + "\n".join(
                events_timeline[:25]
            ) + "\n\n"

        prompt_text = VIRAL_PROMPT.format(
            top_k=ask_k,
            focus_instruction=focus_instruction,
            creator_context=ctx_block,
            events_block=ev_block,
            transcript=formatted_transcript[:120000],
        )

        data = self._call_gemini_json(prompt_text, temperature=0.2, timeout=45)
        if not isinstance(data, dict):
            return []
        raw_clips = data.get("clips") or []

        # Snap clip boundaries to nearest Whisper word boundaries and enforce 30s-115s on full videos
        total_span = (word_segments[-1].get("end", 0.0) - word_segments[0].get("start", 0.0)) if word_segments else 0.0
        min_req_s = 30.0 if total_span > 90.0 else 8.0
        max_req_s = 115.0
        w_min_t = word_segments[0].get("start", 0.0)
        w_max_t = word_segments[-1].get("end", 0.0)

        snapped_clips = []
        for c in raw_clips:
            try:
                s_raw = float(c.get("start_s", 0.0))
                e_raw = float(c.get("end_s", 0.0))
            except (TypeError, ValueError):
                continue
            if e_raw - s_raw < 10.0:
                continue

            if total_span > 90.0 and (e_raw - s_raw) < min_req_s:
                deficit = min_req_s - (e_raw - s_raw)
                s_raw = max(w_min_t, s_raw - deficit * 0.55)
                e_raw = min(w_max_t, e_raw + deficit * 0.45)
                if e_raw - s_raw < min_req_s:
                    e_raw = min(w_max_t, s_raw + min_req_s)
                    s_raw = max(w_min_t, e_raw - min_req_s)
            if e_raw - s_raw > max_req_s:
                e_raw = s_raw + max_req_s

            s_snap = min(word_segments, key=lambda w: abs(w.get("start", 0.0) - s_raw)).get("start", s_raw)
            e_snap = min(word_segments, key=lambda w: abs(w.get("end", 0.0) - e_raw)).get("end", e_raw)
            if total_span > 90.0 and (e_snap - s_snap) < min_req_s:
                # Step outward by words so snapped duration clears >= 30s cleanly
                s_idx = min(range(len(word_segments)), key=lambda i: abs(word_segments[i].get("start", 0.0) - s_snap))
                e_idx = min(range(len(word_segments)), key=lambda i: abs(word_segments[i].get("end", 0.0) - e_snap))
                while (e_snap - s_snap) < min_req_s and (s_idx > 0 or e_idx < len(word_segments) - 1):
                    if s_idx > 0:
                        s_idx -= 1
                        s_snap = word_segments[s_idx].get("start", s_snap)
                    if (e_snap - s_snap) < min_req_s and e_idx < len(word_segments) - 1:
                        e_idx += 1
                        e_snap = word_segments[e_idx].get("end", e_snap)
            if e_snap - s_snap < (28.0 if total_span > 90.0 else 8.0):
                continue

            snapped_clips.append({
                "start_s": round(s_snap, 2),
                "end_s": round(e_snap, 2),
                "length_s": round(e_snap - s_snap, 2),
                "virality_score": int(c.get("virality_score", 75)),
                "hook_strength": int(c.get("hook_strength", 7)),
                "hook": c.get("hook", ""),
                "topic": c.get("topic", ""),
                "reason": c.get("reason", ""),
                "suggested_title": c.get("suggested_title", "VIRAL MOMENT"),
                "hashtags": c.get("hashtags", ["#viral", "#shorts"]),
            })

        snapped_clips.sort(key=lambda x: -x["virality_score"])
        if len(snapped_clips) > max(2, top_k):
            snapped_clips = self.rerank_segments(snapped_clips, creator_context=creator_context)
        return snapped_clips[:top_k]


# --------------------------------------------------------------------------- #
# 5. Fast Clip Rendering Pipeline
# --------------------------------------------------------------------------- #
def render_viral_vertical_clip(
    src_video: Path,
    start_s: float,
    length_s: float,
    dst_clip: Path,
    ass_path: Path | None = None,
    crop_filter: str | None = None,
    use_gpu: bool = True,
    target_w: int = 1080,
    target_h: int = 1920,
    v_args_override: list[str] | None = None,
    enhance: str = "off",
    content_hint: str = "",
    pre_crop_vf: str | None = None,
) -> tuple[bool, str]:
    """
    Cuts and exports a vertical 9:16 clip (1080p, 2K 1440x2560, or 4K 2160x3840) with:
      - Full-frame 9:16 crop (Dynamic HoldMove or multi-layout filter)
      - Optional Real-ESRGAN AI 4K super-resolution or GPU neural shader upscaling (libplacebo)
      - Burned-in karaoke ASS subtitles and hardware-accelerated GPU encoding
    """
    enh_low = (enhance or "off").lower()
    if enh_low in ("ai", "ai_max"):
        try:
            import enhancer_engine
            if enhancer_engine.realesrgan_available():
                pre_fc = None
                pre_vf = None
                ai_scale = None
                if v_args_override:
                    # Composite layout (duo_split, split, podcast, etc.): scale base composite filter down proportionally before AI 2x/4x
                    src_h_str = str(target_h)
                    base_h = 960 if (enh_low == "ai_max" or target_h < 2560) else (1920 if target_h >= 3840 else 1280)
                    base_w = int(base_h * 9 / 16) // 2 * 2
                    ai_scale = 4 if enh_low == "ai_max" else (2 if base_h >= 1280 else 4)
                    if v_args_override[0] == "-filter_complex":
                        pre_fc = v_args_override[1].replace(f"{target_w}:{src_h_str}", f"{base_w}:{base_h}").replace(f":{src_h_str}:", f":{base_h}:")
                    elif v_args_override[0] == "-vf":
                        pre_vf = v_args_override[1].replace(f"{target_w}:{src_h_str}", f"{base_w}:{base_h}")
                else:
                    pre_vf = pre_crop_vf or "crop=trunc(ih*9/16/2)*2:ih:(iw-trunc(ih*9/16/2)*2)/2:0"
                ok_ai, _ = enhancer_engine.enhance_video_realesrgan(
                    src_video, dst_clip, start_s=start_s, length_s=length_s,
                    pre_vf=pre_vf, pre_fc=pre_fc, target_w=target_w, target_h=target_h,
                    model=("ai_max" if enh_low == "ai_max" else (content_hint or "auto")),
                    scale_factor=ai_scale, ass_path=ass_path, progress_bar=False,
                )
                if ok_ai:
                    return True, ""
        except Exception:
            pass

    encoder, enc_args = encoder_args_for_height(target_h) if use_gpu else ("libx264", ["-preset", "fast", "-crf", "22"])

    if v_args_override:
        v_args = list(v_args_override)
        if ass_path and ass_path.exists():
            clean_ass = str(ass_path).replace("\\", "/").replace(":", "\\:")
            if v_args[0] == "-filter_complex" and "[v]" in v_args[1]:
                k = v_args[1].rindex("[v]")
                v_args[1] = v_args[1][:k] + f"[v0];[v0]ass='{clean_ass}'[v]"
            else:
                v_args[1] = v_args[1] + f",ass='{clean_ass}'"
    else:
        is_complex = bool(crop_filter and ("split=2" in crop_filter or "vstack" in crop_filter or crop_filter.startswith("[")))
        if is_complex:
            fc = crop_filter
            if ass_path and ass_path.exists():
                clean_ass = str(ass_path).replace("\\", "/").replace(":", "\\:")
                if "[v]" in fc:
                    k = fc.rindex("[v]")
                    fc = fc[:k] + f"[v0];[v0]subtitles='{clean_ass}'[v]"
                else:
                    fc += f",subtitles='{clean_ass}'"
            v_args = ["-filter_complex", fc, "-map", "[v]", "-map", "0:a?"]
        else:
            filter_parts = []
            if crop_filter:
                filter_parts.append(crop_filter)
            else:
                filter_parts.append(
                    f"crop=trunc(ih*9/16/2)*2:ih:(iw-trunc(ih*9/16/2)*2)/2:0,scale={target_w}:{target_h}:flags=lanczos,format=yuv420p,setsar=1"
                )
            if ass_path and ass_path.exists():
                clean_ass = str(ass_path).replace("\\", "/").replace(":", "\\:")
                filter_parts.append(f"ass='{clean_ass}'")
            v_args = ["-vf", ",".join(filter_parts)]

    if target_h >= 3800:
        try:
            import enhancer_engine
            v_args = enhancer_engine.cap_4k_filter_fps(v_args, src_video, target_h)
        except Exception:
            pass

    hw_args: list[str] = []
    if len(v_args) >= 2 and ("libplacebo" in v_args[1] or "hwupload" in v_args[1]):
        try:
            import enhancer_engine
            vk_i = enhancer_engine.detect_vulkan_gpu_index()
            hw_args = ["-init_hw_device", f"vulkan=vk:{vk_i}", "-filter_hw_device", "vk"]
        except Exception:
            hw_args = []

    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        *hw_args,
        "-ss", f"{start_s:.3f}",
        "-t", f"{length_s:.3f}",
        "-i", str(src_video),
        *v_args,
        "-c:v", encoder,
        *enc_args,
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        str(dst_clip)
    ]

    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if r.returncode == 0 and dst_clip.exists() and dst_clip.stat().st_size > 1000:
            return True, ""
        return False, (r.stderr or "ffmpeg exited with non-zero status").strip()
    except subprocess.TimeoutExpired:
        return False, "ffmpeg encoding timed out after 180s"
    except Exception as e:
        return False, str(e)


# --------------------------------------------------------------------------- #
# 6. AI Auto-Director (Inspect Video Frames + Metadata -> Optimal Settings)
# --------------------------------------------------------------------------- #
AUTO_DIRECT_PROMPT = """You are the AI Director of a viral short-form video clipping studio.
Analyze the sample video frame(s), title, and computer-vision hints below, then choose the BEST vertical editing settings for maximum viewer retention.

Allowed values ONLY:
- profile: "gaming" | "cricket" | "movies" | "sports" | "podcast" | "just-chatting" | "irl" | "highlights"
- category: "Gaming" | "Cricket" | "Movies" | "Highlights"
- layout:
  * "duo_split": 2 co-streamers in gaming/collab (either 2 people sharing a corner webcam, OR 2 separate corner webcams on opposite left/right edges, or collab title with "ft."/"feat"/"w/") + gameplay below
  * "split": 1 streamer corner facecam stacked on top + gameplay action below
  * "circle_cam": full 9:16 gameplay with compact circular streamer face bubble (clean overlay)
  * "basecam": full 9:16 gameplay with bordered corner webcam PIP card
  * "half": 50/50 split between big reaction cam & gameplay
  * "podcast": 2 studio hosts sitting SIDE-BY-SIDE / facing camera stacked vertically (Top + Bottom 50/50). NEVER choose "podcast" when two people sit opposite each other or alternate in single-person close-ups!
  * "podcast_cut": Active-Speaker Camera Shift — full-screen 9:16 jumping cleanly to whoever is speaking (BEST for opposite-seating 1-on-1 interviews, cricket/sports player interviews, across-the-table debates, and alternating single close-ups + wide 2-shots).
  * "crop": dynamic HoldMove 9:16 auto-tracking (BEST for cricket match live gameplay, sports action matches, movies, solo vlogs/IRL)
  * "fit": crisp 16:9 letterbox matte over dark studio background (HUD-heavy esports/tutorials)
  * "blur": blurred 9:16 fill behind 16:9 frame
- focus: "viral" | "trending" | "comedy" | "gaming"
- style: "bold" | "classic" | "neon" | "boxed" | "minimal"
- reaction_zoom: true or false (enable 12% punch-in zoom for reactions/climax; usually true except very fast camera cuts)
- tighten: true or false (true for podcasts/just-chatting/talking with pauses; false for fast cricket/movies/continuous music action)

Context:
Title: {title}
CV Vision Hints: {cv_hints}

Respond ONLY with JSON:
{{"profile":"gaming","category":"Gaming","layout":"duo_split","focus":"gaming","style":"bold","reaction_zoom":true,"tighten":false,"reason":"One clear sentence explaining what you saw and why these settings fit best."}}"""

_VALID_PROFILES = {"gaming", "cricket", "movies", "sports", "podcast", "just-chatting", "irl", "highlights"}
_VALID_LAYOUTS = {"crop", "split", "basecam", "half", "duo_split", "circle_cam", "podcast", "podcast_cut", "blur", "fit"}
_VALID_FOCUS = {"viral", "trending", "comedy", "gaming"}
_VALID_STYLES = {"bold", "classic", "neon", "boxed", "minimal"}

DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
GEMINI_FALLBACK_MODELS = (
    "gemini-3.8-flash",
    "gemini-3.1-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-flash-latest",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3-flash-preview",
)


def gemini_model_chain(preferred: str = "") -> list[str]:
    """Return ordered Gemini Flash models, replacing deprecated 2.5 defaults and falling back on 404/503."""
    pref = (preferred or "").strip()
    out: list[str] = []
    if pref and pref not in ("gemini-2.5-flash", "gemini-2.5-flash-lite"):
        out.append(pref)
    for m in GEMINI_FALLBACK_MODELS:
        if m not in out:
            out.append(m)
    if pref and pref not in out:
        out.append(pref)
    return out


def _extract_json_obj(raw_txt: str) -> dict | None:
    """Parse JSON object from model text even if wrapped in code fences or prose."""
    txt = (raw_txt or "").strip()
    if not txt:
        return None
    try:
        obj = json.loads(txt)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    m = re.search(r"\{.*\}", txt, re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _is_persistent_corner_cam(ci: dict | None, ci2: dict | None = None) -> bool:
    """Reject transient full-frame humans (e.g. cricket players) while keeping real persistent corner webcams."""
    if not ci or not ci.get("cam"):
        return False
    x, y, w, h = ci["cam"]
    hits = int(ci.get("hits") or 0)
    edge_x = (x <= 0.04) or (x + w >= 0.96)
    edge_y = (y <= 0.04) or (y + h >= 0.96)
    if ci2 is not None:
        if not ci2.get("cam"):
            return False
        x2, y2, _, _ = ci2["cam"]
        hits2 = int(ci2.get("hits") or 0)
        return (
            abs(x - x2) <= 0.16
            and abs(y - y2) <= 0.16
            and (hits + hits2) >= 12
            and (edge_x or edge_y)
        )
    return hits >= 7 and (edge_x or edge_y)


def _keyword_baseline_plan(title: str, cam_info: dict | None, interview_info: dict | None = None) -> dict:
    low = (title or "").lower()
    has_cricket = any(k in low for k in ("cricket", "ipl", "t20", "wicket", "virat", "rohit", "dhoni", "ashwin", "test match", "odi", "sky sports"))
    has_podcast_word = any(k in low for k in ("podcast", "jre", "joe rogan"))
    is_interview = bool(re.search(r"\b(interview|meets|conversation|talk\s*show|sit[\s-]*down|q\s*&\s*a|one\s*on\s*one)\b", low))

    if is_interview and not has_podcast_word:
        prof = "podcast"
        cat = "Cricket" if has_cricket else "Highlights"
        lay, foc, sty, zoom, tight = "podcast_cut", ("viral" if has_cricket else "trending"), "bold", False, False
        why = "Opposite-seating interview/dialogue detected; shifting full-screen 9:16 camera dynamically to the active speaker."
    elif has_cricket:
        prof, cat, lay, foc, sty, zoom, tight = "cricket", "Cricket", "crop", "viral", "bold", True, False
        why = "Cricket match visuals/keywords detected; using HoldMove auto-tracking crop & punch-in zoom."
    elif any(k in low for k in ("podcast", "interview", "debate", "jre", "talk show", "conversation")):
        prof, cat, lay, foc, sty, zoom, tight = "podcast", "Highlights", "podcast", "trending", "bold", True, True
        why = "Podcast/discussion detected; stacking hosts vertically and tightening silent pauses."
    elif any(k in low for k in ("movie", "film", "trailer", "cinema", "scene", "dialogue", "bollywood", "hollywood", "web series")):
        prof, cat, lay, foc, sty, zoom, tight = "movies", "Movies", "crop", "trending", "classic", True, False
        why = "Cinema/film footage detected; using dynamic 9:16 crop preserving full pacing without cutting ambience."
    elif any(k in low for k in ("football", "soccer", "nba", "ufc", "f1", "formula", "match", "goals", "highlights")):
        prof, cat, lay, foc, sty, zoom, tight = "sports", "Highlights", "crop", "viral", "bold", True, False
        why = "Sports highlights detected; using HoldMove dynamic vertical tracking."
    elif any(k in low for k in ("gta", "minecraft", "valorant", "fortnite", "apex", "csgo", "cs2", "cod", "gaming", "gameplay", "steal", "speedrun", "mrbeast")):
        is_collab = bool(re.search(r"(\bft\.?|\bfeat\.?|\bw/|\bvs\.?)", low))
        if is_collab:
            prof, cat, lay, foc, sty, zoom, tight = "gaming", "Gaming", "duo_split", "gaming", "bold", True, False
            why = "Gaming collaboration detected; stacking both co-streamers over gameplay."
        else:
            prof, cat, lay, foc, sty, zoom, tight = "gaming", "Gaming", "split", "gaming", "bold", True, False
            why = "Gaming gameplay detected; stacking streamer facecam with vertical action below."
    else:
        prof, cat, lay, foc, sty, zoom, tight = "highlights", "Highlights", "crop", "viral", "bold", True, False
        why = "General highlight mode with HoldMove 9:16 tracking and peak zoom."

    if cam_info:
        if cam_info.get("is_duo_cam"):
            prof, cat, lay, foc = "gaming", "Gaming", "duo_split", "gaming"
            why = "Detected 2 co-streamers sharing a corner webcam; selected Duo Split so neither face is cropped."
        elif cam_info.get("cam") and prof in ("gaming", "highlights", "just-chatting"):
            prof, cat, lay, foc = "gaming", "Gaming", "split", "gaming"
            why = f"Detected persistent corner webcam at {cam_info['cam']}; using Split cam + action layout."
        elif (
            prof in ("highlights", "podcast", "just-chatting")
            and int(cam_info.get("hits") or 0) >= 8
            and (cam_info.get("speaker2", 0.5) - cam_info.get("speaker1", 0.5)) > 0.25
            and not cam_info.get("is_duo_cam")
        ):
            prof, cat, lay, tight = "podcast", "Highlights", "podcast", True
            why = "Detected 2 separated speakers; stacking Speaker A & B with silence tightening."

    if interview_info and interview_info.get("opposite_interview") and not (cam_info and cam_info.get("is_duo_cam")):
        if prof in ("cricket", "sports", "highlights", "podcast", "just-chatting") and not (cam_info and cam_info.get("cam")):
            prof = "podcast"
            lay = "podcast_cut"
            zoom = False
            why = "Detected opposite-facing speakers / single-person close-ups; using Active-Speaker Shift (podcast_cut)."

    return {
        "profile": prof, "category": cat, "layout": lay, "focus": foc,
        "style": sty, "reaction_zoom": zoom, "tighten": tight, "reason": why,
        "cam": ",".join(str(x) for x in cam_info["cam"]) if (cam_info and cam_info.get("cam")) else "auto",
        "cam_info": cam_info or {},
        "interview_info": interview_info or {},
        "ai_model": "cv+keywords",
        "ai_status": "fallback",
    }


def _find_cached_vod(url: str) -> Path | None:
    m = re.search(r"(?:v=|youtu\.be/|videos/)([\w-]{6,})", url or "")
    if not m:
        return None
    rec_d = Path(__file__).resolve().parent / "rec"
    if not rec_d.exists():
        return None
    for f in sorted(rec_d.glob(f"vod_{m.group(1)}.*")):
        if f.suffix.lower() in (".mp4", ".mkv", ".webm") and f.stat().st_size > 100_000:
            return f
    return None


def _load_or_fetch_url_meta(url: str, cache_video: Path | None = None) -> dict:
    """Resolve YouTube/Twitch title + creator identity cleanly and cache sidecar .meta.json next to local VOD."""
    if not url or url.startswith("-"):
        return {}
    sidecar: Path | None = None
    if cache_video is not None:
        sidecar = cache_video.with_suffix(".meta.json")
        if sidecar.exists():
            try:
                saved = json.loads(sidecar.read_text(encoding="utf-8"))
                if isinstance(saved, dict) and saved.get("title"):
                    return saved
            except (OSError, ValueError):
                pass
    try:
        import hype_signals
        meta = hype_signals._yt_info_json(url, timeout=25)
    except Exception:
        meta = {}
    if not meta:
        return {}
    uid = str(meta.get("uploader_id") or "").lstrip("@").strip()
    uname = str(meta.get("uploader") or meta.get("channel") or uid).strip()
    clean = {
        "title": str(meta.get("title") or "").strip(),
        "creator_id": _norm_creator_id(uid or uname or str(meta.get("channel_id") or "")),
        "creator_name": uname,
        "channel_url": str(meta.get("uploader_url") or meta.get("channel_url") or "").strip(),
        "thumbnail": str(meta.get("thumbnail") or "").strip(),
    }
    if sidecar is not None and clean.get("title"):
        try:
            sidecar.write_text(json.dumps(clean, indent=2, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
    return clean


def auto_direct_video(
    video_path: Path | None = None,
    url: str = "",
    api_key: str | None = None,
    title_hint: str = "",
    model: str = "",
) -> dict:
    """
    Inspect a local video or remote stream/VOD URL using fast dual-window OpenCV geometry + metadata +
    Gemini Flash Vision (with automatic fallback across active Flash models), returning validated settings.
    """
    import base64
    import urllib.error

    if (video_path is None or not video_path.exists()) and url:
        video_path = _find_cached_vod(url)

    title = (title_hint or (video_path.stem if video_path else "") or "").strip()
    frames_b64: list[str] = []
    cam_info: dict | None = None
    interview_info: dict | None = None
    creator_meta: dict[str, str] = {"creator_id": "", "creator_name": "", "channel_url": ""}

    # Always preserve real VOD title & creator identity even when the mp4 is already cached locally
    url_meta = _load_or_fetch_url_meta(url, cache_video=video_path)
    if url_meta:
        if url_meta.get("title"):
            title = url_meta["title"]
        for k in ("creator_id", "creator_name", "channel_url"):
            if url_meta.get(k):
                creator_meta[k] = url_meta[k]

    if video_path and video_path.exists():
        try:
            r_dur = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(video_path)],
                capture_output=True, text=True, timeout=8,
            )
            dur = float((r_dur.stdout or "0").strip().splitlines()[0])
        except Exception:
            dur = 30.0
        dur = max(dur, 4.0)
        try:
            import framing_engine
            t1 = min(max(2.0, dur * 0.22), 600.0, max(2.0, dur - 14.0))
            ci1 = framing_engine.detect_webcam_and_dual(video_path, t1, min(12.0, dur - t1), 0.36)
            ci2 = None
            if dur >= 40.0:
                t2 = min(max(t1 + 16.0, dur * 0.55), 2200.0, max(2.0, dur - 14.0))
                if t2 > t1 + 5.0 and dur - t2 >= 4.0:
                    ci2 = framing_engine.detect_webcam_and_dual(video_path, t2, min(12.0, dur - t2), 0.36)
            if ci1 and ci1.get("cam") and ci2 and _is_persistent_corner_cam(ci1, ci2):
                cam_info = ci1 if not (ci2.get("is_duo_cam") and not ci1.get("is_duo_cam")) else ci2
            elif ci1 and _is_persistent_corner_cam(ci1, None if dur >= 40.0 else None):
                cam_info = ci1
            elif ci2 and _is_persistent_corner_cam(ci2):
                cam_info = ci2
            if not (cam_info and cam_info.get("is_duo_cam")):
                t_iv = min(max(2.0, dur * 0.10), max(2.0, dur - 18.0))
                interview_info = framing_engine.detect_interview_geometry(video_path, t_iv, min(18.0, dur - t_iv))
        except Exception:
            cam_info = None
            interview_info = None
        if dur > 180.0:
            raw_ts = (dur * 0.18, dur * 0.45, dur * 0.72)
        else:
            raw_ts = (dur * 0.12, dur * 0.48, dur * 0.78)
        sample_ts: list[float] = []
        for t0 in raw_ts:
            clamped = round(min(dur - 0.8, max(0.8, t0)), 2)
            if not sample_ts or abs(clamped - sample_ts[-1]) >= 0.8:
                sample_ts.append(clamped)
        with tempfile.TemporaryDirectory() as td:
            for idx, t0 in enumerate(sample_ts):
                out_jpg = Path(td) / f"f{idx}.jpg"
                try:
                    subprocess.run(
                        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-noaccurate_seek", "-ss", f"{t0:.2f}",
                         "-i", str(video_path), "-frames:v", "1", "-vf", "scale=640:-2", "-q:v", "3", str(out_jpg)],
                        capture_output=True, timeout=20,
                    )
                except Exception:
                    continue
                if out_jpg.exists() and out_jpg.stat().st_size > 200:
                    frames_b64.append(base64.b64encode(out_jpg.read_bytes()).decode())
    elif url_meta.get("thumbnail", "").startswith("http"):
        # Remote-only fast inspect using video thumbnail when VOD hasn't been downloaded yet
        try:
            req = urllib.request.Request(url_meta["thumbnail"], headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=8) as r:
                raw_img = r.read(600_000)
            if len(raw_img) > 300:
                frames_b64.append(base64.b64encode(raw_img).decode())
        except Exception:
            pass

    plan = _keyword_baseline_plan(title, cam_info, interview_info=interview_info)
    plan.update({k: v for k, v in creator_meta.items() if v})
    if url_meta.get("title"):
        plan["video_title"] = url_meta["title"]
    elif title:
        plan["video_title"] = title
    dna_ctx = ""
    dna_hit: dict | None = None
    for cand in (creator_meta.get("creator_id"), creator_meta.get("creator_name"), title_hint, url):
        if not cand:
            continue
        txt = creator_context_text(cand)
        if txt:
            dna_ctx = txt
            kb = load_creator_kb()
            cid_hit = _norm_creator_id(cand)
            if cid_hit in kb.get("creators", {}) and isinstance(kb["creators"][cid_hit].get("dna"), dict):
                dna_hit = kb["creators"][cid_hit]["dna"]
            break
    if dna_hit:
        plan["creator_dna"] = {
            "acting_style": dna_hit.get("acting_style", ""),
            "speaking_style": dna_hit.get("speaking_style", ""),
            "catchphrases": (dna_hit.get("catchphrases") or [])[:6],
            "top_viral_formats": (dna_hit.get("top_viral_formats") or [])[:3],
            "best_clip_len_s": dna_hit.get("best_clip_len_s", 32),
        }

    gem = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "") if api_key is None else api_key
    seg = SemanticSegmenter(gem, model=model or DEFAULT_GEMINI_MODEL)
    if not seg.is_available() or (not frames_b64 and len(title) < 5):
        plan["ai_status"] = "no_api_key" if not seg.is_available() else "insufficient_context"
        plan["category"] = str(plan["category"]).lower()
        return plan

    cv_parts = []
    if cam_info:
        cv_parts.append(f"corner_cam={cam_info.get('cam')}, is_duo_cam={cam_info.get('is_duo_cam')}, speaker1={cam_info.get('speaker1')}, speaker2={cam_info.get('speaker2')}")
    if interview_info and interview_info.get("opposite_interview"):
        cv_parts.append(
            f"opposite_interview=True (profile_hits={interview_info.get('prof_hits', 0)}, "
            f"left_x={interview_info.get('left_x')}, right_x={interview_info.get('right_x')}, "
            f"closeups={interview_info.get('has_closeups')}; DO NOT stack top+bottom)"
        )
    if dna_ctx:
        cv_parts.append(f"creator_dna=({dna_ctx[:400]})")
    cv_desc = " | ".join(cv_parts) or "none"

    prompt_txt = AUTO_DIRECT_PROMPT.format(title=title or "unknown video", cv_hints=cv_desc)
    parts = [{"text": prompt_txt}] + [{"inline_data": {"mime_type": "image/jpeg", "data": im}} for im in frames_b64[:4]]
    last_err = ""
    for m_name in gemini_model_chain(model):
        url_ep = f"https://generativelanguage.googleapis.com/v1beta/models/{m_name}:generateContent"
        body = {
            "contents": [{"parts": parts}],
            "generationConfig": {"temperature": 0.15, "response_mime_type": "application/json", "thinkingConfig": {"thinkingBudget": 0}},
        }
        for _attempt in range(2):
            try:
                req = urllib.request.Request(url_ep, data=json.dumps(body).encode(), headers={"x-goog-api-key": gem, "Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=18) as r:
                    resp = json.loads(r.read().decode("utf-8", "replace"))
                cand_parts = ((resp.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
                raw_txt = "".join(p.get("text", "") for p in cand_parts if not p.get("thought"))
                ai = _extract_json_obj(raw_txt)
                if ai:
                    if ai.get("profile") in _VALID_PROFILES:
                        plan["profile"] = ai["profile"]
                    cat = str(ai.get("category") or "").strip().lower()
                    if cat in ("gaming", "cricket", "movies", "highlights"):
                        plan["category"] = cat
                    if ai.get("layout") in _VALID_LAYOUTS:
                        plan["layout"] = ai["layout"]
                    if ai.get("focus") in _VALID_FOCUS:
                        plan["focus"] = ai["focus"]
                    if ai.get("style") in _VALID_STYLES:
                        plan["style"] = ai["style"]
                    if isinstance(ai.get("reaction_zoom"), bool):
                        plan["reaction_zoom"] = ai["reaction_zoom"]
                    if isinstance(ai.get("tighten"), bool):
                        plan["tighten"] = ai["tighten"]
                    if ai.get("reason"):
                        plan["reason"] = str(ai["reason"]).strip()[:200]
                    # Enforce measured 2-person corner webcam safety for gaming/just-chatting
                    if cam_info and cam_info.get("is_duo_cam") and plan["profile"] in ("gaming", "just-chatting", "highlights", "irl") and plan["layout"] in ("crop", "split", "podcast"):
                        plan["layout"] = "duo_split"
                    # Enforce Active-Speaker Shift (podcast_cut) when CV confirms opposite-seating interview / close-up alternation
                    is_title_iv = bool(re.search(r"\b(interview|meets|conversation|talk\s*show|sit[\s-]*down)\b", title or "", re.I))
                    if (
                        ((interview_info and interview_info.get("opposite_interview")) or is_title_iv)
                        and not (cam_info and cam_info.get("is_duo_cam"))
                        and (plan["layout"] == "podcast_cut" or (plan["layout"] in ("podcast", "crop") and (plan["profile"] == "podcast" or is_title_iv)))
                    ):
                        plan["layout"] = "podcast_cut"
                        plan["reaction_zoom"] = False
                        plan["profile"] = "podcast"
                        if plan["category"] == "highlights" and any(k in (title or "").lower() for k in ("cricket", "ipl", "kohli", "virat", "dhoni", "rohit", "sky sports")):
                            plan["category"] = "cricket"
                    plan["ai_model"] = m_name
                    plan["ai_status"] = "vision_ok"
                    plan["category"] = str(plan["category"]).lower()
                    return plan
                last_err = f"{m_name}:empty_json"
                break
            except urllib.error.HTTPError as e:
                detail = ""
                try:
                    detail = e.read().decode("utf-8", "replace")[:160]
                except Exception:
                    pass
                gc = body.get("generationConfig", {})
                if e.code == 400 and "thinkingConfig" in gc:
                    gc.pop("thinkingConfig", None)
                    continue
                last_err = f"{m_name}:HTTP_{e.code}"
                if e.code in (401, 403):
                    plan["ai_status"] = f"auth_error ({last_err})"
                    plan["category"] = str(plan["category"]).lower()
                    return plan
                break
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last_err = f"{m_name}:{type(e).__name__}"
                # If network/DNS is unreachable offline, fail fast without spinning all fallback models
                if isinstance(e, urllib.error.URLError) and "getaddrinfo" in str(e).lower():
                    plan["ai_status"] = f"offline ({last_err})"
                    plan["category"] = str(plan["category"]).lower()
                    return plan
                break
            except Exception as e:
                last_err = f"{m_name}:{type(e).__name__}"
                break

    if last_err:
        plan["ai_status"] = f"fallback ({last_err})"
    plan["category"] = str(plan["category"]).lower()
    return plan
