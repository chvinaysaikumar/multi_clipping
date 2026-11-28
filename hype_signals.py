"""Audience hype signals & VOD replay ingestion for ClipWatcher Pro.

Provides zero-cost, failure-safe crowd intelligence:
  1. YouTube "Most Replayed" watch-time heatmap via yt-dlp metadata JSON.
  2. YouTube finished-stream live_chat replay parsing via yt-dlp --write-subs.
  3. Twitch VOD chat replay via Twitch's public web GQL endpoint (dynamic Client-ID
     scrape + contentOffsetSeconds paging) counting UNIQUE chatters per bin so
     gift-sub / emote spam cannot forge fake spikes.
  4. Unified hype curve normalization, local peak window extraction, and per-window
     crowd chat sample retrieval for AI hook prompts.
"""
from __future__ import annotations

import collections
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

BIN_SECONDS = 10
_GQL_URL = "https://gql.twitch.tv/gql"
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def _find_ytdlp() -> str | None:
    exe = shutil.which("yt-dlp") or shutil.which("yt-dlp.exe")
    if exe:
        return exe
    here = Path(__file__).resolve().parent
    for cand in (
        here / ".venv" / "Scripts" / "yt-dlp.exe",
        here / ".venv" / "bin" / "yt-dlp",
    ):
        if cand.exists():
            return str(cand)
    return None


def _percentile_rank(values: list[float]) -> list[float]:
    """Map values to 0..1 percentile ranks, preserving ties stably."""
    n = len(values)
    if n <= 1:
        return [0.0] * n
    indexed = sorted(enumerate(values), key=lambda x: (x[1], x[0]))
    ranks = [0.0] * n
    for rank_pos, (orig_idx, _) in enumerate(indexed):
        ranks[orig_idx] = rank_pos / max(1, n - 1)
    return ranks


def _yt_info_json(url: str, yt_dlp_bin: str | None = None, timeout: int = 35) -> dict:
    """Fetch yt-dlp metadata JSON without downloading the video."""
    exe = yt_dlp_bin or _find_ytdlp()
    if not exe:
        return {}
    cmd = [exe, "--no-playlist", "--dump-single-json", "--no-warnings", "-q", url]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, encoding="utf-8", errors="replace")
        if r.returncode == 0 and r.stdout.strip():
            return json.loads(r.stdout)
    except Exception:
        pass
    return {}


def youtube_heatmap_curve(url: str, duration: float, info: dict | None = None, yt_dlp_bin: str | None = None) -> tuple[list[float] | None, dict]:
    """Return (per_second_curve_0_to_1, info_dict) from YouTube Most Replayed heatmap."""
    meta = info if isinstance(info, dict) and info else _yt_info_json(url, yt_dlp_bin=yt_dlp_bin)
    heat = meta.get("heatmap") if isinstance(meta, dict) else None
    if not heat or duration <= 0:
        return None, meta if isinstance(meta, dict) else {}

    n = max(int(duration) + 1, 2)
    curve = [0.0] * n
    for seg in heat:
        try:
            lo = max(0, int(float(seg.get("start_time", 0))))
            hi = min(n, int(float(seg.get("end_time", lo + 1))) + 1)
            val = float(seg.get("value", 0.0))
        except (TypeError, ValueError):
            continue
        for idx in range(lo, hi):
            if val > curve[idx]:
                curve[idx] = val
    peak = max(curve, default=0.0)
    if peak <= 0:
        return None, meta
    return [min(1.0, max(0.0, v / peak)) for v in curve], meta


def _yt_chat_text(renderer: dict) -> str:
    parts = []
    for run in (renderer.get("message") or {}).get("runs") or []:
        if "text" in run:
            parts.append(str(run["text"]))
        elif "emoji" in run:
            em = run["emoji"] or {}
            eid = str(em.get("emojiId") or "")
            sc = em.get("shortcuts") or []
            parts.append(eid if 0 < len(eid) <= 4 else (str(sc[0]) if sc else ""))
    return "".join(parts)


def youtube_live_chat_replay(url: str, duration: float, yt_dlp_bin: str | None = None, timeout: int = 60) -> list[tuple[float, str, str]]:
    """Fetch replay chat [(offset_s, author_id, text)] via yt-dlp live_chat subtitle track."""
    exe = yt_dlp_bin or _find_ytdlp()
    if not exe:
        return []
    out: list[tuple[float, str, str]] = []
    with tempfile.TemporaryDirectory() as td:
        cmd = [
            exe, "--no-playlist", "--skip-download", "--write-subs", "--sub-langs", "live_chat",
            "--no-warnings", "-q", "-o", str(Path(td) / "chat.%(ext)s"), url,
        ]
        try:
            subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except Exception:
            return []
        files = list(Path(td).glob("*.live_chat.json"))
        if not files:
            return []
        try:
            with files[0].open(encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    try:
                        act = json.loads(line)
                        replay = act["replayChatItemAction"]
                        offset = float(replay.get("videoOffsetTimeMsec", 0)) / 1000.0
                        if offset < 0 or (duration > 0 and offset > duration + 10):
                            continue
                        item = replay["actions"][0]["addChatItemAction"]["item"]
                        rnd = item.get("liveChatTextMessageRenderer") or item.get("liveChatPaidMessageRenderer")
                        if not rnd:
                            continue
                        author = str(rnd.get("authorExternalChannelId") or rnd.get("authorName", {}).get("simpleText") or "")
                        txt = _yt_chat_text(rnd).strip()
                        if author and txt:
                            out.append((offset, author, txt))
                    except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError):
                        continue
        except OSError:
            return []
    return sorted(out)


