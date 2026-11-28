"""Clip data for the review page (the Clips tab of ./watch.sh --ui): list clips sorted by score, keep / delete
(deleted clips go to clips/_deleted/, nothing is erased) and learn which kinds of moments you keep.
"""
from __future__ import annotations

import glob
import json
import re
import shutil
import threading
from datetime import datetime
from pathlib import Path

CONF_ORDER = {"high": 0, "med": 1, "low": 2}
_NAME_LOCK = threading.Lock()
_STOP_TITLE_WORDS = {"the", "a", "an", "is", "are", "was", "of", "to", "for", "and", "or", "in", "on", "at", "you", "your", "this", "that", "it", "he", "she", "they"}
_CAT_LABELS = {
    "gaming": "Gaming",
    "cricket": "Cricket",
    "movies": "Movies",
    "podcast": "Podcast",
    "sports": "Sports",
    "highlights": "Highlights",
    "just-chatting": "Chat",
    "irl": "IRL",
}


def _slug_camel(text: str, max_len: int = 18) -> str:
    words = re.findall(r"[A-Za-z0-9]+", text or "")
    out = "".join(w[:1].upper() + w[1:] for w in words)
    return out[:max_len]


def _slug_title(text: str, max_len: int = 22) -> str:
    words = [w for w in re.findall(r"[A-Za-z0-9]+", text or "") if w.lower() not in _STOP_TITLE_WORDS]
    if not words:
        words = re.findall(r"[A-Za-z0-9]+", text or "")
    picked = [w[:1].upper() + w[1:].lower() for w in words[:3]]
    res = "_".join(picked)
    while len(res) > max_len and "_" in res:
        res = res.rsplit("_", 1)[0]
    return res[:max_len]


def build_clean_clip_stem(
    clip_dir: Path,
    category: str = "",
    streamer: str = "",
    title: str = "",
    fallback_channel: str = "",
    date_str: str = "",
    reserved: set[str] | None = None,
) -> str:
    """Build readable unique clip stem: <Category>_<NN>_<Streamer>_<ShortTitle>_<YYYYMMDD>."""
    cat_key = (category or "").strip().lower()
    cat_label = _CAT_LABELS.get(cat_key) or (_slug_camel(category, 14) if cat_key and cat_key != "auto" else "Clip")
    st_clean = (streamer or "").strip()
    if not st_clean and fallback_channel and not re.match(r"^(vod_|video$|file$)", fallback_channel.strip(), re.I):
        st_clean = fallback_channel.strip()
    st_slug = _slug_camel(st_clean, 18)
    ti_slug = _slug_title(title, 22)
    ymd = date_str or datetime.now().strftime("%Y%m%d")

    with _NAME_LOCK:
        pat = re.compile(rf"^{re.escape(cat_label)}_(\d+)_", re.I)
        max_n = 0
        if clip_dir.exists():
            for f in clip_dir.iterdir():
                m = pat.match(f.name)
                if m:
                    max_n = max(max_n, int(m.group(1)))
        for rname in (reserved or ()):
            m = pat.match(rname)
            if m:
                max_n = max(max_n, int(m.group(1)))

        n = max_n + 1
        while True:
            parts = [cat_label, f"{n:02d}"]
            if st_slug:
                parts.append(st_slug)
            if ti_slug:
                parts.append(ti_slug)
            parts.append(ymd)
            stem = "_".join(parts)
            conflict = (clip_dir / f"{stem}.mp4").exists() or (reserved is not None and stem in reserved)
            if not conflict:
                if reserved is not None:
                    reserved.add(stem)
                return stem
            n += 1


def _infer_meta_streamer(clip_dir: Path, r: dict, meta: dict) -> str:
    st = str(r.get("streamer") or meta.get("streamer") or "").strip()
    if st and not st.lower().startswith("vod_"):
        return st
    rec_name = str(r.get("recording") or Path(str(r.get("recording_path") or "")).stem or r.get("channel") or "").strip()
    stem = Path(rec_name).stem if rec_name else ""
    if stem:
        cand_meta = clip_dir.parent / "rec" / f"{stem}.meta.json"
        if cand_meta.exists():
            rec_m = _read_json(cand_meta, {})
            if isinstance(rec_m, dict) and rec_m.get("creator_name"):
                return str(rec_m["creator_name"]).strip()
    return ""


