"""Creator DNA Engine: learns each YouTuber/streamer's speaking style, on-camera acting,
catchphrases, and highest-performing viral clip patterns from their channel history.
"""
from __future__ import annotations

import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import hype_signals
import viral_engine

DNA_CACHE_TTL_S = 7 * 24 * 3600

DNA_PROMPT = """You are a senior short-form viral producer analyzing a specific creator BEFORE clipping their streams/videos.
Study their top-performing videos/Shorts vs their average baseline videos, plus spoken transcripts from their top clips.

Creator: {display_name} ({channel_url})
Channel view stats: median={median_views:,} views | avg={avg_views:,} views | top={max_views:,} views

TOP PERFORMING / VIRAL VIDEOS & SHORTS (most views on this channel):
{top_videos}

BASELINE / AVERAGE PERFORMING VIDEOS (lower views, for contrast):
{baseline_videos}

SPOKEN TRANSCRIPTS FROM TOP CLIPS/VIDEOS:
{transcripts}

Distill a concise, concrete Creator DNA profile explaining HOW this creator acts, HOW they speak, WHAT specific catchphrases/trigger words precede clips, and WHAT gets them the most views.
Reply with JSON only in this exact schema:
{{
  "display_name": "{display_name}",
  "acting_style": "1 crisp sentence on how they behave on camera (chaos vs deadpan, physical reactions, duo banter, escalation)",
  "speaking_style": "1 crisp sentence on language mix (English/Hinglish/Hindi/etc.), vocal pace, tone, storytelling rhythm",
  "catchphrases": ["5 to 10 short spoken catchphrases or reaction words THIS creator actually uses that signal clip-worthy moments"],
  "top_viral_formats": ["2 to 4 patterns/topics/stakes that get 2x-10x more views than their channel median"],
  "hook_formulas": ["2 to 3 opening hook structures that grab attention in the first 3 seconds for this creator"],
  "avoid_patterns": ["1 to 2 boring/slow patterns that underperform for this creator"],
  "ideal_profile": "gaming|podcast|cricket|movies|highlights|just-chatting|irl|sports",
  "ideal_layout": "crop|split|basecam|half|duo_split|circle_cam|podcast|podcast_cut|blur|fit",
  "focus": "viral|trending|comedy|gaming",
  "best_clip_len_s": 32,
  "pre_s": 14,
  "post_s": 14,
  "tighten": false,
  "summary_one_liner": "1 sentence tactical blueprint for clipping this creator"
}}"""


def _read_env_gem_key(base_dir: Path | None = None) -> str:
    gem = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""
    if gem:
        return gem.strip()
    env_p = (base_dir or Path(__file__).resolve().parent) / ".env"
    try:
        for ln in env_p.read_text(encoding="utf-8", errors="ignore").splitlines():
            ln = ln.strip()
            if not ln or ln.startswith("#") or "=" not in ln:
                continue
            k, _, v = ln.partition("=")
            if k.strip() in ("GEMINI_API_KEY", "GOOGLE_API_KEY") and v.strip():
                return v.strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def normalize_channel_url(target: str) -> str:
    """Turn a handle ('@MrBeastGaming'), name, channel URL, or video URL into a normalized URL."""
    s = (target or "").strip().strip('"').strip("'")
    if not s:
        return ""
    if re.match(r"^https?://", s, re.I):
        return s
    if s.startswith("@"):
        return f"https://www.youtube.com/{s}"
    if "youtube.com/" in s or "youtu.be/" in s or "twitch.tv/" in s:
        return "https://" + s.lstrip("/")
    if not any(ch in s for ch in ("/", "\\", ".", ":")):
        return f"https://www.youtube.com/@{s}"
    return s


def _extract_handle_from_url(url: str) -> str:
    m = re.search(r"youtube\.com/(@[A-Za-z0-9._-]+)", url or "", re.I)
    if m:
        return m.group(1)
    m = re.search(r"twitch\.tv/([A-Za-z0-9_]+)", url or "", re.I)
    if m and m.group(1).lower() not in ("videos", "directory", "clip"):
        return m.group(1)
    return ""