def _scrape_twitch_client_id() -> str:
    req = urllib.request.Request("https://www.twitch.tv/", headers={"User-Agent": _UA})
    html = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", "replace")
    m = re.search(r'clientId\s*[=:]\s*"([a-z0-9]{20,40})"', html)
    if not m:
        raise RuntimeError("Twitch web clientId not found")
    return m.group(1)


_TWITCH_COMMENTS_QUERY = """
query($videoID: ID!, $offset: Int) {
  video(id: $videoID) {
    comments(contentOffsetSeconds: $offset) {
      edges { node { contentOffsetSeconds commenter { id } message { fragments { text } } } }
    }
  }
}"""


def twitch_vod_chat_replay(url_or_id: str, duration: float, time_budget_s: float = 45.0, max_pages: int = 350) -> list[tuple[float, str, str]]:
    """Fetch Twitch VOD chat replay using offset-based GQL paging (bypasses cursor blocks)."""
    m = re.search(r"(?:videos/|^\s*)(\d{6,})\b", str(url_or_id))
    if not m:
        return []
    vod_id = m.group(1)
    try:
        client_id = _scrape_twitch_client_id()
    except Exception:
        return []

    seen: set[tuple[float, str, str]] = set()
    offset = 0.0
    deadline = time.monotonic() + time_budget_s
    for _ in range(max_pages):
        if time.monotonic() > deadline:
            break
        body = json.dumps({"query": _TWITCH_COMMENTS_QUERY, "variables": {"videoID": vod_id, "offset": int(offset)}}).encode()
        req = urllib.request.Request(
            _GQL_URL, data=body,
            headers={"Client-ID": client_id, "Content-Type": "application/json", "User-Agent": _UA},
        )
        try:
            with urllib.request.urlopen(req, timeout=12) as r:
                data = json.load(r)
        except Exception:
            break
        video = (data.get("data") or {}).get("video")
        edges = ((video or {}).get("comments") or {}).get("edges") or []
        if not edges:
            break
        last = 0.0
        for edge in edges:
            node = edge.get("node") or {}
            t = float(node.get("contentOffsetSeconds") or 0.0)
            last = max(last, t)
            cid = str(((node.get("commenter") or {}).get("id")) or "")
            if cid:
                frags = ((node.get("message") or {}).get("fragments")) or []
                txt = "".join(str(f.get("text") or "") for f in frags).strip()
                if txt:
                    seen.add((t, cid, txt))
        if (duration > 0 and last >= duration) or last < offset + 1.0:
            break
        offset = last + 1.0
    return sorted(seen)