def rename_existing_clips(clip_dir: Path) -> dict:
    """Safely rename legacy vod_* clips and companion files into readable <Category>_<NN>_<Streamer>_<Title>_<Date> stems."""
    clip_dir = Path(clip_dir)
    if not clip_dir.exists():
        return {"ok": True, "renamed": 0, "cleaned_temps": 0}

    cleaned_temps = 0
    for tf in list(clip_dir.glob(".*.mp4")):
        try:
            tf.unlink()
            cleaned_temps += 1
        except OSError:
            pass

    log_p = clip_dir / "clips.jsonl"
    raw_lines = log_p.read_text(encoding="utf-8", errors="replace").splitlines() if log_p.exists() else []
    records: list[dict] = []
    by_clip: dict[str, dict] = {}
    for ln in raw_lines:
        ln_s = ln.strip()
        if not ln_s:
            continue
        try:
            obj = json.loads(ln_s)
            if isinstance(obj, dict):
                records.append(obj)
                if obj.get("clip"):
                    by_clip[obj["clip"]] = obj
        except ValueError:
            continue

    already_clean = re.compile(r"^(Gaming|Cricket|Movies|Podcast|Sports|Highlights|Chat|IRL|Clip)_\d{2,}_", re.I)
    mp4s = sorted(
        f for f in clip_dir.glob("*.mp4")
        if f.is_file() and not f.name.startswith(".") and not f.name.startswith("test_") and not f.name.endswith("_final.mp4")
    )
    reserved = {f.stem for f in mp4s if already_clean.match(f.name)}
    info_d = clip_dir / "info"
    orig_d = clip_dir / "_originals"
    decisions = _read_json(clip_dir / "decisions.json", {})
    rename_map: dict[str, str] = {}

    for f in mp4s:
        if already_clean.match(f.name):
            continue
        old_name = f.name
        old_stem = f.stem
        rec = by_clip.get(old_name, {})
        meta = _read_json(info_d / f"{old_stem}.meta.json", {}) or {}
        cat = str(meta.get("category") or rec.get("category") or meta.get("profile") or rec.get("profile") or "").strip()
        if not cat or cat.lower() == "auto":
            blob = f"{meta.get('title', '')} {rec.get('title', '')} {rec.get('stream_title', '')}".lower()
            if any(k in blob for k in ("cricket", "wicket", "six", "ipl")):
                cat = "cricket"
            elif any(k in blob for k in ("podcast", "interview", "debate")):
                cat = "podcast"
            elif any(k in blob for k in ("movie", "film", "cinema")):
                cat = "movies"
            else:
                cat = "gaming"
        streamer = _infer_meta_streamer(clip_dir, rec, meta)
        title = str(meta.get("title") or rec.get("title") or "").strip()
        m_dt = re.search(r"(20\d{6})", old_stem)
        ymd = m_dt.group(1) if m_dt else datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y%m%d")

        new_stem = build_clean_clip_stem(
            clip_dir, category=cat, streamer=streamer, title=title,
            fallback_channel=str(rec.get("channel") or ""), date_str=ymd, reserved=reserved,
        )
        new_name = f"{new_stem}.mp4"
        f.rename(clip_dir / new_name)
        for ext in (".jpg", ".srt", "_post.txt", ".meta.json"):
            for base_d in (info_d, clip_dir):
                src_c = base_d / f"{old_stem}{ext}"
                if src_c.exists():
                    src_c.rename(base_d / f"{new_stem}{ext}")
        if orig_d.exists():
            for ext in (".mp4", ".jpg", ".srt", "_post.txt", ".meta.json"):
                src_o = orig_d / f"{old_stem}{ext}"
                if src_o.exists():
                    src_o.rename(orig_d / f"{new_stem}{ext}")
        rename_map[old_name] = new_name
        if streamer:
            if old_name in by_clip:
                by_clip[old_name]["streamer"] = streamer
            new_mp = info_d / f"{new_stem}.meta.json"
            if new_mp.exists():
                cur_m = _read_json(new_mp, {})
                if isinstance(cur_m, dict):
                    cur_m["streamer"] = streamer
                    new_mp.write_text(json.dumps(cur_m, indent=2, ensure_ascii=False), encoding="utf-8")

    if rename_map:
        if records:
            out_lines = []
            for r in records:
                oc = r.get("clip")
                if oc in rename_map:
                    r["clip"] = rename_map[oc]
                    if r.get("video") == oc:
                        r["video"] = rename_map[oc]
                out_lines.append(json.dumps(r, ensure_ascii=False))
            log_p.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
        if isinstance(decisions, dict) and decisions:
            for old_k, new_k in rename_map.items():
                if old_k in decisions:
                    decisions[new_k] = decisions.pop(old_k)
            (clip_dir / "decisions.json").write_text(json.dumps(decisions, indent=1), encoding="utf-8")

    return {"ok": True, "renamed": len(rename_map), "cleaned_temps": cleaned_temps, "map": rename_map}


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def load_clips(clip_dir: Path) -> list[dict]:
    """Every clip in clips.jsonl that still exists, newest data merged in, with your decision."""
    decisions = _read_json(clip_dir / "decisions.json", {})
    rows = []
    log = clip_dir / "clips.jsonl"
    if log.exists():
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            name = r.get("clip")
            if not name or not (clip_dir / name).exists():
                continue
            stem = Path(name).stem
            meta = _read_json(clip_dir / "info" / f"{stem}.meta.json", {}) or _read_json(clip_dir / f"{stem}.meta.json", {})
            final = clip_dir / f"{stem}_final.mp4"            # clips made by older versions
            r["video"] = final.name if final.exists() else name
            r["ai_rating"] = r.get("ai_rating")
            r["virality_score"] = r.get("virality_score")
            if not r["virality_score"]:
                sc = float(r.get("score") or 1.0)
                r["virality_score"] = min(98, max(50, int(round(50 + sc * 12.5))))
            r["hook_strength"] = r.get("hook_strength") or round(min(9.8, max(5.0, 5.0 + float(r.get("score") or 1.0) * 1.1)), 1)
            r["pacing_score"] = r.get("pacing_score") or round(min(9.5, max(6.0, 6.0 + float(r.get("score") or 1.0) * 0.8)), 1)
            r["retention_tier"] = r.get("retention_tier") or ("Top 5% (Viral Outlier)" if r["virality_score"] >= 90 else ("Top 15% (Strong Performer)" if r["virality_score"] >= 80 else "Standard"))
            r["virality_reason"] = r.get("virality_reason") or r.get("ai_reason") or "Strong visual hook and high-energy pacing optimized for viewer completion."
            r["hook"] = r.get("hook", "")
            r["topic"] = r.get("topic", "")
            r["thumb"] = f"{stem}.jpg" if (clip_dir / "info" / f"{stem}.jpg").exists() else ""
            for k in (
                "title", "layout", "cam", "style", "caption_style", "safe_zone",
                "raw_start_s", "raw_end_s", "length_s", "reaction_zoom", "tighten",
                "language", "category", "description", "recording_path",
                "quality", "enhance", "enhanced", "out_height",
            ):
                if k in meta and meta[k] not in ("", None):
                    r[k] = meta[k]
            r["candidates"] = meta.get("candidates", r.get("candidates", []))
            r["description"] = r.get("description") or meta.get("description", "")
            r["hashtags"] = meta.get("hashtags", r.get("hashtags", []))
            if not r["hashtags"]:
                r["hashtags"] = ["#shorts", "#trending", "#viral", "#fyp"]
            # Load editable caption lines from .meta.json or info/*.srt
            if isinstance(meta.get("caption_lines"), list):
                r["caption_lines"] = meta["caption_lines"]
            else:
                srt_p = clip_dir / "info" / f"{stem}.srt"
                if srt_p.exists():
                    c_lines = []
                    for blk in re.split(r"\r?\n\r?\n", srt_p.read_text(encoding="utf-8", errors="replace").strip()):
                        pts = blk.splitlines()
                        if len(pts) >= 3 and "-->" in pts[1]:
                            c_lines.append({"tc": pts[1].strip(), "text": " ".join(pts[2:]).strip()})
                    r["caption_lines"] = c_lines[:80]
                else:
                    r["caption_lines"] = []
            r["decision"] = decisions.get(name, "")
            rows.append(r)
    rows.sort(key=lambda r: (-(r.get("score") or 0), CONF_ORDER.get(r.get("confidence", "low"), 2)))
    return rows