def _is_watch_url(url: str) -> bool:
    return bool(re.search(r"(youtube\.com/watch|youtu\.be/|youtube\.com/shorts/|youtube\.com/live/|twitch\.tv/videos/)", url or "", re.I))


def _canonical_channel_url(meta: dict, fallback_url: str = "") -> str:
    for key in ("uploader_url", "channel_url"):
        val = str(meta.get(key) or "").strip()
        if val.startswith("http"):
            return val.rstrip("/")
    uid = str(meta.get("uploader_id") or "").strip()
    if uid.startswith("@"):
        return f"https://www.youtube.com/{uid}"
    cid = str(meta.get("channel_id") or "").strip()
    if cid.startswith("UC"):
        return f"https://www.youtube.com/channel/{cid}"
    return re.sub(r"/(videos|shorts|streams|featured)/?$", "", fallback_url.rstrip("/"), flags=re.I)


def resolve_creator_from_url(target: str, yt_dlp_bin: str | None = None) -> dict:
    """Resolve normalized creator_id, display_name, and canonical channel URL from a handle, channel, or watch URL."""
    url = normalize_channel_url(target)
    handle = _extract_handle_from_url(url)
    info = {
        "creator_id": viral_engine._norm_creator_id(handle.lstrip("@") or target),
        "display_name": handle or target.strip(),
        "channel_url": _canonical_channel_url({}, url),
        "video_title": "",
        "video_url": url if _is_watch_url(url) else "",
    }
    if not url:
        return info

    needs_probe = _is_watch_url(url) or (not handle and url.startswith("http"))
    if needs_probe:
        meta = hype_signals._yt_info_json(url, yt_dlp_bin=yt_dlp_bin, timeout=18)
        if meta:
            raw_id = str(meta.get("uploader_id") or "").lstrip("@").strip()
            disp = str(meta.get("uploader") or meta.get("channel") or raw_id or info["display_name"]).strip()
            cid = viral_engine._norm_creator_id(raw_id or disp or str(meta.get("channel_id") or ""))
            if cid:
                info["creator_id"] = cid
            if disp:
                info["display_name"] = disp
            ch_u = _canonical_channel_url(meta, url)
            if ch_u and not _is_watch_url(ch_u):
                info["channel_url"] = ch_u
            if meta.get("title"):
                info["video_title"] = str(meta["title"]).strip()
    elif handle:
        info["creator_id"] = viral_engine._norm_creator_id(handle.lstrip("@"))
        info["display_name"] = handle
    return info


def _ytdlp_cmd(yt_dlp_bin: str | None = None) -> list[str] | None:
    exe = yt_dlp_bin or hype_signals._find_ytdlp()
    if exe:
        return [exe]
    try:
        import yt_dlp  # noqa: F401
        return [sys.executable, "-m", "yt_dlp"]
    except ImportError:
        return None