def messages_to_hype_curve(messages: list[tuple[float, str, str]], duration: float, bin_s: int = BIN_SECONDS) -> tuple[list[float] | None, list[dict]]:
    """Convert chat messages to a per-second unique-chatter 0..1 curve and per-bin stats."""
    if not messages or duration <= bin_s:
        return None, []
    covered = max(m[0] for m in messages)
    if covered < duration * 0.35:
        return None, []
    n_bins = max(2, int(duration // bin_s) + 1)
    users_per_bin: list[set[str]] = [set() for _ in range(n_bins)]
    msgs_per_bin: list[list[str]] = [[] for _ in range(n_bins)]
    for t, who, txt in messages:
        b = int(max(0.0, t) // bin_s)
        if 0 <= b < n_bins:
            users_per_bin[b].add(who)
            if len(msgs_per_bin[b]) < 30:
                msgs_per_bin[b].append(txt[:100])
    counts = [float(len(u)) for u in users_per_bin]
    if max(counts, default=0.0) <= 1.0:
        return None, []
    ranked = _percentile_rank(counts)
    curve: list[float] = []
    for r in ranked:
        curve.extend([r] * bin_s)
    total_len = max(int(duration) + 1, 2)
    curve = curve[:total_len]
    if len(curve) < total_len:
        curve.extend([ranked[-1]] * (total_len - len(curve)))

    bins_meta = [
        {"t": b * bin_s + bin_s / 2.0, "users": int(counts[b]), "norm": ranked[b], "samples": msgs_per_bin[b][:5]}
        for b in range(n_bins) if counts[b] >= 2
    ]
    return curve, bins_meta


def extract_hype_peaks(curve: list[float], min_val: float = 0.65, min_gap_s: float = 35.0, top_k: int = 8) -> list[tuple[float, float]]:
    """Find spaced local peak timestamps [(pos_s, score_0_to_1)] in an audience curve."""
    if not curve or len(curve) < 6:
        return []
    win = 5
    peaks: list[tuple[float, float]] = []
    i = 2
    n = len(curve) - 2
    while i < n:
        v = curve[i]
        if v < min_val:
            i += 1
            continue
        # Collapse contiguous flat plateaus into their midpoint
        j = i
        while j + 1 < n and abs(curve[j + 1] - v) <= 1e-6:
            j += 1
        mid = (i + j) / 2.0
        lo, hi = max(0, i - win), min(len(curve), j + win + 1)
        if v >= max(curve[lo:hi]):
            peaks.append((round(mid, 1), float(v)))
        i = j + 1
    peaks.sort(key=lambda x: -x[1])
    chosen: list[tuple[float, float]] = []
    for t, v in peaks:
        if all(abs(t - ct) >= min_gap_s for ct, _ in chosen):
            chosen.append((t, v))
        if len(chosen) >= top_k:
            break
    return sorted(chosen, key=lambda x: x[0])


def collect_vod_hype(url: str, duration: float, cache_path: Path | None = None, fresh: bool = False, yt_dlp_bin: str | None = None) -> dict:
    """Gather heatmap & replay chat hype for a YouTube or Twitch VOD, with JSON caching."""
    if cache_path and cache_path.exists() and not fresh:
        try:
            data = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "peaks" in data:
                return data
        except (OSError, ValueError):
            pass

    out: dict = {"title": "", "source": "", "peaks": [], "samples": {}, "curve": []}
    low = (url or "").lower()
    curve: list[float] | None = None
    bins_meta: list[dict] = []

    if "twitch.tv/videos/" in low:
        msgs = twitch_vod_chat_replay(url, duration)
        if msgs:
            curve, bins_meta = messages_to_hype_curve(msgs, duration)
            out["source"] = f"twitch_chat_replay ({len(msgs)} msgs)"
    elif "youtube.com" in low or "youtu.be" in low:
        hm, meta = youtube_heatmap_curve(url, duration, yt_dlp_bin=yt_dlp_bin)
        if meta.get("title"):
            out["title"] = str(meta["title"])
        msgs = youtube_live_chat_replay(url, duration, yt_dlp_bin=yt_dlp_bin)
        cc, bins_meta = messages_to_hype_curve(msgs, duration) if msgs else (None, [])
        if hm and cc:
            n = min(len(hm), len(cc))
            curve = [max(hm[i], cc[i]) for i in range(n)]
            out["source"] = f"yt_heatmap+chat ({len(msgs)} msgs)"
        elif hm:
            curve = hm
            out["source"] = "yt_most_replayed_heatmap"
        elif cc:
            curve = cc
            out["source"] = f"yt_live_chat ({len(msgs)} msgs)"

    if curve:
        peaks = extract_hype_peaks(curve)
        out["peaks"] = peaks
        out["curve"] = [round(v, 3) for v in curve[::5]]  # compact 5s resolution summary
        for pt, _ in peaks:
            near = min(bins_meta, key=lambda b: abs(b["t"] - pt), default=None) if bins_meta else None
            if near and abs(near["t"] - pt) <= 25:
                out["samples"][f"{pt:.0f}"] = near["samples"]

    if cache_path:
        try:
            cache_path.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
    return out


def fetch_channel_latest(url: str, max_items: int = 5, yt_dlp_bin: str | None = None) -> list[dict]:
    """Fetch recent videos [{id, url, title}] from a watched YouTube/Twitch/Kick channel or RSS."""
    exe = yt_dlp_bin or _find_ytdlp()
    if not exe:
        return []
    cmd = [exe, "--flat-playlist", "--dump-json", "--playlist-end", str(max_items), "--no-warnings", url]
    items: list[dict] = []
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30, encoding="utf-8", errors="replace")
        for line in r.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
                vid = str(d.get("id") or "")
                u = str(d.get("webpage_url") or d.get("url") or "")
                if vid and not u.startswith("http"):
                    if "youtube.com" in url.lower() and len(vid) == 11:
                        u = f"https://www.youtube.com/watch?v={vid}"
                    elif "twitch.tv" in url.lower() and vid.isdigit():
                        u = f"https://www.twitch.tv/videos/{vid}"
                if u.startswith("http"):
                    items.append({"id": vid or u, "url": u, "title": str(d.get("title") or vid)})
            except Exception:
                continue
    except Exception:
        pass
    return items