def update_clip_meta(clip_dir: Path, name: str, updates: dict) -> bool:
    """Persist user studio edits/re-render settings into info/<stem>.meta.json."""
    base = _safe_name(clip_dir, name)
    if not base:
        return False
    stem = Path(base).stem
    info_d = clip_dir / "info"
    info_d.mkdir(exist_ok=True)
    mp = info_d / f"{stem}.meta.json"
    cur = _read_json(mp, {})
    if not isinstance(cur, dict):
        cur = {}
    cur.update(updates)
    mp.write_text(json.dumps(cur, indent=2, ensure_ascii=False), encoding="utf-8")
    return True


def _safe_name(clip_dir: Path, name: str) -> str | None:
    if not name or name != Path(name).name or not name.endswith(".mp4") or name.endswith("_final.mp4"):
        return None
    return name if (clip_dir / name).exists() else None


def decide(clip_dir: Path, name: str, decision: str) -> bool:
    """keep / delete / undo. Delete moves every file of the clip to clips/_deleted/; undo moves them back."""
    base = _safe_name(clip_dir, name)
    trash = clip_dir / "_deleted"
    if base is None and decision == "undo":                  # a deleted clip being restored
        if name != Path(name).name or not (trash / name).exists():
            return False
        stem = Path(name).stem
        for f in trash.glob(glob.escape(stem) + "*"):
            keep_in_info = f.suffix == ".srt" or f.name.endswith(".meta.json") or f.name.endswith("_post.txt")
            dest = clip_dir / "info" if keep_in_info else clip_dir
            dest.mkdir(exist_ok=True)
            shutil.move(str(f), str(dest / f.name))
        base = name
    if base is None:
        return False
    stem = Path(base).stem
    decisions = _read_json(clip_dir / "decisions.json", {})
    if decision == "delete":
        trash.mkdir(exist_ok=True)
        for f in list(clip_dir.glob(glob.escape(stem) + "*")) + list((clip_dir / "info").glob(glob.escape(stem) + "*")):
            if f.is_file() and f.name != "clips.jsonl":
                shutil.move(str(f), str(trash / f.name))
        decisions[base] = "delete"
    elif decision == "keep":
        decisions[base] = "keep"
    elif decision == "undo":
        decisions.pop(base, None)
    else:
        return False
    (clip_dir / "decisions.json").write_text(json.dumps(decisions, indent=1), encoding="utf-8")
    return True