def fetch_channel_playlist(
    url: str,
    max_items: int = 24,
    yt_dlp_bin: str | None = None,
    timeout: int = 35,
) -> list[dict]:
    """Fetch video/Shorts titles, view counts, and durations from a channel playlist without downloading video."""
    base = _ytdlp_cmd(yt_dlp_bin)
    if not base or not url:
        return []
    cmd = base + [
        "--flat-playlist",
        "--dump-json",
        "--no-warnings",
        "--ignore-errors",
        "--playlist-end",
        str(max(1, int(max_items))),
        url,
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return []
    out: list[dict] = []
    is_shorts_tab = "/shorts" in url.lower()
    for ln in (r.stdout or "").splitlines():
        ln = ln.strip()
        if not ln.startswith("{"):
            continue
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        title = str(d.get("title") or "").strip()
        if not title or title in ("[Private video]", "[Deleted video]"):
            continue
        vid_id = str(d.get("id") or "").strip()
        vurl = str(d.get("url") or d.get("webpage_url") or "").strip()
        if vurl and not vurl.startswith("http") and vid_id:
            vurl = f"https://www.youtube.com/shorts/{vid_id}" if is_shorts_tab else f"https://www.youtube.com/watch?v={vid_id}"
        elif not vurl and vid_id:
            vurl = f"https://www.youtube.com/shorts/{vid_id}" if is_shorts_tab else f"https://www.youtube.com/watch?v={vid_id}"
        views = d.get("view_count")
        try:
            views = int(views) if views is not None else 0
        except (TypeError, ValueError):
            views = 0
        dur = d.get("duration")
        try:
            dur = float(dur) if dur is not None else 0.0
        except (TypeError, ValueError):
            dur = 0.0
        out.append({
            "id": vid_id,
            "title": title,
            "url": vurl,
            "view_count": max(0, views),
            "duration": max(0.0, dur),
            "is_short": bool(is_shorts_tab or "/shorts/" in vurl.lower() or (0.0 < dur <= 65.0)),
            "uploader": str(d.get("uploader") or d.get("channel") or d.get("playlist_uploader") or "").strip(),
            "uploader_id": str(d.get("uploader_id") or d.get("playlist_uploader_id") or "").strip(),
        })
    return out


def fetch_channel_catalog(
    channel_url: str,
    max_items: int = 24,
    yt_dlp_bin: str | None = None,
) -> dict:
    """Scan both main channel videos AND YouTube Shorts tab so outlier analysis covers short & long formats."""
    base_url = re.sub(r"/(videos|shorts|streams|featured)/?$", "", (channel_url or "").rstrip("/"), flags=re.I)
    if not base_url:
        return {"entries": [], "display_name": "", "channel_url": ""}
    is_yt_chan = bool(re.search(r"youtube\.com/(@|channel/|c/|user/)", base_url, re.I))
    tabs = [f"{base_url}/videos", f"{base_url}/shorts"] if is_yt_chan else [base_url]

    merged: list[dict] = []
    seen_keys: set[str] = set()
    disp = ""
    per_tab = max(6, min(20, max_items))
    for turl in tabs:
        rows = fetch_channel_playlist(turl, max_items=per_tab, yt_dlp_bin=yt_dlp_bin)
        for row in rows:
            if not disp and row.get("uploader"):
                disp = row["uploader"]
            k = row.get("id") or row.get("url") or row.get("title")
            if not k or k in seen_keys:
                continue
            seen_keys.add(k)
            merged.append(row)
    return {"entries": merged, "display_name": disp, "channel_url": base_url}


def compute_channel_outliers(entries: list[dict], creator_hint: str = "") -> dict:
    """Identify which topics, titles, and durations outperform the channel's baseline views."""
    clean = [e for e in (entries or []) if e.get("title")]
    if not clean:
        plan = viral_engine._keyword_baseline_plan(creator_hint or "", None)
        return {
            "total_sampled": 0,
            "avg_views": 0,
            "median_views": 0,
            "max_views": 0,
            "viral_outliers": [],
            "baseline_samples": [],
            "top_performing_titles": [],
            "best_clip_len_s": 30,
            "fallback_profile": plan.get("profile", "highlights"),
            "fallback_layout": plan.get("layout", "crop"),
            "fallback_focus": plan.get("focus", "viral"),
            "fallback_tighten": bool(plan.get("tighten", False)),
        }

    with_views = [e for e in clean if int(e.get("view_count") or 0) > 0]
    pool = with_views if with_views else clean
    counts = sorted(int(e.get("view_count") or 0) for e in pool)
    med = int(statistics.median(counts)) if counts else 0
    avg = int(sum(counts) / max(len(counts), 1))
    mx = counts[-1] if counts else 0

    ranked = sorted(pool, key=lambda e: int(e.get("view_count") or 0), reverse=True)
    outliers: list[dict] = []
    for e in ranked[:6]:
        vc = int(e.get("view_count") or 0)
        ratio = round(vc / max(med, 1), 1) if med > 0 else 1.0
        outliers.append({
            "title": e["title"],
            "url": e.get("url", ""),
            "view_count": vc,
            "duration": float(e.get("duration") or 0.0),
            "is_short": bool(e.get("is_short")),
            "outlier_ratio": ratio,
        })

    mid_start = max(0, len(ranked) // 2)
    baseline = [
        {"title": e["title"], "view_count": int(e.get("view_count") or 0), "duration": float(e.get("duration") or 0.0)}
        for e in ranked[mid_start:mid_start + 5]
    ]

    short_durs = [float(o["duration"]) for o in outliers if o.get("is_short") and 8.0 <= float(o.get("duration") or 0.0) <= 65.0]
    if not short_durs:
        short_durs = [float(e.get("duration") or 0.0) for e in clean if e.get("is_short") and 8.0 <= float(e.get("duration") or 0.0) <= 65.0]
    best_len = int(round(max(18.0, min(58.0, statistics.median(short_durs))))) if short_durs else 32

    top_title_blob = " ".join(o["title"] for o in outliers[:5]) + " " + (creator_hint or "")
    plan = viral_engine._keyword_baseline_plan(top_title_blob, None)

    return {
        "total_sampled": len(clean),
        "avg_views": avg,
        "median_views": med,
        "max_views": mx,
        "viral_outliers": outliers,
        "baseline_samples": baseline,
        "top_performing_titles": [o["title"] for o in outliers[:5]],
        "best_clip_len_s": best_len,
        "fallback_profile": plan.get("profile", "highlights"),
        "fallback_layout": plan.get("layout", "crop"),
        "fallback_focus": plan.get("focus", "viral"),
        "fallback_tighten": bool(plan.get("tighten", False)),
    }


def clean_vtt_text(raw: str, max_chars: int = 1800) -> str:
    """Clean WebVTT subtitles by removing headers, timestamps, tags, and YouTube rolling duplicate lines."""
    if not raw:
        return ""
    lines_out: list[str] = []
    seen_recent: list[str] = []
    for raw_ln in raw.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        if ln.startswith(("WEBVTT", "Kind:", "Language:", "NOTE")):
            continue
        if "-->" in ln or re.match(r"^\d+$", ln):
            continue
        ln = re.sub(r"<[^>]+>", "", ln)
        ln = re.sub(r"\[[^\]]+\]", "", ln)
        ln = re.sub(r"\s+", " ", ln).strip()
        if not ln:
            continue
        if ln in seen_recent:
            continue
        seen_recent.append(ln)
        if len(seen_recent) > 4:
            seen_recent.pop(0)
        lines_out.append(ln)
        if sum(len(x) + 1 for x in lines_out) >= max_chars:
            break
    joined = " ".join(lines_out)
    return joined[:max_chars].strip()


def fetch_top_transcripts(
    video_urls: list[str],
    max_videos: int = 3,
    yt_dlp_bin: str | None = None,
    timeout_per_video: int = 18,
) -> list[dict]:
    """Fetch subtitle snippets (no video download) for top-performing clips/videos."""
    base = _ytdlp_cmd(yt_dlp_bin)
    if not base or not video_urls:
        return []
    targets = [u for u in video_urls if u and u.startswith("http")][:max_videos]
    if not targets:
        return []
    results: list[dict] = []
    with tempfile.TemporaryDirectory() as td:
        tmp_dir = Path(td)
        for idx, u in enumerate(targets):
            tmpl = str(tmp_dir / f"v{idx}_%(id)s.%(ext)s")
            cmd = base + [
                "--skip-download",
                "--write-auto-subs",
                "--write-subs",
                "--sub-langs",
                "en,en-orig,hi,hi-orig",
                "--sub-format",
                "vtt",
                "--no-warnings",
                "--ignore-errors",
                "-o",
                tmpl,
                u,
            ]
            try:
                subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_per_video)
            except (OSError, subprocess.SubprocessError):
                continue
            vtts = sorted(tmp_dir.glob(f"v{idx}_*.vtt"))
            if not vtts:
                continue
            txt = clean_vtt_text(vtts[0].read_text(encoding="utf-8", errors="ignore"))
            if txt:
                results.append({"url": u, "transcript": txt})
    return results


def _fallback_dna_from_stats(display_name: str, perf: dict) -> dict:
    """Deterministic Creator DNA summary when running offline or without a Gemini key."""
    prof = perf.get("fallback_profile") or "highlights"
    lay = perf.get("fallback_layout") or "crop"
    focus = perf.get("fallback_focus") or "viral"
    titles = perf.get("top_performing_titles") or []
    outliers = perf.get("viral_outliers") or []

    style_map = {
        "gaming": ("High-energy reactions, challenge escalation, and fast comedic bantering over gameplay.", "Fast reactive commentary with shock exclamations and hype callouts.", ["no way", "bro", "wait", "let's go", "clutch", "oh my god"]),
        "cricket": ("Intense match tension building up to wickets, appeals, and boundary celebrations.", "Urgent commentary buildup exploding on ball impact and wicket appeals.", ["out", "howzat", "bowled", "six", "caught", "lbw", "wicket"]),
        "podcast": ("Expressive conversational storytelling, probing questions, and punchline pauses.", "Natural conversational pacing with emphatic rhetorical hooks.", ["listen", "the truth is", "nobody knows", "wait hold on", "actually"]),
        "movies": ("Dramatic dialogue delivery, stare-downs, and high-stakes confrontations.", "Measured theatrical cadence rising into confrontations.", ["enough", "listen to me", "promise me", "never"]),
    }
    act, spk, phrases = style_map.get(
        prof,
        ("Dynamic on-camera presence anchored around surprise payoffs and emotional reactions.", "Punchy conversational pacing geared toward retention hooks.", ["no way", "watch this", "wait", "insane", "let's go"]),
    )
    formats = [f"{o['title']} ({o['outlier_ratio']}x views)" for o in outliers[:3] if o.get("title")]
    pre_s, post_s = (15, 18) if prof in ("cricket", "sports") else (14, 14)
    return {
        "display_name": display_name or "Unknown Creator",
        "acting_style": act,
        "speaking_style": spk,
        "catchphrases": phrases,
        "top_viral_formats": formats or (titles[:3] if titles else ["High-stakes highlight moments"]),
        "hook_formulas": ["Lead immediately with the visual stake or surprising question in second 0-3", "Contrast plan vs chaotic payoff"],
        "avoid_patterns": ["Slow unstructured setup without clear stakes"],
        "ideal_profile": prof if prof in viral_engine._VALID_PROFILES else "highlights",
        "ideal_layout": lay if lay in viral_engine._VALID_LAYOUTS else "crop",
        "focus": focus if focus in viral_engine._VALID_FOCUS else "viral",
        "best_clip_len_s": int(perf.get("best_clip_len_s") or 32),
        "pre_s": pre_s,
        "post_s": post_s,
        "tighten": False if prof in ("cricket", "sports") else bool(perf.get("fallback_tighten", False)),
        "summary_one_liner": f"{display_name or 'Creator'} performs best in {prof} mode with ~{perf.get('best_clip_len_s', 32)}s payoff clips.",
    }


def _summarize_dna_with_gemini(
    channel_meta: dict,
    perf: dict,
    transcripts: list[dict],
    api_key: str,
    model: str = "",
) -> tuple[dict, str]:
    """Use Gemini Flash chain to synthesize acting style, speech habits, and viral formats."""
    fallback = _fallback_dna_from_stats(channel_meta.get("display_name") or "", perf)
    if not api_key or len(api_key.strip()) < 20:
        return fallback, "no_api_key"
    if not perf.get("viral_outliers") and not transcripts:
        return fallback, "insufficient_channel_data"

    top_lines = "\n".join(
        f"- [{o.get('outlier_ratio', 1.0)}x median | {o.get('view_count', 0):,} views | {int(o.get('duration', 0))}s] {o['title']}"
        for o in (perf.get("viral_outliers") or [])[:6]
    ) or "(no top titles available)"
    base_lines = "\n".join(
        f"- [{b.get('view_count', 0):,} views | {int(b.get('duration', 0))}s] {b['title']}"
        for b in (perf.get("baseline_samples") or [])[:5]
    ) or "(none)"
    tr_lines = "\n\n".join(
        f"Clip {i + 1} ({t.get('url', '')}):\n{t.get('transcript', '')[:1200]}"
        for i, t in enumerate(transcripts[:3])
    ) or "(no subtitles returned; infer from titles and view outliers)"

    prompt = DNA_PROMPT.format(
        display_name=channel_meta.get("display_name") or "Creator",
        channel_url=channel_meta.get("channel_url") or "",
        median_views=int(perf.get("median_views") or 0),
        avg_views=int(perf.get("avg_views") or 0),
        max_views=int(perf.get("max_views") or 0),
        top_videos=top_lines,
        baseline_videos=base_lines,
        transcripts=tr_lines,
    )

    last_err = ""
    for m_name in viral_engine.gemini_model_chain(model):
        url_ep = f"https://generativelanguage.googleapis.com/v1beta/models/{m_name}:generateContent"
        body = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.2, "response_mime_type": "application/json", "thinkingConfig": {"thinkingBudget": 0}},
        }
        for _ in range(2):
            try:
                req = urllib.request.Request(
                    url_ep,
                    data=json.dumps(body).encode("utf-8"),
                    headers={"x-goog-api-key": api_key.strip(), "Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=22) as r:
                    resp = json.loads(r.read().decode("utf-8", "replace"))
                cand_parts = ((resp.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
                raw_txt = "".join(p.get("text", "") for p in cand_parts if not p.get("thought"))
                ai = viral_engine._extract_json_obj(raw_txt)
                if ai:
                    merged = dict(fallback)
                    for str_k in ("display_name", "acting_style", "speaking_style", "summary_one_liner"):
                        if str(ai.get(str_k) or "").strip():
                            merged[str_k] = str(ai[str_k]).strip()[:240]
                    for list_k, cap in (("catchphrases", 12), ("top_viral_formats", 5), ("hook_formulas", 4), ("avoid_patterns", 3)):
                        vals = ai.get(list_k)
                        if isinstance(vals, list):
                            cleaned = [str(x).strip() for x in vals if str(x).strip()]
                            if cleaned:
                                merged[list_k] = cleaned[:cap]
                    if ai.get("ideal_profile") in viral_engine._VALID_PROFILES:
                        merged["ideal_profile"] = ai["ideal_profile"]
                    if ai.get("ideal_layout") in viral_engine._VALID_LAYOUTS:
                        merged["ideal_layout"] = ai["ideal_layout"]
                    if ai.get("focus") in viral_engine._VALID_FOCUS:
                        merged["focus"] = ai["focus"]
                    for num_k, lo, hi in (("best_clip_len_s", 15, 60), ("pre_s", 8, 25), ("post_s", 8, 25)):
                        try:
                            v = int(round(float(ai[num_k])))
                            merged[num_k] = max(lo, min(hi, v))
                        except (KeyError, TypeError, ValueError):
                            pass
                    if isinstance(ai.get("tighten"), bool):
                        merged["tighten"] = False if merged["ideal_profile"] in ("cricket", "sports") else ai["tighten"]
                    return merged, f"gemini_ok:{m_name}"
                last_err = f"{m_name}:empty_json"
                break
            except urllib.error.HTTPError as e:
                gc = body.get("generationConfig", {})
                if e.code == 400 and "thinkingConfig" in gc:
                    gc.pop("thinkingConfig", None)
                    continue
                last_err = f"{m_name}:HTTP_{e.code}"
                if e.code in (401, 403):
                    return fallback, f"auth_error:{last_err}"
                break
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last_err = f"{m_name}:{type(e).__name__}"
                if isinstance(e, urllib.error.URLError) and "getaddrinfo" in str(e).lower():
                    return fallback, f"offline:{last_err}"
                break
            except Exception as e:
                last_err = f"{m_name}:{type(e).__name__}"
                break
    return fallback, f"fallback:{last_err or 'unknown'}"


def _is_fresh_dna(dna: dict | None, ttl_s: int = DNA_CACHE_TTL_S) -> bool:
    if not isinstance(dna, dict) or not dna.get("acting_style"):
        return False
    ts = float(dna.get("updated_epoch") or 0.0)
    return ts > 0 and (time.time() - ts) < ttl_s


def _save_dna_to_kb(
    creator_id: str,
    meta: dict,
    perf: dict,
    dna_core: dict,
    ai_status: str,
    kb_path: Path | None = None,
) -> dict:
    cid = viral_engine._norm_creator_id(creator_id)
    kb = viral_engine.load_creator_kb(kb_path)
    entry = kb["creators"].setdefault(cid, {
        "display_name": dna_core.get("display_name") or meta.get("display_name") or cid,
        "categories": [],
        "topics": [],
        "winning_hooks": [],
        "cam": "",
        "language": "",
        "updated_at": "",
    })
    disp = str(dna_core.get("display_name") or meta.get("display_name") or entry.get("display_name") or cid).strip()
    entry["display_name"] = disp
    if meta.get("channel_url"):
        entry["channel_url"] = meta["channel_url"]
    prof = dna_core.get("ideal_profile") or ""
    if prof:
        cur_c = [x for x in entry.get("categories", []) if x.lower() != prof.lower()]
        entry["categories"] = ([prof] + cur_c)[:6]
    for fmt in (dna_core.get("top_viral_formats") or [])[:4]:
        cur_t = [x for x in entry.get("topics", []) if x.lower() != fmt.lower()]
        entry["topics"] = ([fmt[:90]] + cur_t)[:12]

    dna_full = {
        **dna_core,
        "channel_url": meta.get("channel_url", ""),
        "avg_views": int(perf.get("avg_views") or 0),
        "median_views": int(perf.get("median_views") or 0),
        "max_views": int(perf.get("max_views") or 0),
        "total_sampled": int(perf.get("total_sampled") or 0),
        "top_performing_titles": perf.get("top_performing_titles") or [],
        "viral_outliers": perf.get("viral_outliers") or [],
        "ai_status": ai_status,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "updated_epoch": time.time(),
    }
    entry["dna"] = dna_full
    entry["updated_at"] = dna_full["updated_at"]
    viral_engine.save_creator_kb(kb, kb_path)
    return entry


def analyze_creator_dna(
    target: str,
    creator_hint: str = "",
    api_key: str | None = None,
    force: bool = False,
    kb_path: Path | None = None,
    max_items: int = 20,
    fetch_subs: bool = True,
    yt_dlp_bin: str | None = None,
    model: str = "",
) -> dict:
    """Analyze a YouTuber/streamer's top-performing uploads & transcripts and cache their Creator DNA."""
    meta = resolve_creator_from_url(target, yt_dlp_bin=yt_dlp_bin)
    cid = meta.get("creator_id") or viral_engine._norm_creator_id(creator_hint or target)
    if not cid:
        return {"ok": False, "error": "Provide a YouTube @handle, channel link, or video URL."}

    kb = viral_engine.load_creator_kb(kb_path)
    existing = kb.get("creators", {}).get(cid)
    if existing and not force and _is_fresh_dna(existing.get("dna")):
        return {
            "ok": True,
            "creator_id": cid,
            "display_name": existing.get("display_name") or cid,
            "channel_url": existing.get("channel_url") or meta.get("channel_url") or "",
            "dna": existing["dna"],
            "cached": True,
            "ai_status": existing["dna"].get("ai_status", "cached"),
        }

    catalog = fetch_channel_catalog(meta.get("channel_url") or "", max_items=max_items, yt_dlp_bin=yt_dlp_bin)
    if catalog.get("display_name") and (not meta.get("display_name") or meta["display_name"].startswith("@")):
        meta["display_name"] = catalog["display_name"]
    if catalog.get("channel_url"):
        meta["channel_url"] = catalog["channel_url"]

    perf = compute_channel_outliers(catalog.get("entries") or [], creator_hint=creator_hint or meta.get("display_name", ""))

    transcripts: list[dict] = []
    if fetch_subs and perf.get("viral_outliers"):
        # Prefer Shorts first for fast dense speech samples, then top outlier videos
        sorted_for_subs = sorted(
            perf["viral_outliers"],
            key=lambda o: (0 if o.get("is_short") else 1, -int(o.get("view_count") or 0)),
        )
        sub_urls = [o["url"] for o in sorted_for_subs if o.get("url")]
        transcripts = fetch_top_transcripts(sub_urls, max_videos=3, yt_dlp_bin=yt_dlp_bin)

    gem = _read_env_gem_key() if api_key is None else str(api_key)
    dna_core, ai_status = _summarize_dna_with_gemini(meta, perf, transcripts, gem, model=model)
    entry = _save_dna_to_kb(cid, meta, perf, dna_core, ai_status, kb_path=kb_path)
    return {
        "ok": True,
        "creator_id": cid,
        "display_name": entry.get("display_name") or cid,
        "channel_url": entry.get("channel_url") or meta.get("channel_url") or "",
        "dna": entry["dna"],
        "cached": False,
        "ai_status": ai_status,
    }


def lookup_creator_dna(creator_or_url: str, kb_path: Path | None = None) -> dict | None:
    """Fast zero-network lookup of cached Creator DNA by handle, display_name, or URL."""
    raw = (creator_or_url or "").strip()
    if not raw:
        return None
    creators = viral_engine.load_creator_kb(kb_path).get("creators", {})
    if not creators:
        return None

    candidates = [raw]
    h = _extract_handle_from_url(raw)
    if h:
        candidates.extend([h, h.lstrip("@")])
    for cand in candidates:
        cid = viral_engine._norm_creator_id(cand)
        if cid in creators and isinstance(creators[cid].get("dna"), dict):
            return {"creator_id": cid, **creators[cid]}

    low = raw.lower().lstrip("@")
    compact = re.sub(r"[^a-z0-9]", "", low)
    for cid, entry in creators.items():
        if not isinstance(entry.get("dna"), dict):
            continue
        disp = str(entry.get("display_name") or "").lower().lstrip("@")
        disp_c = re.sub(r"[^a-z0-9]", "", disp)
        cid_c = re.sub(r"[^a-z0-9]", "", cid)
        ch_u = str(entry.get("channel_url") or "").lower()
        if (low and (low == disp or low == cid or (ch_u and low in ch_u))) or (compact and compact in (disp_c, cid_c)):
            return {"creator_id": cid, **entry}
    return None


def list_creator_dnas(kb_path: Path | None = None) -> list[dict]:
    """Return all creators that have an analyzed Creator DNA profile, newest first."""
    creators = viral_engine.load_creator_kb(kb_path).get("creators", {})
    out: list[dict] = []
    for cid, entry in creators.items():
        dna = entry.get("dna")
        if not isinstance(dna, dict):
            continue
        out.append({
            "creator_id": cid,
            "display_name": entry.get("display_name") or cid,
            "channel_url": entry.get("channel_url") or dna.get("channel_url") or "",
            "categories": entry.get("categories") or [],
            "cam": entry.get("cam") or "",
            "dna": dna,
        })
    out.sort(key=lambda x: float(x["dna"].get("updated_epoch") or 0.0), reverse=True)
    return out


def delete_creator_dna(creator_id: str, kb_path: Path | None = None) -> bool:
    """Remove a Creator DNA entry (or whole creator record if empty) from creator_kb.json."""
    cid = viral_engine._norm_creator_id(creator_id)
    if not cid:
        return False
    kb = viral_engine.load_creator_kb(kb_path)
    creators = kb.get("creators", {})
    if cid not in creators:
        return False
    creators.pop(cid, None)
    viral_engine.save_creator_kb(kb, kb_path)
    return True
