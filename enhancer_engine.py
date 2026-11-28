"""
enhancer_engine.py - Hardware-Accelerated 2K/4K Super-Resolution & Detail Pipeline

Two complementary free/open-source tiers tailored for GTX 1650 (4 GB VRAM) / Intel Iris Xe:
  1. Fast GPU Neural Shaders (FFmpeg libplacebo + Vulkan + FSRCNNX / ArtCNN + AMD CAS):
     Replaces soft Lanczos upscaling inside a single FFmpeg pass (~2-3x faster than heavy GANs).
  2. Generative AI Super-Resolution (Real-ESRGAN NCNN Vulkan):
     Re-synthesizes razor-sharp textures (jersey numbers, pitch grass, facial micro-detail)
     to true 2K (1440x2560) or 4K (2160x3840) cleanly via portable NCNN binaries.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
import zipfile
from collections import deque
from pathlib import Path
from typing import Callable

HERE = Path(__file__).resolve().parent
ASSETS_DIR = HERE / "assets" / "enhancer"

SHADER_URLS = {
    "FSRCNNX_x2_16-0-4-1.glsl": "https://github.com/igv/FSRCNN-TensorFlow/releases/download/1.1/FSRCNNX_x2_16-0-4-1.glsl",
    "FSRCNNX_x2_8-0-4-1.glsl": "https://github.com/igv/FSRCNN-TensorFlow/releases/download/1.1/FSRCNNX_x2_8-0-4-1.glsl",
    "adaptive-sharpen.glsl": "https://gist.githubusercontent.com/igv/8a77e4eb8276753b54bb94c1c50c317e/raw/adaptive-sharpen.glsl",
    "ArtCNN_C4F16.glsl": "https://github.com/Artoriuz/ArtCNN/releases/download/v1.0/ArtCNN_C4F16.glsl",
}
REALESRGAN_ZIP_URL = "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesrgan-ncnn-vulkan-20220424-windows.zip"

_CACHED_VK_IDX: int | None = None
_CACHED_PLACEBO_CFG: dict[int, tuple[bool, str]] = {}


def _list_ffmpeg_vulkan_devices(max_probe: int = 4) -> list[tuple[int, str]]:
    """Enumerate Vulkan GPU devices directly via FFmpeg without slow PowerShell calls."""
    devices: list[tuple[int, str]] = []
    for idx in range(max_probe):
        try:
            r = subprocess.run(
                ["ffmpeg", "-hide_banner", "-v", "verbose",
                 "-init_hw_device", f"vulkan=vk:{idx}",
                 "-f", "lavfi", "-i", "color=c=black:s=64x64", "-frames:v", "1", "-f", "null", "-"],
                capture_output=True, text=True, timeout=6,
            )
            if r.returncode != 0:
                break
            sel_name = ""
            for ln in (r.stderr or "").splitlines():
                m = re.search(rf"Device\s+{idx}\s+selected:\s*(.+)", ln)
                if m:
                    sel_name = m.group(1).strip()
                    break
            devices.append((idx, sel_name or f"vulkan:{idx}"))
        except Exception:
            break
    return devices


def _probe_placebo_chroma(vk_i: int, out_fmt: str = "nv12") -> bool:
    """Verify libplacebo on vk_i preserves real RGB chroma (catches Intel Iris Xe green NV12 bug)."""
    try:
        vf = (
            f"hwupload,libplacebo=w=128:h=128:upscaler=ewa_lanczossharp:format={out_fmt},"
            f"hwdownload,format={out_fmt},format=rgb24"
        )
        r = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", "smptebars=s=64x64:d=0.1", "-frames:v", "1",
             "-init_hw_device", f"vulkan=vk:{vk_i}", "-filter_hw_device", "vk",
             "-vf", vf, "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
            capture_output=True, timeout=10,
        )
        raw = r.stdout or b""
        expected = 128 * 128 * 3
        if r.returncode != 0 or len(raw) != expected:
            return False
        n_px = 128 * 128
        mean_r = sum(raw[0::3]) / n_px
        mean_g = sum(raw[1::3]) / n_px
        mean_b = sum(raw[2::3]) / n_px
        # Normal SMPTE color bars average ~(99, 98, 101); zeroed U/V chroma produces ~(2, 223, 0) green
        return mean_r >= 55.0 and mean_b >= 55.0 and mean_g >= 55.0 and (mean_g - max(mean_r, mean_b)) <= 45.0
    except Exception:
        return False


def _probe_placebo_device_cfg(vk_i: int) -> tuple[bool, str]:
    """Return (supported, working_format) for libplacebo on Vulkan device vk_i."""
    if vk_i in _CACHED_PLACEBO_CFG:
        return _CACHED_PLACEBO_CFG[vk_i]
    for fmt in ("nv12", "rgba"):
        if _probe_placebo_chroma(vk_i, fmt):
            _CACHED_PLACEBO_CFG[vk_i] = (True, fmt)
            return True, fmt
    _CACHED_PLACEBO_CFG[vk_i] = (False, "nv12")
    return False, "nv12"


def detect_vulkan_gpu_index() -> int:
    """
    Pick best chroma-verified Vulkan GPU index on multi-GPU laptops (prefer discrete
    NVIDIA/AMD GPU passing NV12 chroma verification over integrated Intel iGPU).
    """
    global _CACHED_VK_IDX
    if _CACHED_VK_IDX is not None:
        return _CACHED_VK_IDX

    devices = _list_ffmpeg_vulkan_devices()
    if devices:
        def _rank(item: tuple[int, str]) -> tuple[int, int]:
            i, name = item
            low = name.lower()
            is_discrete = any(k in low for k in ("nvidia", "geforce", "rtx", "gtx", "radeon rx", "(discrete)"))
            is_igpu = "intel" in low or "(integrated)" in low
            return (0 if is_discrete else (2 if is_igpu else 1), i)

        ordered = sorted(devices, key=_rank)
        # Prefer discrete GPU passing native nv12; otherwise first chroma-safe GPU (e.g. rgba fallback)
        for fmt_pref in ("nv12", "rgba"):
            for i, _ in ordered:
                if _probe_placebo_chroma(i, fmt_pref):
                    _CACHED_PLACEBO_CFG[i] = (True, fmt_pref)
                    _CACHED_VK_IDX = i
                    return i
        _CACHED_VK_IDX = ordered[0][0]
        return _CACHED_VK_IDX

    return 0


def find_realesrgan_exe() -> Path | None:
    """Locate portable realesrgan-ncnn-vulkan binary inside assets/enhancer/."""
    re_dir = ASSETS_DIR / "realesrgan-ncnn"
    if not re_dir.exists():
        return None
    for cand in re_dir.rglob("realesrgan-ncnn-vulkan*"):
        if cand.is_file() and cand.suffix.lower() in ("", ".exe"):
            return cand
    return shutil.which("realesrgan-ncnn-vulkan") and Path(shutil.which("realesrgan-ncnn-vulkan"))  # type: ignore[arg-type]


def realesrgan_available() -> bool:
    return find_realesrgan_exe() is not None


def select_shader(content_hint: str = "", fast: bool = False) -> Path | None:
    """
    Choose best available neural GLSL shader:
      - FSRCNNX_x2_8-0-4-1 when fast=True (~25-30% faster GPU shader pass for 2K/4K batch renders)
      - ArtCNN_C4F16 for crisp gaming/2D/anime HUDs (fast=False)
      - FSRCNNX_x2_16-0-4-1 for max-tap live-action cricket, sports, podcasts, movies (fast=False)
    """
    low = (content_hint or "").lower()
    is_gaming = any(k in low for k in ("gaming", "valorant", "minecraft", "fortnite", "gta", "anime", "cartoon"))
    if fast:
        prefs = ("FSRCNNX_x2_8-0-4-1.glsl", "ArtCNN_C4F16.glsl", "FSRCNNX_x2_16-0-4-1.glsl") if is_gaming else ("FSRCNNX_x2_8-0-4-1.glsl", "FSRCNNX_x2_16-0-4-1.glsl", "ArtCNN_C4F16.glsl")
    elif is_gaming:
        prefs = ("ArtCNN_C4F16.glsl", "FSRCNNX_x2_8-0-4-1.glsl", "FSRCNNX_x2_16-0-4-1.glsl")
    else:
        prefs = ("FSRCNNX_x2_16-0-4-1.glsl", "FSRCNNX_x2_8-0-4-1.glsl", "ArtCNN_C4F16.glsl")
    for name in prefs:
        p = ASSETS_DIR / name
        if p.exists() and p.stat().st_size > 1000:
            return p
    return None


def run_process_live(
    cmd: list[str],
    cwd: Path | None = None,
    stdout_line_cb: Callable[[str], None] | None = None,
    poll_cb: Callable[[], bool] | None = None,
    cancel_ev: threading.Event | None = None,
    stall_timeout_s: float = 240.0,
) -> tuple[int, str]:
    """Run subprocess while unbuffered-draining both stdout and stderr so pipes never deadlock."""
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdout=subprocess.PIPE if stdout_line_cb is not None else subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    err_lines: deque[str] = deque(maxlen=80)
    act_lock = threading.Lock()
    last_act = [time.monotonic()]

    def _touch() -> None:
        with act_lock:
            last_act[0] = time.monotonic()

    def _read_pipe(pipe, cb, collect: bool) -> None:
        if pipe is None:
            return
        try:
            for raw in iter(pipe.readline, b""):
                _touch()
                txt = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if collect:
                    err_lines.append(txt)
                if cb is not None and txt:
                    try:
                        cb(txt)
                    except Exception:
                        pass
        except Exception:
            pass
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    t_err = threading.Thread(target=_read_pipe, args=(proc.stderr, None, True), daemon=True)
    t_err.start()
    t_out = None
    if stdout_line_cb is not None and proc.stdout is not None:
        t_out = threading.Thread(target=_read_pipe, args=(proc.stdout, stdout_line_cb, False), daemon=True)
        t_out.start()

    cancelled = False
    stalled = False
    while proc.poll() is None:
        if cancel_ev is not None and cancel_ev.is_set():
            cancelled = True
            proc.terminate()
            break
        with act_lock:
            idle_s = time.monotonic() - last_act[0]
        if stall_timeout_s > 0 and idle_s > stall_timeout_s:
            stalled = True
            proc.terminate()
            break
        if poll_cb is not None:
            try:
                if poll_cb():
                    _touch()
            except Exception:
                pass
        time.sleep(0.25)

    if cancelled or stalled:
        try:
            proc.wait(timeout=4)
        except Exception:
            proc.kill()
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
    else:
        proc.wait()

    t_err.join(timeout=2.0)
    if t_out is not None:
        t_out.join(timeout=2.0)
    err_txt = "\n".join(err_lines)
    if cancelled:
        return -99, "Cancelled"
    if stalled:
        return -98, f"Timed out after {int(stall_timeout_s)}s with no progress" + (f" ({err_lines[-1]})" if err_lines else "")
    return int(proc.returncode or 0), err_txt


def ensure_enhancer_assets(include_realesrgan: bool = False) -> dict:
    """Ensure shader files (and optionally portable Real-ESRGAN NCNN binary) exist locally."""
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    status = {"shaders": [], "realesrgan": find_realesrgan_exe() is not None, "errors": []}

    for fn, url in SHADER_URLS.items():
        dst = ASSETS_DIR / fn
        if dst.exists() and dst.stat().st_size > 1000:
            status["shaders"].append(fn)
            continue
        try:
            dl_url = url
            if fn.startswith("ArtCNN"):
                rq_rel = urllib.request.Request("https://api.github.com/repos/Artoriuz/ArtCNN/releases/latest", headers={"User-Agent": "ClipWatcher"})
                with urllib.request.urlopen(rq_rel, timeout=8) as r:
                    rel = json.loads(r.read().decode())
                for asset in rel.get("assets", []):
                    if asset.get("name") == fn:
                        dl_url = asset["browser_download_url"]
                        break
            req = urllib.request.Request(dl_url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=12) as r:
                dst.write_bytes(r.read())
            status["shaders"].append(fn)
        except Exception as e:
            status["errors"].append(f"{fn}: {e}")

    if include_realesrgan and not status["realesrgan"]:
        z_path = ASSETS_DIR / "realesrgan-ncnn-windows.zip"
        re_dir = ASSETS_DIR / "realesrgan-ncnn"
        try:
            req = urllib.request.Request(REALESRGAN_ZIP_URL, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=30) as r:
                z_path.write_bytes(r.read())
            re_dir.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(z_path, "r") as zf:
                zf.extractall(re_dir)
            z_path.unlink(missing_ok=True)
            status["realesrgan"] = find_realesrgan_exe() is not None
        except Exception as e:
            z_path.unlink(missing_ok=True)
            status["errors"].append(f"realesrgan: {e}")
    return status


def supports_libplacebo_vulkan(gpu_idx: int | None = None) -> bool:
    """Probe whether Vulkan + libplacebo runs on gpu_idx without chroma corruption."""
    vk_i = detect_vulkan_gpu_index() if gpu_idx is None else gpu_idx
    ok, _ = _probe_placebo_device_cfg(vk_i)
    return ok


def build_placebo_scale_filter(
    target_w: int,
    target_h: int,
    enhance: str = "shader",
    content_hint: str = "",
    gpu_idx: int | None = None,
) -> tuple[list[str], str]:
    """
    Build GPU neural scaling filter fragment and optional FFmpeg Vulkan hw-init args.
    Falls back to rgba transfer if nv12 corrupts chroma on iGPU, or CPU Lanczos + CAS.
    """
    mode = (enhance or "off").strip().lower()
    if mode == "off":
        return [], f"scale={target_w}:{target_h}:flags=lanczos,unsharp=5:5:0.5:5:5:0.0"

    vk_i = detect_vulkan_gpu_index() if gpu_idx is None else gpu_idx
    shader = select_shader(content_hint, fast=(mode != "shader_hq"))
    ok, out_fmt = _probe_placebo_device_cfg(vk_i)
    if ok:
        hw_args = ["-init_hw_device", f"vulkan=vk:{vk_i}", "-filter_hw_device", "vk"]
        sh_opt = ""
        if shader is not None:
            sh_esc = shader.resolve().as_posix().replace(":", r"\:")
            sh_opt = f":custom_shader_path='{sh_esc}'"
        dl_tail = (
            "hwdownload,format=rgba,format=nv12,cas=strength=0.42"
            if out_fmt == "rgba"
            else "hwdownload,format=nv12,cas=strength=0.42"
        )
        vf = (
            f"hwupload,libplacebo=w={target_w}:h={target_h}{sh_opt}"
            f":upscaler=ewa_lanczossharp:antiringing=0.6:format={out_fmt},{dl_tail}"
        )
        return hw_args, vf

    # Software/CPU crisp fallback: zscale/lanczos + FidelityFX CAS
    return [], f"scale={target_w}:{target_h}:flags=lanczos,cas=strength=0.45,unsharp=3:3:0.35:3:3:0.0"


def _probe_fps(video_path: Path) -> float:
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=avg_frame_rate", "-of", "csv=p=0", str(video_path)],
            capture_output=True, text=True, timeout=6,
        )
        raw = next(ln for ln in r.stdout.splitlines() if ln.strip()).strip()
        num, den = raw.split("/", 1) if "/" in raw else (raw, "1")
        fps = float(num) / max(float(den), 1.0)
        if 10.0 <= fps <= 120.0:
            return round(fps, 3)
    except Exception:
        pass
    return 30.0


def _pick_encoder_for_4k() -> tuple[str, list[str]]:
    """Prefer high-bitrate hardware encoder suited for 2K/4K detail preservation."""
    try:
        import viral_engine
        enc, args = viral_engine.detect_gpu_encoder()
        if enc == "h264_qsv":
            return "h264_qsv", ["-preset", "veryfast", "-global_quality", "14", "-b:v", "28M", "-maxrate", "45M", "-bufsize", "60M"]
        if enc == "h264_nvenc":
            return "h264_nvenc", ["-preset", "p4", "-cq", "14", "-b:v", "28M", "-maxrate", "45M", "-bufsize", "60M"]
        return enc, args
    except Exception:
        return "libx264", ["-preset", "medium", "-crf", "15"]


def cap_4k_filter_fps(vargs: list[str], src_video: Path, target_h: int) -> list[str]:
    """For 4K vertical Reels from 60fps streams, cap to smooth 30fps before shader upload (~40% faster)."""
    if target_h < 3800 or len(vargs) < 2 or _probe_fps(src_video) <= 35.0:
        return vargs
    out = list(vargs)
    frag = out[1]
    if "fps=" in frag:
        return out
    if "hwupload" in frag:
        out[1] = frag.replace("hwupload", "fps=30,hwupload", 1)
    elif out[0] == "-filter_complex" and "[v]" in frag:
        k = frag.rindex("[v]")
        out[1] = frag[:k] + "[v_pre];[v_pre]fps=30[v]"
    elif out[0] == "-vf":
        out[1] = f"fps=30,{frag}"
    return out


def enhance_video_realesrgan(
    src_video: Path,
    dst_video: Path,
    start_s: float = 0.0,
    length_s: float | None = None,
    pre_vf: str | None = None,
    pre_fc: str | None = None,
    target_w: int = 2160,
    target_h: int = 3840,
    model: str = "auto",
    scale_factor: int | None = None,
    ass_path: Path | None = None,
    progress_bar: bool = True,
    av_offset_ms: int = 0,
    normalize: bool = True,
    gpu_idx: int | None = None,
    max_fps: float = 30.0,
    progress_cb: Callable[[str, int, str], None] | None = None,
    cancel_ev: threading.Event | None = None,
) -> tuple[bool, str]:
    """
    True generative AI super-resolution pass using Real-ESRGAN NCNN Vulkan:
      1) Slices/crops source into PNG frames BEFORE caption overlays so text never blurs.
      2) Upscales every frame in directory batch mode on Vulkan GPU (-g <gpu_idx>, safe VRAM tile size),
         reporting live frame completion percentage via progress_cb(stage, pct, detail).
      3) Re-encodes frames to exact 2K/4K vertical canvas, applies subtle CAS finish, burns
         crisp native-resolution .ass subtitles & progress bar, and muxes original audio.
    """
    def _emit(stage: str, pct: int, detail: str) -> None:
        if progress_cb is not None:
            try:
                progress_cb(stage, max(0, min(100, int(pct))), detail)
            except Exception:
                pass

    exe = find_realesrgan_exe()
    if exe is None:
        return False, "Real-ESRGAN NCNN binary not found (run setup or install assets/enhancer/realesrgan-ncnn)"

    src_video = Path(src_video).resolve()
    dst_video = Path(dst_video).resolve()
    if not src_video.is_file():
        return False, f"Source video not found: {src_video}"
    if cancel_ev is not None and cancel_ev.is_set():
        return False, "Cancelled"

    src_fps = _probe_fps(src_video)
    eff_fps = round(min(src_fps, max_fps), 3) if (max_fps and max_fps > 0 and src_fps > max_fps + 0.5) else src_fps
    vk_i = detect_vulkan_gpu_index() if gpu_idx is None else gpu_idx

    # Determine model & scale factor cleanly
    m_req = (model or "auto").strip().lower()
    if m_req in ("ai_max", "photo", "x4plus", "realesrgan-x4plus"):
        re_model = "realesrgan-x4plus"
        re_scale = scale_factor or 4
        tile = 192
    elif m_req in ("anime", "gaming"):
        re_model = "realesr-animevideov3"
        re_scale = scale_factor or (4 if target_h >= 2560 else 2)
        tile = 256
    else:
        re_model = "realesr-animevideov3"
        re_scale = scale_factor or (4 if target_h >= 3840 else 2)
        tile = 256

    dur_val = length_s
    if dur_val is None or dur_val <= 0:
        try:
            r_d = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(src_video)],
                capture_output=True, text=True, timeout=6,
            )
            dur_val = float((r_d.stdout or "0").strip().splitlines()[0])
        except Exception:
            dur_val = 20.0
    dur_val = max(0.5, float(dur_val))

    with tempfile.TemporaryDirectory(prefix="cw_esrgan_") as td:
        td_p = Path(td)
        in_dir = td_p / "in"
        out_dir = td_p / "out"
        in_dir.mkdir()
        out_dir.mkdir()

        # Stage 1: Dump pre-cropped source frames cleanly (capped to eff_fps for AI speed)
        _emit("extracting", 4, f"Preparing frames ({eff_fps:.0f}fps)...")
        ext_cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{max(0.0, start_s):.3f}"]
        if length_s and length_s > 0:
            ext_cmd += ["-t", f"{length_s:.3f}"]
        ext_cmd += ["-i", str(src_video)]
        if pre_fc:
            ext_cmd += ["-filter_complex", pre_fc, "-map", "[v]"]
        elif pre_vf:
            ext_cmd += ["-vf", pre_vf]
        if abs(eff_fps - src_fps) > 0.5:
            ext_cmd += ["-r", f"{eff_fps:.3f}", "-fps_mode", "cfr"]
        else:
            ext_cmd += ["-fps_mode", "passthrough"]
        ext_cmd += [str(in_dir / "f_%06d.png")]

        r_ext = subprocess.run(ext_cmd, capture_output=True, text=True, timeout=300)
        if r_ext.returncode != 0:
            return False, f"frame extract failed: {r_ext.stderr.strip()[-200:]}"
        frames = sorted(in_dir.glob("f_*.png"))
        if not frames:
            return False, "no frames extracted from source clip"
        total_f = len(frames)
        _emit("upscaling", 10, f"AI upscaling 0 / {total_f} frames")

        # Stage 2: Directory batch AI Super-Resolution on Vulkan GPU with unbuffered stderr drain
        def _run_esr_dir(use_vk: int) -> tuple[int, str]:
            esr_cmd = [
                str(exe), "-i", str(in_dir), "-o", str(out_dir),
                "-n", re_model, "-s", str(re_scale),
                "-t", str(tile), "-g", str(use_vk), "-j", "2:2:2", "-f", "png",
            ]
            last_done = [-1]

            def _poll_frames() -> bool:
                done_f = len(list(out_dir.glob("f_*.png")))
                pct = min(87, 10 + int(77 * done_f / max(total_f, 1)))
                _emit("upscaling", pct, f"AI upscaling frame {done_f} / {total_f}")
                if done_f > last_done[0]:
                    last_done[0] = done_f
                    return True
                return False

            return run_process_live(
                esr_cmd, poll_cb=_poll_frames, cancel_ev=cancel_ev, stall_timeout_s=600.0,
            )

        rc_esr, err_esr = _run_esr_dir(vk_i)
        if rc_esr == -99:
            return False, "Cancelled"
        out_frames = sorted(out_dir.glob("f_*.png"))
        if (rc_esr != 0 or len(out_frames) < max(1, int(total_f * 0.9))) and vk_i != 0:
            for old_f in out_frames:
                old_f.unlink(missing_ok=True)
            rc_esr, err_esr = _run_esr_dir(0)
            if rc_esr == -99:
                return False, "Cancelled"
            out_frames = sorted(out_dir.glob("f_*.png"))
        if rc_esr != 0 or len(out_frames) < max(1, int(total_f * 0.9)):
            return False, f"Real-ESRGAN failed: {err_esr.strip()[-240:]}"

        # Stage 3: Reassemble AI frames -> crisp 2K/4K -> optional captions + progress bar + original audio
        _emit("encoding", 88, "Encoding 4K video & audio...")
        vf_parts = [f"scale={target_w}:{target_h}:flags=lanczos", "cas=strength=0.22"]
        if progress_bar:
            vf_parts.append(
                f"drawbox=x=0:y={target_h - 10}:w='min({target_w},trunc(({target_w}*t/{max(1.0, dur_val):.3f})/2)*2)':h=8:color=0x00F0FF@0.95:t=fill"
            )
        ass_work = None
        if ass_path is not None and Path(ass_path).is_file():
            ass_work = td_p / "subs.ass"
            shutil.copy2(str(ass_path), str(ass_work))
            vf_parts.append("subtitles=subs.ass")
        vf_parts.extend(["format=yuv420p", "setsar=1"])

        af_parts = []
        if av_offset_ms < 0:
            af_parts.append(f"atrim=start={-av_offset_ms / 1000:.3f},asetpts=PTS-STARTPTS")
        elif av_offset_ms > 0:
            af_parts.append(f"adelay={av_offset_ms}:all=1")
        af_parts.append("aresample=async=1:first_pts=0")
        if normalize:
            af_parts += ["loudnorm=I=-16:TP=-1.5:LRA=11", "aresample=48000"]

        enc, enc_args = _pick_encoder_for_4k()
        mux_cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-progress", "pipe:1", "-nostats",
            "-framerate", f"{eff_fps:.3f}", "-i", str(out_dir / "f_%06d.png"),
            "-ss", f"{max(0.0, start_s):.3f}",
        ]
        if length_s and length_s > 0:
            mux_cmd += ["-t", f"{length_s:.3f}"]
        mux_cmd += [
            "-i", str(src_video),
            "-map", "0:v:0", "-map", "1:a?",
            "-vf", ",".join(vf_parts),
            "-af", ",".join(af_parts),
            "-c:v", enc, *enc_args, "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart",
            str(dst_video),
        ]

        def _on_mux_line(pline: str) -> None:
            if pline.startswith("out_time_us="):
                try:
                    us = int(pline.split("=", 1)[1].strip())
                    pct = min(99, 88 + int(11 * (us / 1_000_000.0) / max(dur_val, 0.5)))
                    _emit("encoding", pct, f"Encoding 4K video ({pct}%)")
                except ValueError:
                    pass

        rc_mux, err_mux = run_process_live(
            mux_cmd, cwd=td_p, stdout_line_cb=_on_mux_line, cancel_ev=cancel_ev, stall_timeout_s=300.0,
        )
        if rc_mux == -99:
            return False, "Cancelled"
        if rc_mux != 0 or not dst_video.is_file():
            return False, f"4K re-encode failed: {(err_mux or '').strip()[-240:]}"

    _emit("done", 100, "4K ready!")
    return True, ""