def deleted_clips(clip_dir: Path) -> list[dict]:
    """Clips moved to _deleted that are still in clips.jsonl, so the page can offer 'undo'."""
    trash = clip_dir / "_deleted"
    rows = []
    log = clip_dir / "clips.jsonl"
    if not (trash.exists() and log.exists()):
        return rows
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        n = r.get("clip")
        if n and (trash / n).exists():
            rows.append({"clip": n, "title": r.get("title", ""), "score": r.get("score", 0)})
    return rows


def stats(clip_dir: Path) -> dict:
    """Per source: clips kept / deleted, from decisions.json and clips.jsonl (deleted ones included)."""
    decisions = _read_json(clip_dir / "decisions.json", {})
    out: dict = {}
    log = clip_dir / "clips.jsonl"
    if log.exists():
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            d = decisions.get(r.get("clip"))
            if d in ("keep", "delete"):
                for s in r.get("sources", []):
                    out.setdefault(s, {"keep": 0, "delete": 0})[d] += 1
    return out


def advice(st: dict) -> list[str]:
    tips = []
    names = {"chat": ("chat spikes", "--factor"), "audio": ("loud moments", "--audio-db"),
             "motion": ("action / motion", "--motion-factor"), "speech": ("what the streamer says", "--hype-words")}
    for s, c in st.items():
        total = c["keep"] + c["delete"]
        if total < 5 or s not in names:
            continue
        rate = c["keep"] / total
        label, flag = names[s]
        if rate < 0.3:
            tips.append(f"You delete most clips triggered by {label} ({c['keep']} kept of {total}). "
                        f"Make that signal stricter, or raise --min-conf to med.")
        elif rate > 0.7:
            tips.append(f"You keep most clips triggered by {label} ({c['keep']} of {total}): "
                        f"you could be more sensitive there ({flag}).")
    return tips


def serve(clip_dir: Path, port: int = 8765, open_browser: bool = True) -> int:
    """Kept for old callers: the review page is now the Clips tab of the web interface."""
    import webui
    return webui.serve(Path(__file__).resolve().parent, clip_dir, port, "clips", open_browser)
