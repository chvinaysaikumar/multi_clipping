"""
framing_engine.py - Lightweight OpenCV + FFmpeg Intelligent Framing Engine
Adapted for 8 GB RAM / GTX 1650 hardware without PyTorch/YOLO bloat:
  1. ShotCuts: 48x27 fast scene-cut detection via single-pipe FFmpeg.
  2. HoldMove: Hysteretic virtual cameraman with smooth pans + cut snaps.
  3. Edge Static Panel Exclusion: Detects static chat/HUD side strips to keep gameplay centered.
  4. Webcam Border-Snap & Dual-Streamer Detection: Clusters faces & snaps to webcam borders
     so multi-person cams (e.g. MrBeast + Karl) are never half-cropped.
  5. Reaction Punch-In Zoom & Podcast Cut compiler into pure FFmpeg filter expressions.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

try:
    import cv2
    import numpy as np
    HAVE_CV = True
except ImportError:
    cv2 = None  # type: ignore[assignment]
    np = None  # type: ignore[assignment]
    HAVE_CV = False


def probe_video_dims(video_path: Path) -> tuple[int, int]:
    """Return (width, height) of primary video stream, defaulting to (1920, 1080)."""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=p=0", str(video_path)],
            capture_output=True, text=True, timeout=6,
        )
        line = next(ln for ln in r.stdout.splitlines() if ln.strip())
        w_s, h_s = line.strip().split(",")[:2]
        w, h = int(w_s), int(h_s)
        if w > 0 and h > 0:
            return w, h
    except Exception:
        pass
    return 1920, 1080


def probe_video_fps(video_path: Path) -> float:
    """Return rational frame rate of primary video stream, defaulting to 30.0."""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=avg_frame_rate", "-of", "csv=p=0", str(video_path)],
            capture_output=True, text=True, timeout=6,
        )
        raw = next(ln for ln in r.stdout.splitlines() if ln.strip()).strip()
        if "/" in raw:
            num, den = raw.split("/", 1)
            val = float(num) / max(float(den), 1.0)
        else:
            val = float(raw)
        if 10.0 <= val <= 120.0:
            return round(val, 3)
    except Exception:
        pass
    return 30.0


def detect_cuts_from_gray(
    frames: "np.ndarray",
    fps: float = 4.0,
    threshold: float = 26.0,
    min_gap_s: float = 0.6,
) -> list[float]:
    """Pure array scene-cut detector over (N, H, W) uint8 grayscale frames."""
    if np is None or len(frames) < 2:
        return []
    cuts: list[float] = []
    min_frames = max(1, int(round(min_gap_s * fps)))
    last_i = -min_frames
    prev = frames[0].astype(np.float32)
    for i in range(1, len(frames)):
        cur = frames[i].astype(np.float32)
        diff = float(np.mean(np.abs(cur - prev)))
        prev = cur
        if diff >= threshold and (i - last_i) >= min_frames:
            cuts.append(round(i / max(fps, 0.1), 3))
            last_i = i
    return cuts


def detect_shot_cuts(
    video_path: Path,
    start_s: float,
    length_s: float,
    fps: float = 4.0,
    threshold: float = 26.0,
) -> list[float]:
    """Fast 48x27 single-pipe scene cut detection (<0.2s per 60s clip)."""
    if not HAVE_CV or length_s <= 1.0:
        return []
    w, h = 48, 27
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-ss", f"{max(0.0, start_s):.3f}", "-t", f"{max(1.0, length_s):.3f}",
        "-i", str(video_path),
        "-an", "-vf", f"fps={fps},scale={w}:{h}",
        "-f", "rawvideo", "-pix_fmt", "gray", "-",
    ]
    try:
        raw = subprocess.run(cmd, capture_output=True, timeout=45).stdout
    except Exception:
        return []
    frame_bytes = w * h
    n = len(raw) // frame_bytes
    if n < 2:
        return []
    arr = np.frombuffer(raw[: n * frame_bytes], dtype=np.uint8).reshape(n, h, w)
    return detect_cuts_from_gray(arr, fps=fps, threshold=threshold)


_CASCADE_CACHE: dict[str, "cv2.CascadeClassifier | None"] = {}


def _get_cascade(filename: str):
    """Return cached OpenCV Haar cascade classifier if present on disk."""
    if not HAVE_CV:
        return None
    if filename not in _CASCADE_CACHE:
        p = Path(cv2.data.haarcascades) / filename
        _CASCADE_CACHE[filename] = cv2.CascadeClassifier(str(p)) if p.exists() else None
    return _CASCADE_CACHE[filename]


def _box_iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ax0, ay0, aw, ah = a[:4]
    bx0, by0, bw, bh = b[:4]
    ax1, ay1 = ax0 + aw, ay0 + ah
    bx1, by1 = bx0 + bw, by0 + bh
    ix0, iy0 = max(ax0, bx0), max(ay0, by0)
    ix1, iy1 = min(ax1, bx1), min(ay1, by1)
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    union = max(1e-6, aw * ah + bw * bh - inter)
    return inter / union


def _merge_multiangle_boxes(
    tagged: list[tuple[float, float, float, float, str]],
    iou_thr: float = 0.35,
) -> list[tuple[float, float, float, float, str]]:
    """Deduplicate overlapping frontal & left/right profile detections cleanly."""
    if len(tagged) <= 1:
        return tagged
    pri = {"front": 2, "prof_l": 1, "prof_r": 1}
    ordered = sorted(tagged, key=lambda b: (pri.get(b[4], 0), b[2] * b[3]), reverse=True)
    kept: list[tuple[float, float, float, float, str]] = []
    for cand in ordered:
        if any(_box_iou(cand, k) >= iou_thr for k in kept):
            continue
        kept.append(cand)
    return kept


def _detect_faces_on_gray(
    gray_img: "np.ndarray",
    kind: str | None,
    det,
    include_profile: bool = True,
) -> list[tuple[float, float, float, float, str]]:
    """Detect faces on one grayscale frame, returning normalized (x, y, w, h, orientation_tag)."""
    gh, gw = gray_img.shape[:2]
    if gh < 16 or gw < 16:
        return []
    raw_tagged: list[tuple[float, float, float, float, str]] = []
    if kind == "yunet" and det is not None:
        det.setInputSize((gw, gh))
        bgr = cv2.cvtColor(gray_img, cv2.COLOR_GRAY2BGR)
        _, faces = det.detect(bgr)
        if faces is not None:
            for row in faces:
                fx, fy, fw, fh = float(row[0]), float(row[1]), float(row[2]), float(row[3])
                raw_tagged.append((
                    max(0.0, fx / gw), max(0.0, fy / gh),
                    max(0.01, fw / gw), max(0.01, fh / gh),
                    "front",
                ))
    if kind == "haar" and det is not None:
        min_sz = max(22, int(gw * 0.036))
        max_sz = int(gw * 0.36)
        eq = cv2.equalizeHist(gray_img)
        for (fx, fy, fw, fh) in det.detectMultiScale(
            eq, scaleFactor=1.12, minNeighbors=4, minSize=(min_sz, min_sz), maxSize=(max_sz, max_sz),
        ):
            bx, by, bw, bh = fx / gw, fy / gh, fw / gw, fh / gh
            if (by + bh * 0.5) > 0.72 and bw < 0.14:
                continue
            raw_tagged.append((bx, by, bw, bh, "front"))
        if include_profile:
            pc = _get_cascade("haarcascade_profileface.xml")
            if pc is not None:
                for (fx, fy, fw, fh) in pc.detectMultiScale(
                    eq, scaleFactor=1.12, minNeighbors=5, minSize=(min_sz, min_sz), maxSize=(max_sz, max_sz),
                ):
                    bx, by, bw, bh = fx / gw, fy / gh, fw / gw, fh / gh
                    if (by + bh * 0.5) > 0.72 and bw < 0.14:
                        continue
                    raw_tagged.append((bx, by, bw, bh, "prof_l"))
                for (fx, fy, fw, fh) in pc.detectMultiScale(
                    cv2.flip(eq, 1), scaleFactor=1.12, minNeighbors=5, minSize=(min_sz, min_sz), maxSize=(max_sz, max_sz),
                ):
                    bx, by, bw, bh = max(0.0, 1.0 - (fx + fw) / gw), fy / gh, fw / gw, fh / gh
                    if (by + bh * 0.5) > 0.72 and bw < 0.14:
                        continue
                    raw_tagged.append((bx, by, bw, bh, "prof_r"))
    return _merge_multiangle_boxes(raw_tagged)


def detect_letterbox_bounds(gray_frames: "np.ndarray | None") -> tuple[float, float]:
    """
    Detect uniform black cinema letterbox bars at top & bottom of 16:9 frames.
    Returns normalized (y_min, y_max) inside [0.0..1.0]; returns (0.0, 1.0) if none found.
    """
    if not HAVE_CV or gray_frames is None or len(gray_frames) < 1:
        return 0.0, 1.0
    step = max(1, len(gray_frames) // 6)
    med = np.median(gray_frames[::step], axis=0)
    gh = med.shape[0]
    if gh < 40:
        return 0.0, 1.0
    row_hi = np.percentile(med, 95, axis=1)
    top_px = int(np.argmax(row_hi > 22)) if np.any(row_hi > 22) else 0
    bot_px = int(np.argmax(row_hi[::-1] > 22)) if np.any(row_hi > 22) else 0
    top_n, bot_n = top_px / gh, bot_px / gh
    if top_n < 0.025 and bot_n < 0.025:
        return 0.0, 1.0
    if top_n > 0.15 or bot_n > 0.15 or abs(top_n - bot_n) > 0.045:
        return 0.0, 1.0
    if top_n + bot_n > 0.28:
        return 0.0, 1.0
    return round(top_n, 4), round(1.0 - bot_n, 4)


def _load_face_detector():
    """Return ('yunet', det) if YuNet ONNX weights exist locally, else ('haar', casc)."""
    if not HAVE_CV:
        return None, None
    here = Path(__file__).resolve().parent
    for cand in (
        here / "face_detection_yunet_2023mar.onnx",
        here / "assets" / "face_detection_yunet_2023mar.onnx",
    ):
        if cand.exists() and hasattr(cv2, "FaceDetectorYN"):
            try:
                det = cv2.FaceDetectorYN.create(str(cand), "", (320, 180), 0.72, 0.3, 12)
                return "yunet", det
            except Exception:
                pass
    casc = _get_cascade("haarcascade_frontalface_default.xml")
    if casc is not None:
        return "haar", casc
    return None, None


def sample_video_and_faces(
    video_path: Path,
    start_s: float,
    length_s: float,
    fps: float = 1.5,
    width: int = 640,
    max_samples: int = 40,
    include_profile: bool = True,
) -> tuple[list[tuple[float, list[tuple[float, float, float, float]]]], np.ndarray | None, tuple[int, int]]:
    """
    Decode scaled grayscale frames in one FFmpeg pipe and run multi-angle (frontal + left/right profile)
    face detection on each frame. Returns (detections, gray_stack, (src_w, src_h)).
    """
    src_w, src_h = probe_video_dims(video_path)
    if not HAVE_CV:
        return [], None, (src_w, src_h)

    eff_fps = min(fps, max_samples / max(length_s, 1.0))
    eff_fps = max(0.35, eff_fps)
    scaled_w = width
    scaled_h = max(2, int(round(scaled_w * src_h / max(src_w, 1))) // 2 * 2)
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-ss", f"{max(0.0, start_s):.3f}", "-t", f"{max(1.0, length_s):.3f}",
        "-i", str(video_path),
        "-an", "-vf", f"fps={eff_fps:.4f},scale={scaled_w}:{scaled_h}",
        "-f", "rawvideo", "-pix_fmt", "gray", "-",
    ]
    try:
        raw = subprocess.run(cmd, capture_output=True, timeout=60).stdout
    except Exception:
        return [], None, (src_w, src_h)

    frame_bytes = scaled_w * scaled_h
    n = len(raw) // frame_bytes
    if n < 1:
        return [], None, (src_w, src_h)
    gray = np.frombuffer(raw[: n * frame_bytes], dtype=np.uint8).reshape(n, scaled_h, scaled_w)

    kind, det = _load_face_detector()
    detections: list[tuple[float, list[tuple[float, float, float, float]]]] = []
    for i in range(n):
        t_rel = round(i / eff_fps, 3)
        tagged = _detect_faces_on_gray(gray[i], kind, det, include_profile=include_profile)
        detections.append((t_rel, [b[:4] for b in tagged]))

    return detections, gray, (src_w, src_h)


def detect_static_panels(
    gray_frames: "np.ndarray | None",
    face_detections: list | None = None,
) -> tuple[float, float]:
    """
    Detect persistent static chat columns / HUD overlay panels along the left/right edges
    (outer 22% strips) where spatial edges are dense but temporal pixel motion is very low
    and no face occupies the strip. Returns (safe_x_min, safe_x_max) normalized in [0..1].
    """
    if not HAVE_CV or gray_frames is None or len(gray_frames) < 4:
        return 0.0, 1.0

    _, h, w = gray_frames.shape
    strip_w = max(8, int(w * 0.22))
    # Subsample up to 12 evenly spaced frames
    step = max(1, len(gray_frames) // 12)
    sub = gray_frames[::step].astype(np.float32)
    t_std = np.std(sub, axis=0)

    # Check if persistent faces exist inside left/right strips (so we never mask a face cam)
    left_face_hits = 0
    right_face_hits = 0
    for _, boxes in (face_detections or []):
        for (fx, fy, fw, fh) in boxes:
            cx = fx + fw / 2.0
            if cx < 0.24:
                left_face_hits += 1
            elif cx > 0.76:
                right_face_hits += 1

    safe_min, safe_max = 0.0, 1.0
    mid = sub[len(sub) // 2].astype(np.uint8)
    edges = cv2.Canny(mid, 60, 160)

    if left_face_hits < 2:
        l_std = float(np.mean(t_std[:, :strip_w]))
        l_edge = float(np.mean(edges[:, :strip_w] > 0))
        if l_std < 9.0 and l_edge > 0.06:
            safe_min = 0.22

    if right_face_hits < 2:
        r_std = float(np.mean(t_std[:, w - strip_w :]))
        r_edge = float(np.mean(edges[:, w - strip_w :] > 0))
        if r_std < 9.0 and r_edge > 0.06:
            safe_max = 0.78

    if safe_max - safe_min < 0.5:
        return 0.0, 1.0
    return safe_min, safe_max


class HoldMove:
    """
    Hysteretic virtual cameraman state machine:
      - Holds camera rock-steady while target stays inside deadzone.
      - Pans smoothly with bounded velocity when target leaves deadzone.
      - Snaps instantaneously at hard shot cuts so framing never glides across cuts.
    """

    def __init__(
        self,
        initial_x: float = 0.5,
        deadzone: float = 0.055,
        max_speed: float = 0.42,
        min_x: float = 0.0,
        max_x: float = 1.0,
    ):
        self.min_x = min_x
        self.max_x = max_x
        self.x = self._clamp(initial_x)
        self.deadzone = deadzone
        self.max_speed = max_speed

    def _clamp(self, val: float) -> float:
        return max(self.min_x, min(self.max_x, val))

    def update(self, target_x: float | None, dt: float, is_cut: bool = False) -> float:
        if target_x is None:
            return self.x
        t = self._clamp(target_x)
        if is_cut:
            self.x = t
            return self.x
        delta = t - self.x
        if abs(delta) <= self.deadzone:
            return self.x
        max_step = self.max_speed * max(0.0, dt)
        if abs(delta) <= max_step:
            self.x = t
        else:
            self.x += max_step if delta > 0 else -max_step
        self.x = self._clamp(self.x)
        return self.x


def _pick_primary_center(boxes: list[tuple[float, float, float, float]], prev_x: float) -> float | None:
    if not boxes:
        return None
    if len(boxes) == 1:
        b = boxes[0]
        return b[0] + b[2] / 2.0
    # Score largest face boosted slightly by proximity to previous tracked position
    best_x = None
    best_sc = -1.0
    for (fx, fy, fw, fh) in boxes:
        cx = fx + fw / 2.0
        area = fw * fh
        prox = max(0.2, 1.0 - abs(cx - prev_x))
        sc = area * (0.65 + 0.35 * prox)
        if sc > best_sc:
            best_sc = sc
            best_x = cx
    return best_x


def _filter_sports_detections(
    detections: list[tuple[float, list[tuple[float, float, float, float]]]],
) -> list[tuple[float, list[tuple[float, float, float, float]]]]:
    """
    Filter out small crowd/spectator false face detections in sports/cricket broadcasts so
    wide pitch shots stay locked on the center pitch while genuine player close-ups still track.
    """
    pre_filtered: list[tuple[float, list[tuple[float, float, float, float]]]] = []
    for t_rel, boxes in detections:
        kept = []
        for (fx, fy, fw, fh) in boxes:
            cx = fx + fw / 2.0
            cy = fy + fh / 2.0
            area = fw * fh
            if fw < 0.068 or fh < 0.12 or area < 0.011 or cy > 0.68:
                continue
            # Crowd/boundary bleachers live on outer left/right wings; ignore unless big foreground close-up
            if (cx < 0.24 or cx > 0.76) and area < 0.026:
                continue
            kept.append((fx, fy, fw, fh))
        pre_filtered.append((t_rel, kept))

    # Temporal continuity check: reject isolated 1-frame outlier boxes when nearby frames jump wildly
    out: list[tuple[float, list[tuple[float, float, float, float]]]] = []
    n = len(pre_filtered)
    for i, (t_rel, boxes) in enumerate(pre_filtered):
        verified = []
        for b in boxes:
            cx = b[0] + b[2] / 2.0
            cy = b[1] + b[3] / 2.0
            area = b[2] * b[3]
            if area >= 0.032:
                verified.append(b)
                continue
            has_neighbor = False
            for j in range(max(0, i - 2), min(n, i + 3)):
                if j == i or abs(pre_filtered[j][0] - t_rel) > 1.5:
                    continue
                for nb in pre_filtered[j][1]:
                    ncx = nb[0] + nb[2] / 2.0
                    ncy = nb[1] + nb[3] / 2.0
                    if abs(ncx - cx) <= 0.15 and abs(ncy - cy) <= 0.15:
                        has_neighbor = True
                        break
                if has_neighbor:
                    break
            if has_neighbor:
                verified.append(b)
        out.append((t_rel, verified))
    return out


def compute_holdmove_track(
    detections: list[tuple[float, list[tuple[float, float, float, float]]]],
    cuts: list[float],
    duration: float,
    initial_x: float = 0.5,
    deadzone: float = 0.055,
    max_speed: float = 0.42,
    safe_bounds: tuple[float, float] = (0.0, 1.0),
    sports_mode: bool = False,
) -> list[tuple[float, float]]:
    """
    Produce simplified piecewise (t_rel, center_x_norm) path from face detections + shot cuts.
    Splits detections per scene segment so every shot cut gets a crisp subject snap.
    In sports_mode (cricket/sports), wide shots without close-up faces anchor to center pitch (0.50).
    """
    if sports_mode and detections:
        detections = _filter_sports_detections(detections)

    mid_default = max(safe_bounds[0], min(safe_bounds[1], 0.5)) if (safe_bounds[0] <= 0.5 <= safe_bounds[1]) else (safe_bounds[0] + safe_bounds[1]) / 2.0
    if not detections:
        return [(0.0, mid_default), (max(duration, 1.0), mid_default)]

    cut_pts = sorted(c for c in cuts if 0.25 < c < max(duration - 0.25, 0.3))
    boundaries = [0.0] + cut_pts + [max(duration, 1.0)]

    # Pre-seed initial position with first non-empty detection
    first_nonempty = next((b for _, b in detections if b), None)
    if sports_mode:
        # Start near center unless very first shot opens on a clear close-up face
        init_dets = [b for t, b in detections if t <= min(2.0, boundaries[1]) and b]
        init_x = _pick_primary_center(init_dets[0], initial_x) if init_dets else mid_default
    else:
        init_x = _pick_primary_center(first_nonempty, initial_x) if first_nonempty else mid_default
    cam = HoldMove(
        initial_x=init_x if init_x is not None else mid_default,
        deadzone=deadzone,
        max_speed=max_speed,
        min_x=safe_bounds[0],
        max_x=safe_bounds[1],
    )

    raw_pts: list[tuple[float, float]] = []
    cut_anchors: set[float] = set()
    for seg_idx in range(len(boundaries) - 1):
        seg_a, seg_b = boundaries[seg_idx], boundaries[seg_idx + 1]
        seg_dets = [(t, b) for t, b in detections if seg_a - 0.05 <= t < seg_b]
        # Compute dominant median center inside this shot for crisp initial cut snap
        centers = [_pick_primary_center(b, cam.x) for _, b in seg_dets if b]
        centers = [c for c in centers if c is not None]
        is_cut_start = seg_idx > 0
        if is_cut_start:
            prev_x = cam.x
            if centers and (not sports_mode or len(centers) >= max(1, len(seg_dets) // 3)):
                snap_c = sorted(centers)[len(centers) // 2]
                cam.update(snap_c, dt=0.0, is_cut=True)
            elif sports_mode:
                # Wide pitch / action shot cut with no foreground face: snap back to center pitch
                cam.update(mid_default, dt=0.0, is_cut=True)
            # Hold previous framing steady up to the cut, then snap sharply at seg_a
            if raw_pts and abs(cam.x - prev_x) >= 0.005:
                t_pre = round(max(raw_pts[-1][0] + 0.01, seg_a - 0.02), 3)
                raw_pts.append((t_pre, round(prev_x, 4)))
                cut_anchors.add(t_pre)
            t_cur = round(seg_a, 3)
            raw_pts.append((t_cur, round(cam.x, 4)))
            cut_anchors.add(t_cur)
        elif seg_idx == 0:
            raw_pts.append((0.0, round(cam.x, 4)))

        prev_t = seg_a
        last_face_t = seg_a
        for t_rel, boxes in seg_dets:
            dt = max(0.0, t_rel - prev_t)
            prev_t = t_rel
            target = _pick_primary_center(boxes, cam.x)
            if target is not None:
                last_face_t = t_rel
            elif sports_mode and (t_rel - last_face_t) >= 1.2:
                # Wide sports/pitch shot resumed without close-up cut detection -> return to pitch center
                target = mid_default
            x_val = cam.update(target, dt=dt, is_cut=False)
            raw_pts.append((round(t_rel, 3), round(x_val, 4)))

    # Simplify nearly flat points while preserving all cut-snap pairs (cap <= 16 segments)
    if len(raw_pts) <= 2:
        return raw_pts if raw_pts else [(0.0, mid_default)]

    simplified = [raw_pts[0]]
    for pt in raw_pts[1:-1]:
        is_anchor = pt[0] in cut_anchors
        if is_anchor or (abs(pt[1] - simplified[-1][1]) >= 0.018 and (pt[0] - simplified[-1][0]) >= 0.2):
            simplified.append(pt)
    simplified.append((round(max(duration, raw_pts[-1][0]), 3), raw_pts[-1][1]))
    while len(simplified) > 17:
        # Merge smallest interior non-anchor deviation first
        best_rm = 1
        best_diff = 999.0
        for i in range(1, len(simplified) - 1):
            pen = 50.0 if simplified[i][0] in cut_anchors else 0.0
            d = pen + abs(simplified[i][1] - simplified[i - 1][1]) + abs(simplified[i + 1][1] - simplified[i][1])
            if d < best_diff:
                best_diff = d
                best_rm = i
        simplified.pop(best_rm)
    return simplified


def compile_piecewise_x_expr(
    keyframes: list[tuple[float, float]],
    src_w: int,
    crop_w: int,
    safe_bounds: tuple[float, float] = (0.0, 1.0),
) -> str:
    """
    Compile normalized center_x keyframes [(t, cx_norm), ...] into a bounded
    FFmpeg horizontal crop `x` expression clamped within safe_bounds.
    """
    min_left = max(0, int(round(safe_bounds[0] * src_w)))
    max_left = max(min_left, min(src_w - crop_w, int(round(safe_bounds[1] * src_w)) - crop_w))

    def left_px(cx: float) -> int:
        px = int(round(cx * src_w - crop_w / 2.0))
        px = max(min_left, min(max_left, px))
        return px - (px % 2)

    if not keyframes:
        cx = (safe_bounds[0] + safe_bounds[1]) / 2.0
        return str(left_px(cx))

    xs = [(t, left_px(cx)) for t, cx in keyframes]
    if all(x == xs[0][1] for _, x in xs):
        return str(xs[0][1])

    # Build nested FFmpeg `if(lt(t, t_next), ..., ...)` expression backwards
    expr = str(xs[-1][1])
    for i in range(len(xs) - 2, -1, -1):
        t0, x0 = xs[i]
        t1, x1 = xs[i + 1]
        dt = max(0.05, t1 - t0)
        if x0 == x1:
            seg_expr = str(x0)
        elif abs(x1 - x0) > crop_w * 0.25 and dt <= 0.35:
            # Crisp cut snap
            seg_expr = str(x0)
        else:
            slope = (x1 - x0) / dt
            seg_expr = f"{x0}+{slope:.2f}*(t-{t0:.3f})"
        expr = f"if(lt(t,{t1:.3f}),{seg_expr},{expr})"
    return expr


def reaction_zoom_suffix(
    target_w: int,
    target_h: int,
    length_s: float,
    peak_rel_s: float | None = None,
    boost: float = 0.12,
    fps: float = 30.0,
) -> str:
    """
    Smooth 12% reaction punch-in zoom FFmpeg filter chain applied after 9:16 scaling.
    Uses constant-output zoompan (never reallocates swscale frame buffers mid-stream).
    Ramps in ~0.35s before peak, holds ~1.6s, eases out ~0.55s.
    """
    if length_s < 4.0 or boost <= 0.01:
        return ""
    pk = peak_rel_s if (peak_rel_s is not None and 1.0 <= peak_rel_s <= length_s - 1.5) else (length_s * 0.52)
    t_in_s = max(0.2, pk - 0.5)
    t_hold_s = min(length_s - 0.8, t_in_s + 0.35)
    t_out_s = min(length_s - 0.5, t_hold_s + 1.6)
    t_end = min(length_s - 0.1, t_out_s + 0.55)
    if t_end <= t_in_s + 0.8:
        return ""
    z_expr = (
        f"1+if(between(it,{t_in_s:.2f},{t_hold_s:.2f}),{boost}*((it-{t_in_s:.2f})/{max(0.1, t_hold_s - t_in_s):.2f}),"
        f"if(between(it,{t_hold_s:.2f},{t_out_s:.2f}),{boost},"
        f"if(between(it,{t_out_s:.2f},{t_end:.2f}),{boost}*(1-(it-{t_out_s:.2f})/{max(0.1, t_end - t_out_s):.2f}),0)))"
    )
    return (
        f",zoompan=z='{z_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
        f":d=1:s={target_w}x{target_h}:fps={fps:.3f}"
    )


def build_pre_upscale_crop_filter(
    video_path: Path,
    start_s: float,
    length_s: float,
    sports_mode: bool = False,
) -> str:
    """
    Build native-resolution 9:16 dynamic HoldMove crop filter WITHOUT upscaling yet,
    for feeding pure unstretched frames directly into Real-ESRGAN NCNN 4K upscaling.
    """
    src_w, src_h = probe_video_dims(video_path)
    crop_w = int(src_h * 9 / 16) // 2 * 2
    crop_w = min(src_w, max(64, crop_w))
    cuts = detect_shot_cuts(video_path, start_s, length_s, threshold=20.0 if sports_mode else 26.0)
    detections, gray, _ = sample_video_and_faces(video_path, start_s, length_s)
    safe_bounds = detect_static_panels(gray, detections)
    keyframes = compute_holdmove_track(
        detections, cuts, length_s, safe_bounds=safe_bounds, sports_mode=sports_mode,
    )
    x_expr = compile_piecewise_x_expr(keyframes, src_w, crop_w, safe_bounds=safe_bounds)
    return f"crop=w={crop_w}:h={src_h}:x='{x_expr}':y=0"


def build_dynamic_crop_filter(
    video_path: Path,
    start_s: float,
    length_s: float,
    target_w: int = 1080,
    target_h: int = 1920,
    reaction_zoom: bool = True,
    peak_rel_s: float | None = None,
    sports_mode: bool = False,
    enhance: str = "off",
    content_hint: str = "",
) -> str:
    """
    Full cut-aware HoldMove dynamic crop + static edge-panel exclusion + optional
    GPU neural shader upscaling (FSRCNNX/ArtCNN + libplacebo + CAS) + reaction punch-in zoom.
    """
    src_w, src_h = probe_video_dims(video_path)
    fps = probe_video_fps(video_path)
    crop_w = int(src_h * 9 / 16) // 2 * 2
    crop_w = min(src_w, max(64, crop_w))
    cuts = detect_shot_cuts(video_path, start_s, length_s, threshold=20.0 if sports_mode else 26.0)
    detections, gray, _ = sample_video_and_faces(video_path, start_s, length_s)
    safe_bounds = detect_static_panels(gray, detections)
    keyframes = compute_holdmove_track(
        detections, cuts, length_s, safe_bounds=safe_bounds, sports_mode=sports_mode,
    )
    x_expr = compile_piecewise_x_expr(keyframes, src_w, crop_w, safe_bounds=safe_bounds)
    out_fps = 30.0 if (target_h >= 3800 and fps > 35.0) else fps
    rz = reaction_zoom_suffix(target_w, target_h, length_s, peak_rel_s=peak_rel_s, fps=out_fps) if reaction_zoom else ""
    fps_prefix = "fps=30," if (target_h >= 3800 and fps > 35.0 and not rz) else ""

    scale_expr = f"scale={target_w}:{target_h}:flags=lanczos,unsharp=5:5:0.5:5:5:0.0"
    if (enhance or "off").lower() not in ("off", "none", ""):
        try:
            import enhancer_engine
            _, sc_frag = enhancer_engine.build_placebo_scale_filter(
                target_w, target_h, enhance=enhance, content_hint=content_hint,
            )
            if sc_frag:
                scale_expr = sc_frag
        except Exception:
            pass

    return (
        f"crop=w={crop_w}:h={src_h}:x='{x_expr}':y=0,"
        f"{fps_prefix}{scale_expr}{rz},format=yuv420p,setsar=1"
    )


def snap_to_webcam_border(
    gray_frames: "np.ndarray | None",
    box_norm: tuple[float, float, float, float],
    target_aspect: float,
) -> tuple[float, float, float, float]:
    """
    Expand/snap a face-derived webcam estimate to the physical rectangle borders
    using a temporal median frame edge gradient, keeping full faces + co-streamers intact.
    """
    x, y, w, h = box_norm
    if not HAVE_CV or gray_frames is None or len(gray_frames) < 2:
        return box_norm

    step = max(1, len(gray_frames) // 6)
    med = np.median(gray_frames[::step], axis=0).astype(np.uint8)
    gh, gw = med.shape

    gx = np.abs(cv2.Sobel(med, cv2.CV_32F, 1, 0, ksize=3))
    gy = np.abs(cv2.Sobel(med, cv2.CV_32F, 0, 1, ksize=3))

    x0_p, y0_p = max(0, int(x * gw)), max(0, int(y * gh))
    x1_p, y1_p = min(gw - 1, int((x + w) * gw)), min(gh - 1, int((y + h) * gh))
    row_lo, row_hi = max(0, y0_p), min(gh, max(y0_p + 10, y1_p))
    col_lo, col_hi = max(0, x0_p), min(gw, max(x0_p + 10, x1_p))

    # Snap outer borders if a crisp vertical/horizontal border exists within 15% of frame edges
    if x < 0.06:
        x0_p = 0
    if x + w > 0.94:
        x1_p = gw
    if y < 0.06:
        y0_p = 0
    if y + h > 0.94:
        y1_p = gh

    # Look outward slightly up to +12% width/height for strong border edge lines
    search_r = min(gw - 1, int(min(0.55 * gw, (x + w + 0.14) * gw)))
    if x < 0.25 and search_r > x1_p + 8:
        col_scores = np.mean(gx[row_lo:row_hi, x1_p:search_r], axis=0)
        if len(col_scores) > 0:
            pk = int(np.argmax(col_scores))
            if col_scores[pk] > np.mean(col_scores) * 2.1:
                x1_p = x1_p + pk

    search_t = max(0, int((y - 0.12) * gh))
    if y > 0.35 and y0_p - search_t > 8:
        row_scores = np.mean(gy[search_t:y0_p, col_lo:col_hi], axis=1)
        if len(row_scores) > 0:
            pk = int(np.argmax(row_scores))
            if row_scores[pk] > np.mean(row_scores) * 2.1:
                y0_p = search_t + pk

    nx = max(0.0, x0_p / gw)
    ny = max(0.0, y0_p / gh)
    nw = min(0.54, max(0.18, (x1_p - x0_p) / gw))
    nh = min(0.56, max(0.18, (y1_p - y0_p) / gh))

    # Keep desired target aspect gently without clipping horizontal people in wide cams
    desired_h = nw / max(0.5, target_aspect)
    if desired_h > nh and ny + desired_h <= 1.0:
        if ny > 0.45:
            ny = max(0.0, ny + nh - desired_h)
        nh = desired_h

    nw = min(nw, 1.0 - nx)
    nh = min(nh, 1.0 - ny)
    return (round(nx, 3), round(ny, 3), round(nw, 3), round(nh, 3))


def detect_webcam_and_dual(
    video_path: Path,
    start_s: float,
    length_s: float,
    share: float = 0.36,
) -> dict | None:
    """
    Detect webcam rectangle + co-streamer / dual-speaker geometry.
    Properly groups 2-person corner cams (e.g., MrBeast + Karl) into one full box,
    plus returns speaker1/speaker2 centers for dual-speaker / duo_split / podcast_cut.
    """
    detections, gray, _ = sample_video_and_faces(video_path, start_s, length_s, fps=1.5, max_samples=16)
    all_faces = [b for _, boxes in detections for b in boxes]
    if len(all_faces) < 2:
        return None

    # Cluster faces by 2D proximity
    clusters: list[list[tuple[float, float, float, float]]] = []
    for f in all_faces:
        cx, cy = f[0] + f[2] / 2.0, f[1] + f[3] / 2.0
        for g in clusters:
            gcx = sum(x[0] + x[2] / 2.0 for x in g) / len(g)
            gcy = sum(x[1] + x[3] / 2.0 for x in g) / len(g)
            if abs(cx - gcx) < 0.08 and abs(cy - gcy) < 0.09:
                g.append(f)
                break
        else:
            clusters.append([f])

    persistent = [g for g in clusters if len(g) >= 2]
    if not persistent:
        return None

    def avg_box(g):
        n = len(g)
        return (
            float(sum(b[0] for b in g) / n),
            float(sum(b[1] for b in g) / n),
            float(sum(b[2] for b in g) / n),
            float(sum(b[3] for b in g) / n),
        )

    def _count_profile_hits(roi_stack) -> int:
        if not HAVE_CV or roi_stack is None or len(roi_stack) < 2 or roi_stack.shape[1] < 20 or roi_stack.shape[2] < 20:
            return 0
        hits_p = 0
        try:
            pxml = Path(cv2.data.haarcascades) / "haarcascade_profileface.xml"
            if not pxml.exists():
                return 0
            pcasc = cv2.CascadeClassifier(str(pxml))
            for fr in roi_stack:
                eq = cv2.equalizeHist(fr)
                for sample in (eq, cv2.flip(eq, 1)):
                    if len(pcasc.detectMultiScale(sample, 1.12, 3, minSize=(18, 18))) > 0:
                        hits_p += 1
                        break
        except Exception:
            pass
        return hits_p

    med_edges: list[tuple] = []

    def _has_static_corner_box(y_lo_n: float, y_hi_n: float, find_left: bool) -> bool:
        if not HAVE_CV or gray is None or len(gray) < 2:
            return False
        gh, gw = gray.shape[1], gray.shape[2]
        if not med_edges:
            med = np.median(gray[::max(1, len(gray) // 6)], axis=0).astype(np.uint8)
            med_edges.append(np.abs(cv2.Sobel(med, cv2.CV_32F, 1, 0, ksize=3)))
            med_edges.append(np.abs(cv2.Sobel(med, cv2.CV_32F, 0, 1, ksize=3)))
        gx_m, gy_m = med_edges[0], med_edges[1]
        y0_p = max(0, int(y_lo_n * gh))
        y1_p = min(gh, int(y_hi_n * gh))
        x0_p, x1_p = (0, int(0.18 * gw)) if find_left else (int(0.82 * gw), gw)
        if y1_p - y0_p < 18 or x1_p - x0_p < 18:
            return False
        ix0 = max(2, x0_p + int(0.04 * gw))
        ix1 = min(gw - 2, x1_p - int(0.02 * gw))
        if ix1 <= ix0:
            return False
        vx = float(np.max(np.mean(gx_m[y0_p:y1_p, ix0:ix1], axis=0)))
        htop = float(np.max(np.mean(gy_m[max(2, y0_p - 10):min(gh, y0_p + 25), x0_p:x1_p], axis=1)))
        hbot = float(np.max(np.mean(gy_m[max(0, y1_p - 25):min(gh - 2, y1_p + 10), x0_p:x1_p], axis=1)))
        roi = gray[::max(1, len(gray) // 6), y0_p:y1_p, x0_p:x1_p]
        opp_std = float(np.mean(np.std(roi.astype(np.float32), axis=0))) if roi.size else 0.0
        # Real opposite corner overlay box has sharp static borders (Kai: vx>170, h>200) vs gameplay (<45)
        return vx >= 95.0 and htop >= 100.0 and hbot >= 100.0 and opp_std > 4.0

    c_boxes = sorted([(len(g), avg_box(g)) for g in persistent], key=lambda x: -x[0])

    # Check if two persistent corner faces truly share one corner webcam (matching scale + co-occurring frames)
    prim_hits, primary = c_boxes[0]
    px0, py0, pw, ph = primary
    pcx, pcy = px0 + pw / 2.0, py0 + ph / 2.0

    def _co_occur_frames(a_box: tuple[float, float, float, float], b_box: tuple[float, float, float, float]) -> int:
        ax, ay = a_box[0] + a_box[2] / 2.0, a_box[1] + a_box[3] / 2.0
        bx, by = b_box[0] + b_box[2] / 2.0, b_box[1] + b_box[3] / 2.0
        n_co = 0
        for _, fboxes in detections:
            has_a = any(abs((fb[0] + fb[2] / 2.0) - ax) < 0.09 and abs((fb[1] + fb[3] / 2.0) - ay) < 0.10 for fb in fboxes)
            has_b = any(abs((fb[0] + fb[2] / 2.0) - bx) < 0.09 and abs((fb[1] + fb[3] / 2.0) - by) < 0.10 for fb in fboxes)
            if has_a and has_b:
                n_co += 1
        return n_co

    duo_partners = []
    for ohits, ob in c_boxes[1:]:
        ocx, ocy = ob[0] + ob[2] / 2.0, ob[1] + ob[3] / 2.0
        scale_r = ob[2] / max(pw, 0.01)
        if (
            ohits >= max(3, int(prim_hits * 0.25))
            and 0.45 <= scale_r <= 1.95
            and abs(pcy - ocy) < 0.16
            and 0.05 < abs(pcx - ocx) < 0.34
            and _co_occur_frames(primary, ob) >= 2
        ):
            duo_partners.append(ob)

    # Check adjacent peer zone only for verified angled profile faces (never raw gameplay motion!)
    if not duo_partners and gray is not None and len(gray) >= 2 and (pcy > 0.48 or pcy < 0.36):
        gh, gw = gray.shape[1], gray.shape[2]
        band_y0 = max(0, int((py0 - 0.14) * gh))
        band_y1 = min(gh, int((py0 + ph + 0.24) * gh))
        step_g = max(1, len(gray) // 6)
        if 0.14 <= pcx <= 0.42:
            sub_px1 = max(24, int((px0 - 0.01) * gw))
            roi_stack = gray[::step_g, band_y0:band_y1, :sub_px1]
            if _count_profile_hits(roi_stack) >= 2:
                duo_partners.append((0.02, py0, max(0.08, px0 - 0.04), ph))
        elif 0.58 <= pcx <= 0.86:
            sub_px0 = min(gw - 24, int((px0 + pw + 0.01) * gw))
            roi_stack = gray[::step_g, band_y0:band_y1, sub_px0:]
            if _count_profile_hits(roi_stack) >= 2:
                duo_partners.append((px0 + pw + 0.02, py0, max(0.08, 0.98 - (px0 + pw)), ph))

    # Corner-weighted webcam selector
    min_x, min_y = px0, py0
    max_x, max_y = px0 + pw, py0 + ph
    is_duo_cam = False
    speaker1 = pcx
    speaker2 = pcx
    if duo_partners and (pcx < 0.48 or pcx > 0.52) and (pcy < 0.35 or pcy > 0.48):
        partner = duo_partners[0]
        min_x = min(min_x, partner[0])
        min_y = min(min_y, partner[1])
        max_x = max(max_x, partner[0] + partner[2])
        max_y = max(max_y, partner[1] + partner[3])
        is_duo_cam = True
        xs = sorted([pcx, partner[0] + partner[2] / 2.0])
        speaker1, speaker2 = xs[0], xs[1]
    elif len(c_boxes) >= 2:
        # Check left vs right full-screen speakers (podcast / IRL duo)
        xs = sorted([b[0] + b[2] / 2.0 for _, b in c_boxes[:3]])
        if xs[-1] - xs[0] > 0.25:
            speaker1, speaker2 = xs[0], xs[-1]

    # Expand tight face bounding union into clean webcam crop region
    face_w = max_x - min_x
    face_h = max_y - min_y
    pad_x = max(0.03, face_w * (0.14 if is_duo_cam else 0.95))
    pad_top = max(0.04, face_h * 0.55)
    pad_bot = max(0.05, face_h * 0.85)
    bx0 = 0.0 if (is_duo_cam and min_x < 0.12) else max(0.0, min_x - pad_x)
    bx1 = 1.0 if (is_duo_cam and max_x > 0.88) else min(1.0, max_x + pad_x)
    by0 = max(0.0, min_y - pad_top)
    by1 = min(1.0, max_y + pad_bot)

    aspect = (9.0 / 16.0) / max(0.15, share)
    left_cands = [(h, b) for h, b in c_boxes if (b[0] + b[2] / 2.0) < 0.24 and b[2] < 0.18]
    right_cands = [(h, b) for h, b in c_boxes if (b[0] + b[2] / 2.0) > 0.76 and b[2] < 0.18]
    if left_cands and right_cands and (left_cands[0][0] + right_cands[0][0]) >= 5:
        lb = left_cands[0][1]
        rb = right_cands[0][1]
        l_pad_x, l_pad_t, l_pad_b = max(0.03, lb[2] * 0.95), max(0.04, lb[3] * 0.55), max(0.05, lb[3] * 0.85)
        r_pad_x, r_pad_t, r_pad_b = max(0.03, rb[2] * 0.95), max(0.04, rb[3] * 0.55), max(0.05, rb[3] * 0.85)
        l_roi = (max(0.0, lb[0] - l_pad_x), max(0.0, lb[1] - l_pad_t), min(0.45, lb[2] + 2 * l_pad_x), min(0.65, lb[3] + l_pad_t + l_pad_b))
        rx0 = max(0.55, rb[0] - r_pad_x)
        r_roi = (rx0, max(0.0, rb[1] - r_pad_t), min(1.0 - rx0, rb[2] + 2 * r_pad_x), min(0.65, rb[3] + r_pad_t + r_pad_b))
        l_snap = snap_to_webcam_border(gray, l_roi, aspect)
        r_snap = snap_to_webcam_border(gray, r_roi, aspect)

    # Require persistent opposite faces, >=2 profile face hits, OR a static bordered webcam rectangle (never raw gameplay motion)
    def _probe_opposite_partner(primary_box: tuple[float, float, float, float], find_left: bool) -> tuple[float, float, float, float] | None:
        _, py, pw_p, ph_p = primary_box
        band_faces = [
            f for f in all_faces
            if f[2] < 0.16
            and 0.45 <= (f[2] / max(pw_p, 0.01)) <= 1.95
            and ((f[0] + f[2] / 2.0) < 0.15 if find_left else (f[0] + f[2] / 2.0) > 0.85)
            and abs((f[1] + f[3] / 2.0) - (py + ph_p / 2.0)) < 0.14
        ]
        if len(band_faces) >= 3:
            return band_faces[0]
        if gray is None or len(gray) < 2:
            return None
        gh, gw = gray.shape[1], gray.shape[2]
        y_lo_n = max(0.0, py - 0.14)
        y_hi_n = min(1.0, py + ph_p + 0.14)
        by_lo = int(y_lo_n * gh)
        by_hi = int(y_hi_n * gh)
        sx_lo, sx_hi = (0, max(20, int(0.16 * gw))) if find_left else (min(gw - 20, int(0.84 * gw)), gw)
        roi = gray[::max(1, len(gray) // 6), by_lo:by_hi, sx_lo:sx_hi]
        prof_hits = _count_profile_hits(roi)
        if prof_hits >= 2 or _has_static_corner_box(y_lo_n, y_hi_n, find_left):
            ox = 0.0 if find_left else max(0.85, 1.0 - max(0.125, pw_p))
            return (float(ox), float(max(0.02, py - 0.01)), float(max(0.06, min(0.12, pw_p))), float(ph_p))
        return None

    # Prefer strongest verified side first, then match an opposite-edge partner at compatible height
    def _best_matching_side(cands: list, ref_box: tuple[float, float, float, float] | None):
        if not cands:
            return None
        if ref_box is not None:
            ry = ref_box[1] + ref_box[3] / 2.0
            near = [(h, b) for h, b in cands if abs((b[1] + b[3] / 2.0) - ry) < 0.26]
            if near:
                return near[0][1]
            return None
        # Exclude narrow top-margin HUD UI false positives at y < 0.04 unless nothing else exists
        main_band = [(h, b) for h, b in cands if b[1] >= 0.05]
        return (main_band[0][1] if main_band else cands[0][1])

    top_left_hits = left_cands[0][0] if left_cands else 0
    top_right_hits = right_cands[0][0] if right_cands else 0
    if top_right_hits >= top_left_hits and right_cands:
        rb = _best_matching_side(right_cands, None)
        lb = _best_matching_side(left_cands, rb) or (_probe_opposite_partner(rb, True) if rb is not None else None)
    elif left_cands:
        lb = _best_matching_side(left_cands, None)
        rb = _best_matching_side(right_cands, lb) or (_probe_opposite_partner(lb, False) if lb is not None else None)
    else:
        lb = rb = None

    if lb is not None and rb is not None and (c_boxes[0][0] >= 5 or (left_cands and right_cands and (left_cands[0][0] + right_cands[0][0]) >= 5)):
        # Tightly frame opposite-edge co-streamer webcams without bleeding into mid-screen gameplay
        lw = max(0.115, min(0.165, lb[2] * 2.1))
        lh = min(0.28, max(0.18, lb[3] * 2.35))
        lx = 0.0 if lb[0] < 0.09 else max(0.0, min(0.22 - lw, lb[0] - (lw - lb[2]) / 2.0))
        ly = max(0.0, min(1.0 - lh, lb[1] - lb[3] * 0.55))

        rw = max(0.115, min(0.165, rb[2] * 2.1))
        rh = min(0.28, max(0.18, rb[3] * 2.35))
        rx = (1.0 - rw) if (rb[0] + rb[2] > 0.91) else max(0.78, min(1.0 - rw, rb[0] - (rw - rb[2]) / 2.0))
        ry = max(0.0, min(1.0 - rh, rb[1] - rb[3] * 0.55))

        l_snap = (round(float(lx), 3), round(float(ly), 3), round(float(lw), 3), round(float(lh), 3))
        r_snap = (round(float(rx), 3), round(float(ry), 3), round(float(rw), 3), round(float(rh), 3))
        hits_sum = (left_cands[0][0] if left_cands else 1) + (right_cands[0][0] if right_cands else 1)
        return {
            "cam": l_snap,
            "cam2": r_snap,
            "hits": int(max(c_boxes[0][0], hits_sum)),
            "is_duo_cam": True,
            "duo_mode": "opposite",
            "speaker1": round(float(lb[0] + lb[2] / 2.0), 3),
            "speaker2": round(float(rb[0] + rb[2] / 2.0), 3),
        }

    snapped = snap_to_webcam_border(gray, (bx0, by0, bx1 - bx0, by1 - by0), aspect)
    return {
        "cam": snapped,
        "hits": int(c_boxes[0][0]),
        "is_duo_cam": is_duo_cam,
        "speaker1": round(float(speaker1), 3),
        "speaker2": round(float(speaker2), 3),
    }


def _detect_relative_audio_dips(
    video_path: Path,
    start_s: float,
    length_s: float,
    bin_s: float = 0.25,
    drop_db: float = 5.5,
) -> list[float]:
    """
    Detect conversational pause / speaker-turn seams using adaptive relative RMS dips
    (works reliably even on outdoor cricket grounds where fixed -34 dB thresholds fail).
    """
    if np is None or length_s <= 2.0 or not video_path.exists():
        return []
    sr = 8000
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-ss", f"{max(0.0, start_s):.3f}", "-t", f"{max(1.0, length_s):.3f}",
        "-i", str(video_path),
        "-vn", "-ac", "1", "-ar", str(sr), "-f", "s16le", "-",
    ]
    try:
        raw = subprocess.run(cmd, capture_output=True, timeout=30).stdout
    except Exception:
        return []
    n_samp = len(raw) // 2
    if n_samp < int(sr * 1.5):
        return []
    aud = np.frombuffer(raw[: n_samp * 2], dtype=np.int16).astype(np.float32) / 32768.0
    win = max(1, int(sr * bin_s))
    bins = [
        float(20.0 * np.log10(np.sqrt(np.mean(aud[i : i + win] ** 2)) + 1e-6))
        for i in range(0, len(aud) - win + 1, win)
    ]
    if len(bins) < 4:
        return []
    med_db = float(np.median(bins))
    thr = med_db - drop_db
    turns: list[float] = []
    in_dip = False
    dip_start = 0.0
    for idx, db in enumerate(bins):
        t_here = idx * bin_s
        if db < thr and not in_dip:
            in_dip = True
            dip_start = t_here
        elif db >= thr and in_dip:
            in_dip = False
            turn_t = round((dip_start + t_here) * 0.5, 2)
            if not turns or (turn_t - turns[-1]) >= 1.2:
                turns.append(turn_t)
    return turns


def detect_interview_geometry(
    video_path: Path,
    start_s: float,
    length_s: float,
) -> dict:
    """
    Inspect multi-angle face positions & shot diversity to detect whether two people sit opposite
    each other or alternate in close-ups + wide 2-shots (indicating active-speaker 'podcast_cut').
    """
    dets, gray, _ = sample_video_and_faces(video_path, start_s, length_s, fps=1.5, width=720, max_samples=20)
    if not dets:
        return {"opposite_interview": False, "left_x": 0.28, "right_x": 0.72, "has_closeups": False, "has_wide_dual": False}

    kind, det = _load_face_detector()
    prof_l_hits = 0
    prof_r_hits = 0
    front_hits = 0
    if gray is not None and kind is not None:
        for i in range(len(gray)):
            for bx in _detect_faces_on_gray(gray[i], kind, det, include_profile=True):
                if bx[4] == "prof_l":
                    prof_l_hits += 1
                elif bx[4] == "prof_r":
                    prof_r_hits += 1
                else:
                    front_hits += 1

    # Exclude small corner webcams (< 0.14 on outer corner only); focus on medium/full interview framing
    left_xs = [b[0] + b[2] * 0.5 for _, bxs in dets for b in bxs if (b[0] + b[2] * 0.5) < 0.46]
    right_xs = [b[0] + b[2] * 0.5 for _, bxs in dets for b in bxs if (b[0] + b[2] * 0.5) > 0.54]
    wide_boxes = [b for _, bxs in dets for b in bxs if b[2] >= 0.08]
    small_dual_frames = sum(1 for _, bxs in dets if len(bxs) >= 2 and abs((bxs[0][0] + bxs[0][2] * 0.5) - (bxs[1][0] + bxs[1][2] * 0.5)) >= 0.24)
    sep = (sorted(right_xs)[len(right_xs) // 2] - sorted(left_xs)[len(left_xs) // 2]) if (left_xs and right_xs) else 0.0
    opposite_profiles = (prof_l_hits >= 2 or prof_r_hits >= 2) and (prof_l_hits + prof_r_hits) >= front_hits
    has_left_right_switch = bool(left_xs and right_xs and sep >= 0.22 and (len(wide_boxes) >= 2 or small_dual_frames >= 1))
    # Also recognize single large side-profile close-ups with cuts (e.g. one speaker on left/right + wide cutaways)
    cuts = detect_shot_cuts(video_path, start_s, min(length_s, 18.0), fps=3.0, threshold=19.0)
    is_opp = bool(has_left_right_switch or (opposite_profiles and len(cuts) >= 1) or small_dual_frames >= 1)
    return {
        "opposite_interview": is_opp,
        "left_x": round(float(sorted(left_xs)[len(left_xs) // 2]), 3) if left_xs else 0.28,
        "right_x": round(float(sorted(right_xs)[len(right_xs) // 2]), 3) if right_xs else 0.72,
        "has_closeups": len(wide_boxes) >= 2,
        "has_wide_dual": small_dual_frames >= 1,
        "prof_hits": prof_l_hits + prof_r_hits,
    }


def _roi_motion_energy(
    gray_frames: "np.ndarray",
    i_start: int,
    i_end: int,
    cx_norm: float,
    cy_norm: float = 0.42,
    box_w: float = 0.22,
    box_h: float = 0.46,
) -> float:
    """Measure localized head/mouth/gesture temporal pixel energy around a speaker anchor."""
    if np is None or gray_frames is None or i_end - i_start < 1:
        return 0.0
    n, gh, gw = gray_frames.shape
    a = max(0, i_start)
    b = min(n - 1, i_end)
    if b <= a:
        return 0.0
    x0 = max(0, int((cx_norm - box_w * 0.5) * gw))
    x1 = min(gw, max(x0 + 8, int((cx_norm + box_w * 0.5) * gw)))
    y0 = max(0, int((cy_norm - box_h * 0.42) * gh))
    y1 = min(gh, max(y0 + 8, int((cy_norm + box_h * 0.58) * gh)))
    sub = gray_frames[a : b + 1, y0:y1, x0:x1].astype(np.float32)
    if sub.shape[0] < 2:
        return 0.0
    return float(np.mean(np.abs(np.diff(sub, axis=0))))


def extract_speech_turns_from_words(
    words_or_cues: list | None,
    clip_start_s: float = 0.0,
    min_pause_s: float = 0.28,
    min_turn_gap_s: float = 1.2,
) -> list[float]:
    """
    Extract clip-relative conversational turn timestamps from Whisper word segments or cues
    (pauses >= min_pause_s or sentence-ending punctuation).
    """
    if not words_or_cues:
        return []
    items: list[tuple[float, float, str]] = []
    for item in words_or_cues:
        if isinstance(item, dict):
            s0 = float(item.get("start", 0.0)) - clip_start_s
            e0 = float(item.get("end", s0)) - clip_start_s
            txt = str(item.get("word") or item.get("text") or "").strip()
        elif isinstance(item, (tuple, list)) and len(item) >= 3:
            s0 = float(item[0]) - clip_start_s
            e0 = float(item[1]) - clip_start_s
            txt = str(item[2]).strip()
        else:
            continue
        if e0 >= 0.0:
            items.append((max(0.0, s0), max(0.0, e0), txt))
    turns: list[float] = []
    for i in range(1, len(items)):
        prev_e, prev_txt = items[i - 1][1], items[i - 1][2]
        cur_s = items[i][0]
        if (cur_s - prev_e) >= min_pause_s or prev_txt.endswith(("?", ".", "!")):
            if not turns or (cur_s - turns[-1]) >= min_turn_gap_s:
                turns.append(round(cur_s, 2))
    return turns


def _select_active_speaker_segments(
    detections: list[tuple[float, list[tuple[float, float, float, float]]]],
    gray_frames: "np.ndarray | None",
    det_fps: float,
    cuts: list[float],
    speech_turns: list[float],
    duration: float,
    min_hold_s: float = 1.8,
) -> list[tuple[float, float]]:
    """
    Core shot-aware + audio/motion active-speaker switching state machine.
    Returns piecewise keyframes [(t_rel, x_norm), ...].
      - Close-up / single-person shots lock strictly onto that visible speaker (zero empty cutouts).
      - Wide 2-person opposite-seating shots switch immediately at dialogue turns toward the speaker
        with stronger localized head/mouth/gesture motion (bounded by min_hold_s hysteresis).
    """
    cut_pts = sorted(c for c in cuts if 0.35 < c < max(duration - 0.35, 0.5))
    boundaries = [0.0] + cut_pts + [max(duration, 1.0)]

    # Learn persistent Left (s1) & Right (s2) speaker anchors across the whole clip
    all_boxes = [b for _, bxs in detections for b in bxs]
    left_pool = sorted(b[0] + b[2] * 0.5 for b in all_boxes if (b[0] + b[2] * 0.5) < 0.46)
    right_pool = sorted(b[0] + b[2] * 0.5 for b in all_boxes if (b[0] + b[2] * 0.5) > 0.54)
    s1 = left_pool[len(left_pool) // 2] if left_pool else 0.28
    s2 = right_pool[len(right_pool) // 2] if right_pool else 0.68
    if s2 - s1 < 0.22:
        s1, s2 = (0.28, max(0.66, s1 + 0.35)) if s1 < 0.5 else (min(0.34, s2 - 0.35), 0.70)

    # Match seat vertical band from detected heads (default mid-upper chest/head 0.40)
    ys_left = sorted(b[1] + b[3] * 0.5 for b in all_boxes if (b[0] + b[2] * 0.5) < 0.46)
    ys_right = sorted(b[1] + b[3] * 0.5 for b in all_boxes if (b[0] + b[2] * 0.5) > 0.54)
    y_left = ys_left[len(ys_left) // 2] if ys_left else 0.40
    y_right = ys_right[len(ys_right) // 2] if ys_right else 0.40

    n_gray = len(gray_frames) if gray_frames is not None else 0

    def _side_motion(t0: float, t1: float, cx: float, cy: float) -> float:
        if gray_frames is None or n_gray < 2 or det_fps <= 0:
            return 0.0
        ia = max(0, int(round(t0 * det_fps)))
        ib = min(n_gray - 1, max(ia + 1, int(round(t1 * det_fps))))
        return _roi_motion_energy(gray_frames, ia, ib, cx, cy)

    pts: list[tuple[float, float]] = []
    cur_x: float = s1
    last_switch_t: float = -10.0

    for seg_idx in range(len(boundaries) - 1):
        seg_a = boundaries[seg_idx]
        seg_b = boundaries[seg_idx + 1]
        seg_len = seg_b - seg_a
        if seg_len < 0.2:
            continue

        # Collect face detections strictly inside this shot (skipping 0.2s edge blur around cut)
        seg_boxes = [
            b for t_rel, bxs in detections
            if (seg_a + (0.15 if seg_idx > 0 else 0.0)) <= t_rel <= max(seg_a, seg_b - 0.15)
            for b in bxs
        ]
        if not seg_boxes:
            seg_boxes = [b for t_rel, bxs in detections if seg_a - 0.1 <= t_rel <= seg_b + 0.1 for b in bxs]

        cxs = sorted(b[0] + b[2] * 0.5 for b in seg_boxes)
        ws = sorted(b[2] for b in seg_boxes)
        has_l_face = any(cx < 0.46 for cx in cxs)
        has_r_face = any(cx > 0.54 for cx in cxs)
        max_w = ws[-1] if ws else 0.0
        spread = (cxs[-1] - cxs[0]) if len(cxs) >= 2 else 0.0

        # Check shot type: Single-Person Close-Up vs Wide 2-Person Opposite Shot
        is_closeup = bool(
            seg_boxes
            and (
                (max_w >= 0.11 and spread < 0.20)
                or (has_l_face != has_r_face and (max_w >= 0.095 or seg_len < 3.5))
            )
        )

        if is_closeup:
            # Close-up shot: lock tightly on the visible person inside this shot (never cut away to empty air!)
            big_boxes = sorted((b for b in seg_boxes if b[2] >= max_w * 0.65), key=lambda b: b[0] + b[2] * 0.5)
            target_x = big_boxes[len(big_boxes) // 2][0] + big_boxes[len(big_boxes) // 2][2] * 0.5
            pts.append((round(seg_a, 3), round(float(target_x), 4)))
            cur_x = target_x
            last_switch_t = seg_a
            continue

        # Wide 2-person shot (e.g. Left person + Right person sitting opposite in one camera angle):
        # Switch ONLY on real speech turns / clear speaker dominance changes, honoring min_hold_s.
        inner_turns = sorted(
            t for t in speech_turns
            if (seg_a + 0.35) < t < (seg_b - 0.5)
        )
        # Sub-beats every ~1.25s if speech_turns absent or long continuous monologue
        if not inner_turns and seg_len >= 4.0:
            t_scan = seg_a + 1.5
            while t_scan < seg_b - 1.2:
                inner_turns.append(round(t_scan, 2))
                t_scan += 1.5

        sub_bounds = [seg_a] + inner_turns + [seg_b]
        for sub_i in range(len(sub_bounds) - 1):
            sa = sub_bounds[sub_i]
            sb = sub_bounds[sub_i + 1]
            # Evaluate dominant localized speaking/gesture motion in [sa, min(sb, sa + 2.5)]
            eval_b = min(seg_b, max(sa + 0.65, sb))
            m_l = _side_motion(sa, eval_b, s1, y_left)
            m_r = _side_motion(sa, eval_b, s2, y_right)
            # Nudge slightly toward any face visible in this window if motion is nearly tied
            win_boxes = [b for t_rel, bxs in detections if sa <= t_rel <= eval_b for b in bxs]
            if win_boxes:
                if any((b[0] + b[2] * 0.5) < 0.46 for b in win_boxes) and not any((b[0] + b[2] * 0.5) > 0.54 for b in win_boxes):
                    m_l += 0.25
                elif any((b[0] + b[2] * 0.5) > 0.54 for b in win_boxes) and not any((b[0] + b[2] * 0.5) < 0.46 for b in win_boxes):
                    m_r += 0.25

            if sub_i == 0 and seg_idx == 0:
                chosen = s1 if m_l >= m_r else s2
                pts.append((0.0, round(chosen, 4)))
                cur_x = chosen
                last_switch_t = 0.0
                continue

            cur_is_left = abs(cur_x - s1) <= abs(cur_x - s2)
            cur_m, alt_m = (m_l, m_r) if cur_is_left else (m_r, m_l)
            alt_x = s2 if cur_is_left else s1

            if sub_i == 0 and not pts:
                chosen = s1 if m_l >= m_r else s2
                pts.append((round(seg_a, 3), round(chosen, 4)))
                cur_x = chosen
                last_switch_t = seg_a
            elif (sa - last_switch_t) >= min_hold_s and alt_m >= max(cur_m * 1.38 + 0.25, 0.7):
                t_snap = round(max(seg_a, sa - 0.10 if sub_i > 0 else seg_a), 3)
                pts.append((t_snap, round(alt_x, 4)))
                cur_x = alt_x
                last_switch_t = t_snap
            elif sub_i == 0:
                # entering wide shot from previous shot: keep active momentum unless other side clearly speaks
                if abs(cur_x - s1) > 0.14 and abs(cur_x - s2) > 0.14:
                    chosen = s1 if m_l >= m_r else s2
                    pts.append((round(seg_a, 3), round(chosen, 4)))
                    cur_x = chosen
                    last_switch_t = seg_a

    if not pts:
        pts = [(0.0, round(s1, 4))]

    # Coalesce consecutive points with tiny horizontal shift & keep segment count bounded <= 22
    merged: list[tuple[float, float]] = [pts[0]]
    for t_p, x_p in pts[1:]:
        if abs(x_p - merged[-1][1]) < 0.025 or (t_p - merged[-1][0]) < 0.35:
            if (t_p - merged[-1][0]) < 0.35:
                merged[-1] = (merged[-1][0], x_p)
            continue
        merged.append((t_p, x_p))
    while len(merged) > 22:
        # Remove shortest duration interior turn first
        best_i = min(range(1, len(merged) - 1), key=lambda i: (merged[i + 1][0] - merged[i][0]))
        merged.pop(best_i)
    return [(round(float(t_p), 3), round(float(x_p), 4)) for t_p, x_p in merged]


def _compute_podcast_cut_crop(
    video_path: Path,
    start_s: float,
    length_s: float,
    speech_turns: list[float] | None = None,
) -> str:
    """
    Build native-resolution 9:16 active-speaker jump-cut crop expression (no upscaling applied yet).
    Combines multi-angle face detection, shot cuts, uniform black-bar trim, localized motion, and audio turns.
    """
    src_w, src_h = probe_video_dims(video_path)
    cuts = detect_shot_cuts(video_path, start_s, length_s, threshold=19.0)
    det_fps = 3.0 if length_s <= 60.0 else 2.2
    dets, gray, _ = sample_video_and_faces(
        video_path, start_s, length_s, fps=det_fps, width=720, max_samples=180, include_profile=True,
    )
    eff_fps = (len(gray) / max(length_s, 1.0)) if gray is not None and len(gray) > 1 else det_fps

    # Merge explicit Whisper turn boundaries (if provided) with adaptive relative audio RMS dips
    turns = sorted(float(t) for t in (speech_turns or []) if 0.5 < float(t) < max(length_s - 0.5, 1.0))
    if len(turns) < max(2, int(length_s // 10)):
        dips = _detect_relative_audio_dips(video_path, start_s, length_s)
        merged_turns = sorted(turns + dips)
        turns = []
        for t in merged_turns:
            if not turns or t - turns[-1] >= 1.2:
                turns.append(t)

    y_lo_n, y_hi_n = detect_letterbox_bounds(gray)
    crop_y = (int(round(y_lo_n * src_h)) // 2) * 2
    crop_h = max(64, (int(round((y_hi_n - y_lo_n) * src_h)) // 2) * 2)
    crop_h = min(crop_h, src_h - crop_y)
    crop_w = int(crop_h * 9 / 16) // 2 * 2
    crop_w = min(src_w, max(64, crop_w))

    pts = _select_active_speaker_segments(
        dets, gray, eff_fps, cuts, turns, length_s, min_hold_s=1.8,
    )

    def px(cx: float) -> int:
        v = max(0, min(src_w - crop_w, int(round(cx * src_w - crop_w / 2.0))))
        return v - (v % 2)

    expr = str(px(pts[-1][1]))
    for i in range(len(pts) - 2, -1, -1):
        t_next = pts[i + 1][0]
        expr = f"if(lt(t,{t_next:.3f}),{px(pts[i][1])},{expr})"

    return f"crop=w={crop_w}:h={crop_h}:x='{expr}':y={crop_y}"


def build_pre_upscale_podcast_cut_filter(
    video_path: Path,
    start_s: float,
    length_s: float,
    speech_turns: list[float] | None = None,
) -> str:
    """
    Native-resolution active-speaker 9:16 crop filter WITHOUT upscaling yet,
    for feeding pure unstretched frames into Real-ESRGAN AI 4x super-resolution.
    """
    return _compute_podcast_cut_crop(video_path, start_s, length_s, speech_turns=speech_turns)


def build_podcast_cut_filter(
    video_path: Path,
    start_s: float,
    length_s: float,
    target_w: int = 1080,
    target_h: int = 1920,
    reaction_zoom: bool = False,
    peak_rel_s: float | None = None,
    enhance: str = "off",
    content_hint: str = "",
    speech_turns: list[float] | None = None,
) -> str:
    """
    Full-screen audio/motion active-speaker switcher for opposite-seating interviews & podcasts:
    detects frontal & profile speakers, locks close-ups cleanly, shifts camera at dialogue turns
    during wide 2-shots, trims black letterbox bars, and scales in 1 pass (neural shader or lanczos).
    """
    crop_part = _compute_podcast_cut_crop(video_path, start_s, length_s, speech_turns=speech_turns)
    fps = probe_video_fps(video_path)
    out_fps = 30.0 if (target_h >= 3800 and fps > 35.0) else fps
    rz = reaction_zoom_suffix(target_w, target_h, length_s, peak_rel_s=peak_rel_s, fps=out_fps) if reaction_zoom else ""
    fps_prefix = "fps=30," if (target_h >= 3800 and fps > 35.0 and not rz) else ""

    scale_expr = f"scale={target_w}:{target_h}:flags=lanczos,unsharp=5:5:0.5:5:5:0.0"
    if (enhance or "off").lower() not in ("off", "none", ""):
        try:
            import enhancer_engine
            _, sc_frag = enhancer_engine.build_placebo_scale_filter(
                target_w, target_h, enhance=enhance, content_hint=content_hint,
            )
            if sc_frag:
                scale_expr = sc_frag
        except Exception:
            pass

    return f"{crop_part},{fps_prefix}{scale_expr}{rz},format=yuv420p,setsar=1"
