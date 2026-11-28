"""Comprehensive verification suite for ClipWatcher Pro Studio upgrades (Phases 1-4)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

import clipwatcher
import framing_engine
import hype_signals
import review
import viral_engine
import webui


class TestPhase1HypeAndAI(unittest.TestCase):
    def test_unique_chatter_hype_curve(self):
        # One spammer sending 40 msgs in bucket 10-20s vs 15 distinct chatters in bucket 50-60s
        msgs = [(12.0 + i * 0.1, "spammer1", "KEKW") for i in range(40)]
        msgs += [(51.0 + i * 0.2, f"viewer_{i}", "POG") for i in range(15)]
        curve, _ = hype_signals.messages_to_hype_curve(msgs, duration=100.0, bin_s=10)
        self.assertIsNotNone(curve)
        self.assertGreater(curve[55], curve[12])
        peaks = hype_signals.extract_hype_peaks(curve, min_val=0.6, min_gap_s=20.0, top_k=5)
        self.assertTrue(any(abs(pos - 55.0) <= 6.0 for pos, _ in peaks))

    def test_youtube_heatmap_curve(self):
        info = {"heatmap": [
            {"start_time": 0, "end_time": 30, "value": 0.2},
            {"start_time": 30, "end_time": 60, "value": 0.95},
            {"start_time": 60, "end_time": 90, "value": 0.4},
        ]}
        curve, _ = hype_signals.youtube_heatmap_curve("https://youtu.be/abc123", 90.0, info=info)
        self.assertIsNotNone(curve)
        peaks = hype_signals.extract_hype_peaks(curve, min_val=0.65, min_gap_s=20.0)
        self.assertEqual(len(peaks), 1)
        self.assertTrue(30.0 <= peaks[0][0] <= 60.0)

    def test_kick_and_keys(self):
        t = clipwatcher.parse_target("https://kick.com/xqc")
        self.assertEqual(t["platform"], "kick")
        self.assertEqual(t["label"], "kick_xqc")
        seg = viral_engine.SemanticSegmenter("AQ.Ab8RN6MockValidKeyLengthCheck123456")
        self.assertTrue(seg.is_available())
        self.assertEqual(seg.model, "gemini-2.5-flash")

    def test_creator_kb_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            kb_p = Path(d) / "creator_kb.json"
            viral_engine.update_creator_kb(
                "MrBeastGaming",
                {"category": "gaming", "topic": "GTA 6 heist", "title": "STOLE HIS SUPERCAR", "ai_rating": 9, "cam": "bottom-left-wide"},
                path=kb_p,
            )
            txt = viral_engine.creator_context_text("MrBeastGaming", path=kb_p)
            self.assertIn("MrBeastGaming", txt)
            self.assertIn("GTA 6 heist", txt)
            self.assertIn("STOLE HIS SUPERCAR", txt)


class TestPhase2FramingAndLayouts(unittest.TestCase):
    def test_shot_cuts_and_holdmove(self):
        # 20 frames (5s @ 4fps): first 10 black (0), next 10 bright (220) -> cut at 2.5s
        frames = np.zeros((20, 27, 48), dtype=np.uint8)
        frames[10:] = 220
        cuts = framing_engine.detect_cuts_from_gray(frames, fps=4.0, threshold=25.0)
        self.assertEqual(len(cuts), 1)
        self.assertAlmostEqual(cuts[0], 2.5, places=1)

        hm = framing_engine.HoldMove(initial_x=0.5, deadzone=0.06, max_speed=0.4)
        # Inside deadzone: stays locked at 0.5
        self.assertAlmostEqual(hm.update(0.54, dt=0.5), 0.5)
        # Cut snap jumps immediately across screen
        self.assertAlmostEqual(hm.update(0.85, dt=0.5, is_cut=True), 0.85)
        # Regular slew limits step size
        val = hm.update(0.10, dt=0.25, is_cut=False)
        self.assertAlmostEqual(val, 0.75, places=2)

    def test_static_panel_exclusion(self):
        # Static grid/text strip along right edge (x >= 0.80) while center animates
        rng = np.random.default_rng(42)
        frames = rng.integers(30, 200, size=(8, 120, 160), dtype=np.uint8)
        bar = np.zeros((120, 34), dtype=np.uint8)
        bar[::2, ::2] = 255  # high spatial edges, zero temporal change
        frames[:, :, -34:] = bar
        lo, hi = framing_engine.detect_static_panels(frames)
        self.assertEqual(lo, 0.0)
        self.assertLessEqual(hi, 0.80)

    def test_all_10_layouts_filter_args(self):
        for lay in clipwatcher.ALL_LAYOUTS:
            args = clipwatcher.video_filter_args(
                lay,
                1920,
                split={"cam": (0.0, 0.5, 0.38, 0.5), "share": 0.36, "game_x": 0.5, "safe_zone": "tiktok", "speaker1": 0.25, "speaker2": 0.75, "is_duo_cam": True},
            )
            self.assertTrue(args[0] in ("-vf", "-filter_complex"))
            joined = " ".join(args)
            self.assertTrue(len(joined) > 15, f"{lay} empty filter")
        # Backwards compatible crop substring required by selftest
        self.assertIn("crop=trunc(ih*9/16/2)*2:ih", clipwatcher.video_filter_args("crop", 1920)[1])
        # Opposite-edge dual webcams (left + right co-streamers) must crop both independent cam regions
        opp_args = clipwatcher.video_filter_args(
            "duo_split",
            1920,
            split={"cam": (0.0, 0.31, 0.14, 0.20), "cam2": (0.86, 0.32, 0.14, 0.20), "share": 0.36, "game_x": 0.5, "safe_zone": "none", "is_duo_cam": True},
        )
        self.assertIn("x='iw*0.860'", opp_args[1])
        self.assertIn("x='iw*0.000'", opp_args[1])

        # Single right-edge cam (e.g. only Speed detected while Kai turns sideways) MUST mirror left co-streamer, NEVER double right cam
        mir_args = clipwatcher.video_filter_args(
            "duo_split",
            1920,
            split={"cam": (0.877, 0.325, 0.123, 0.18), "cam2": None, "share": 0.36, "game_x": 0.5, "safe_zone": "none", "speaker1": 0.934, "speaker2": 0.934, "is_duo_cam": False},
        )
        self.assertIn("x='iw*0.000'", mir_args[1])
        self.assertIn("x='iw*0.877'", mir_args[1])

        # Solo edge streamer + dynamic panning gameplay motion must NOT hallucinate duo_split
        from unittest import mock
        h_g, w_g = 180, 320
        solo_frames = np.full((12, h_g, w_g), 95, dtype=np.uint8)
        for fi in range(12):
            # Panning game scenery across frames (high temporal std on right, zero static webcam box)
            x_sh = (fi * 23) % (w_g - 50)
            solo_frames[fi, 40:150, max(52, x_sh):min(w_g, x_sh + 45)] = 210
        solo_frames[:, 75:115, 0:46] = 140
        solo_dets = [(round(i * 0.7, 2), [(0.073, 0.496, 0.042, 0.075)]) for i in range(12)]
        with mock.patch("framing_engine.sample_video_and_faces", return_value=(solo_dets, solo_frames, [])):
            ci_solo = framing_engine.detect_webcam_and_dual(Path("dummy.mp4"), 0.0, 12.0, 0.36)
        self.assertIsNotNone(ci_solo)
        self.assertFalse(ci_solo["is_duo_cam"])
        self.assertNotIn("cam2", ci_solo)
        solo_plan = viral_engine._keyword_baseline_plan("Top 10 FUNNIEST IShowSpeed GTA 6 Moments", ci_solo)
        self.assertEqual(solo_plan["layout"], "split")

        # Opposite-edge bordered duo cam (e.g. Kai left border box + Speed right) still locks duo_split cleanly
        duo_frames = np.full((12, h_g, w_g), 90, dtype=np.uint8)
        duo_frames[:, 65:110, 0:42] = 200
        for fi in range(12):
            if (fi // 2) % 2 == 1:
                duo_frames[fi, 70:105, 4:38] = 150
        duo_dets = [(round(i * 0.7, 2), [(0.914, 0.402, 0.042, 0.075)]) for i in range(12)]
        with mock.patch("framing_engine.sample_video_and_faces", return_value=(duo_dets, duo_frames, [])):
            ci_opp = framing_engine.detect_webcam_and_dual(Path("dummy.mp4"), 0.0, 12.0, 0.36)
        self.assertIsNotNone(ci_opp)
        self.assertTrue(ci_opp["is_duo_cam"])
        self.assertEqual(ci_opp.get("duo_mode"), "opposite")
        self.assertIn("cam2", ci_opp)

        # Verify actual cached solo/duo recordings in rec/ if present locally
        if Path("rec/vod_WRmFAdM9Y7o.mp4").exists():
            plan_wrm = viral_engine.auto_direct_video(Path("rec/vod_WRmFAdM9Y7o.mp4"), url="https://www.youtube.com/watch?v=WRmFAdM9Y7o", api_key="")
            self.assertEqual(plan_wrm["layout"], "split")
        if Path("rec/vod_Hcg067atjCU.mp4").exists():
            ci_kai = framing_engine.detect_webcam_and_dual(Path("rec/vod_Hcg067atjCU.mp4"), 1599.0, 12.0, 0.36)
            self.assertTrue(ci_kai and ci_kai["is_duo_cam"])
        if Path("rec/vod_Ra6sNe8s2Hc.mp4").exists():
            ci_mrb = framing_engine.detect_webcam_and_dual(Path("rec/vod_Ra6sNe8s2Hc.mp4"), 100.0, 12.0, 0.36)
            self.assertTrue(ci_mrb and ci_mrb["is_duo_cam"])

        # Reel duration policy: defaults enforce >= 30s min and < 120s max
        pa = clipwatcher.parse_args(["dummy"])
        self.assertGreaterEqual(pa.min_len, 30.0)
        self.assertLess(pa.max_len, 120.0)
        self.assertGreaterEqual(pa.pre + pa.min_post, 30.0)

    def test_sports_cricket_holdmove_pitch_lock(self):
        # Transient far-left/right spectator faces must NOT pull wide cricket pitch camera into empty outfield
        dets = [
            (0.0, []),
            (4.0, [(0.54, 0.20, 0.12, 0.21)]),
            (4.7, [(0.50, 0.20, 0.12, 0.21)]),
            (8.0, [(0.088, 0.139, 0.131, 0.233)]),
            (10.0, [(0.131, 0.386, 0.106, 0.189)]),
            (12.0, []),
        ]
        kfs = framing_engine.compute_holdmove_track(dets, cuts=[3.75, 7.8], duration=15.0, sports_mode=True)
        # During the wide pitch action shot (8s..14s), camera must snap cleanly back near 0.50 pitch center
        xs_after_8 = [cx for t, cx in kfs if t >= 7.8]
        self.assertTrue(xs_after_8 and all(0.42 <= cx <= 0.58 for cx in xs_after_8), f"expected center pitch lock, got {kfs}")
        # Cricket & sports profiles keep pre-impact delivery + post-appeal window without tighten
        self.assertGreaterEqual(clipwatcher.PROFILES["cricket"]["pre"], 14.0)
        self.assertGreaterEqual(clipwatcher.PROFILES["cricket"]["min_post"], 12.0)
        self.assertFalse(clipwatcher.PROFILES["cricket"]["tighten"])

    def test_opposite_interview_active_speaker_and_routing(self):
        # 1. Letterbox black bar trim + multi-angle IoU merge
        lb = np.full((100, 160), 140, dtype=np.uint8)
        lb[:10, :] = 0
        lb[-10:, :] = 0
        self.assertEqual(framing_engine.detect_letterbox_bounds(lb[None, ...]), (0.1, 0.9))
        merged = framing_engine._merge_multiangle_boxes([
            (0.20, 0.25, 0.12, 0.20, "prof_l"),
            (0.21, 0.26, 0.12, 0.20, "front"),
            (0.70, 0.25, 0.12, 0.20, "prof_r"),
        ])
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0][4], "front")

        # 2. Active-speaker switching inside zero-cut wide 2-shot + strict close-up lock
        h_s, w_s = 180, 320
        frames_iv = np.full((45, h_s, w_s), 80, dtype=np.uint8)  # 3 fps for 15s
        for fi in range(45):
            if fi < 12:  # 0..4s: Left speaker (x=0.25) speaking/gesturing
                frames_iv[fi, 45:105, 55:105] = 220 if fi % 2 == 0 else 110
            elif fi < 27:  # 4..9s: Right speaker (x=0.72) speaking/gesturing
                frames_iv[fi, 45:105, 205:255] = 220 if fi % 2 == 0 else 110
        dets_iv = []
        for fi in range(45):
            t_r = round(fi / 3.0, 2)
            if fi < 27:  # Wide opposite 2-shot
                dets_iv.append((t_r, [(0.22, 0.28, 0.06, 0.10), (0.69, 0.28, 0.06, 0.10)]))
            else:  # Close-up cut at t=9.0s centered around x=0.60
                dets_iv.append((t_r, [(0.48, 0.20, 0.24, 0.40)]))
        kfs = framing_engine._select_active_speaker_segments(
            dets_iv, frames_iv, det_fps=3.0, cuts=[9.0], speech_turns=[4.2], duration=15.0, min_hold_s=1.8,
        )
        self.assertTrue(len(kfs) >= 3, f"expected active speaker switch + closeup cut, got {kfs}")
        self.assertLess(kfs[0][1], 0.35)
        self.assertTrue(any(3.5 <= t <= 4.8 and x > 0.62 for t, x in kfs), f"expected switch to right speaker near 4.2s, got {kfs}")
        self.assertTrue(any(abs(t - 9.0) <= 0.25 and 0.54 <= x <= 0.66 for t, x in kfs), f"expected close-up lock at 9.0s, got {kfs}")

        # 3. Real opposite-seating cricket interview RoHEZmHZxzM verification (if cached in rec/)
        rohe = Path("rec/vod_RoHEZmHZxzM.mp4")
        if rohe.exists():
            plan_rohe = viral_engine.auto_direct_video(
                rohe, url="https://www.youtube.com/watch?v=RoHEZmHZxzM", api_key="",
            )
            self.assertEqual(plan_rohe["layout"], "podcast_cut")
            self.assertEqual(plan_rohe["category"].lower(), "cricket")
            self.assertFalse(plan_rohe["reaction_zoom"])
            pre_pc = framing_engine.build_pre_upscale_podcast_cut_filter(rohe, 165.0, 40.0)
            self.assertTrue(pre_pc.startswith("crop=w="))
            self.assertNotIn("scale=", pre_pc)
            self.assertNotIn(":y=0", pre_pc)  # trims top/bottom black letterbox bars!


class TestPhase3TightenAndIndicCaptions(unittest.TestCase):
    def test_silence_tighten_math_and_remap(self):
        keeps = clipwatcher.keep_intervals_from_silences(20.0, [(3.0, 7.0), (12.0, 15.0)], breath=0.15)
        self.assertEqual(len(keeps), 3)
        self.assertAlmostEqual(clipwatcher.remap_time_in_ranges(8.0, keeps), 4.3, places=1)
        cues, _ = clipwatcher.remap_captions_for_tighten([(8.0, 10.0, "punchline")], None, keeps)
        self.assertEqual(len(cues), 1)
        self.assertLess(cues[0][0], 5.0)

    def test_indic_font_and_two_speaker_ass(self):
        self.assertEqual(viral_engine.script_font_for_text("नमस्ते दुनिया"), "Nirmala UI")
        self.assertEqual(viral_engine.script_font_for_text("こんにちは"), "Yu Gothic UI")
        ass_txt = clipwatcher.make_ass(
            [(0.0, 1.5, "नमस्ते"), (2.5, 4.0, "कैसे हो")],
            "HINDI HOOK",
            "podcast",
            1920,
            0.36,
            10.0,
            False,
            style="bold",
            safe_zone="tiktok",
            watermark="@TestChannel",
            two_tone_speakers=True,
        )
        self.assertIn("Nirmala UI", ass_txt)
        self.assertIn("Cap2", ass_txt)
        self.assertIn("@TestChannel", ass_txt)


class TestPhase4WebUIAndReview(unittest.TestCase):
    def test_build_jobs_and_review_meta(self):
        jobs, err = webui.build_jobs(
            {
                "source": "vod",
                "url": "https://kick.com/xqc",
                "top": "3",
                "layout": "circle_cam",
                "safe_zone": "reels",
                "tighten": "on",
                "longform": "on",
                "reaction_zoom": "off",
                "focus": "trending",
                "watermark": "@ClipKing",
            },
            Path(__file__).resolve().parent,
        )
        self.assertEqual(err, "")
        self.assertIsNotNone(jobs)
        cmd = jobs[0][1]
        for flag in ("--layout", "circle_cam", "--safe-zone", "reels", "--tighten", "--longform", "--no-reaction-zoom", "--focus", "trending", "--watermark", "@ClipKing"):
            self.assertIn(flag, cmd)

        with tempfile.TemporaryDirectory() as d:
            cd = Path(d)
            (cd / "demo.mp4").write_bytes(b"fake")
            (cd / "clips.jsonl").write_text(json.dumps({"clip": "demo.mp4", "title": "OLD", "length_s": 20.0}) + "\n", encoding="utf-8")
            self.assertTrue(review.update_clip_meta(cd, "demo.mp4", {"title": "NEW HOOK", "layout": "duo_split"}))
            loaded = review.load_clips(cd)
            self.assertEqual(loaded[0]["title"], "NEW HOOK")
            self.assertEqual(loaded[0]["layout"], "duo_split")

    def test_webui_http_api_and_sync_info_dir(self):
        import threading
        import urllib.request
        from http.server import HTTPServer

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            here = root / "app"
            clips_d = root / "clips"
            sync_d = root / "drive"
            here.mkdir()
            clips_d.mkdir()
            (clips_d / "info").mkdir()
            (clips_d / "rec1_clip.mp4").write_bytes(b"mp4bytes")
            (clips_d / "info" / "rec1_clip.jpg").write_bytes(b"jpgbytes")
            (clips_d / "info" / "rec1_clip.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nHi\n", encoding="utf-8")
            (clips_d / "clips.jsonl").write_text(
                json.dumps({"clip": "rec1_clip.mp4", "category": "gaming", "title": "TEST"}) + "\n",
                encoding="utf-8",
            )
            runner = webui.Runner(here)
            srv = HTTPServer(("127.0.0.1", 0), webui.make_handler(here, clips_d, "tok123", runner))
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                def call(path, payload=None):
                    headers = {"X-Token": "tok123", "Content-Type": "application/json"}
                    data = json.dumps(payload).encode() if payload is not None else None
                    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers)
                    with urllib.request.urlopen(req, timeout=5) as r:
                        return json.loads(r.read().decode())

                self.assertEqual(call("/api/state")["clips"], 0)
                wl = call("/api/watchlist", {"action": "add", "url": "https://youtube.com/@MrBeastGaming"})
                self.assertIn("https://youtube.com/@MrBeastGaming", wl["items"])
                self.assertTrue(call("/api/clip-now", {"dur": 30})["ok"])
                self.assertTrue(call("/api/mark-cut", {"action": "mark_start"})["ok"])
                sync_res = call("/api/sync-drive", {"sync_dir": str(sync_d)})
                self.assertTrue(sync_res["ok"])
                self.assertEqual(sync_res["video_count"], 1)
                self.assertEqual(sync_res["info_count"], 2)
                self.assertTrue((sync_d / "gaming" / "rec1_clip.mp4").exists())
                self.assertFalse((sync_d / "gaming" / "rec1_clip.jpg").exists())
                self.assertFalse((sync_d / "gaming" / "rec1_clip.srt").exists())
                self.assertTrue((sync_d / "gaming" / "info" / "rec1_clip.jpg").exists())
                self.assertTrue((sync_d / "gaming" / "info" / "rec1_clip.srt").exists())

                sync_d2 = root / "drive_videos"
                info_d = root / "drive_info"
                sync_res2 = call("/api/sync-drive", {"sync_dir": str(sync_d2), "info_sync_dir": str(info_d)})
                self.assertTrue(sync_res2["ok"])
                self.assertEqual(sync_res2["video_count"], 1)
                self.assertEqual(sync_res2["info_count"], 2)
                self.assertTrue((sync_d2 / "gaming" / "rec1_clip.mp4").exists())
                self.assertFalse((sync_d2 / "gaming" / "rec1_clip.jpg").exists())
                self.assertTrue((info_d / "gaming" / "rec1_clip.jpg").exists())
                self.assertTrue((info_d / "gaming" / "rec1_clip.srt").exists())

                ren_res = call("/api/rename-clips", {})
                self.assertTrue(ren_res["ok"])
                self.assertGreaterEqual(ren_res["renamed"], 1)
                self.assertTrue(any(f.name.startswith("Gaming_01_") for f in clips_d.glob("*.mp4")))
            finally:
                srv.shutdown()
                srv.server_close()

    def test_ai_auto_director_and_build_jobs(self):
        # Offline keyword + CV heuristics across distinct genres
        p_cric = viral_engine.auto_direct_video(title_hint="Virat Kohli unbelievable six IPL cricket match", api_key="")
        self.assertEqual(p_cric["profile"], "cricket")
        self.assertEqual(p_cric["layout"], "crop")
        self.assertFalse(p_cric["tighten"])

        p_pod = viral_engine.auto_direct_video(title_hint="Joe Rogan Podcast Episode 2100 debate interview", api_key="")
        self.assertEqual(p_pod["profile"], "podcast")
        self.assertEqual(p_pod["layout"], "podcast")

        p_cric_iv = viral_engine.auto_direct_video(title_hint="\"Even if we lose, I want us to go for the win!\" | Dinesh Karthik meets Virat Kohli | Full interview", api_key="")
        self.assertEqual(p_cric_iv["category"], "cricket")
        self.assertEqual(p_cric_iv["layout"], "podcast_cut")
        self.assertFalse(p_cric_iv["reaction_zoom"])
        self.assertTrue(p_pod["tighten"])

        # Model fallback chain starts with active Gemini 3.8 Flash and skips deprecated 2.5 default
        chain = viral_engine.gemini_model_chain("")
        self.assertEqual(chain[0], "gemini-3.8-flash")
        self.assertIn("gemini-3.1-flash-lite", chain)
        self.assertEqual(viral_engine.gemini_model_chain("gemini-2.5-flash")[0], "gemini-3.8-flash")

        # Persistence filter keeps real edge-anchored duo cams and rejects transient cricket/sports humans
        real_duo_1 = {"cam": (0.0, 0.536, 0.463, 0.464), "hits": 14, "is_duo_cam": True}
        real_duo_2 = {"cam": (0.0, 0.517, 0.455, 0.483), "hits": 16, "is_duo_cam": True}
        false_cric = {"cam": (0.078, 0.097, 0.388, 0.503), "hits": 5, "is_duo_cam": True}
        self.assertTrue(viral_engine._is_persistent_corner_cam(real_duo_1, real_duo_2))
        self.assertFalse(viral_engine._is_persistent_corner_cam(false_cric, None))
        self.assertFalse(viral_engine._is_persistent_corner_cam(false_cric))

        jobs, err = webui.build_jobs(
            {"source": "vod", "url": "https://youtu.be/abc", "top": "3", "url2": "https://youtu.be/xyz", "top2": "4", "auto_pilot": "on", "quality": "4k", "enhance": "ai_max"},
            Path(__file__).resolve().parent,
        )
        self.assertEqual(err, "")
        self.assertEqual(len(jobs), 2)
        self.assertIn("--auto-director", jobs[0][1])
        self.assertIn("--auto-director", jobs[1][1])
        self.assertIn("3840", jobs[0][1])
        self.assertIn("ai_max", jobs[0][1])

    def test_multi_link_equality_and_batch_inspect(self):
        import threading
        import urllib.request
        from http.server import HTTPServer
        from unittest import mock

        here = Path(__file__).resolve().parent
        for tk in ("top", "top2", "top3", "top4"):
            self.assertEqual(webui.DEFAULTS[tk], "0")

        # 1. Global AI Auto-Director applies equally to ALL 3 links even with leftover manual values & streamer on Link 1
        jobs_all_ai, err = webui.build_jobs(
            {
                "source": "vod",
                "auto_pilot": "on",
                "url": "https://www.youtube.com/watch?v=RoHEZmHZxzM",
                "top": "3",
                "url2": "https://www.youtube.com/watch?v=3Q1BjN-CxMg",
                "top2": "2",
                "url3": "https://www.youtube.com/watch?v=09JYAZEoOOk",
                "top3": "4",
                "profile": "cricket",
                "layout": "crop",
                "category": "cricket",
                "streamer": "speed",
                "profile2": "",
                "layout2": "crop",
                "category2": "Cricket",
                "streamer2": "",
                "profile3": "cricket",
                "layout3": "crop",
                "category3": "Cricket",
                "streamer3": "",
            },
            here,
        )
        self.assertEqual(err, "")
        self.assertEqual(len(jobs_all_ai), 3)
        for j_idx, (_, args, _) in enumerate(jobs_all_ai):
            self.assertIn("--auto-director", args, f"link {j_idx + 1} missed --auto-director")
        # Link 2 and Link 3 must NEVER steal Link 1's streamer ("speed")
        self.assertIn("--streamer", jobs_all_ai[0][1])
        self.assertNotIn("--streamer", jobs_all_ai[1][1])
        self.assertNotIn("--streamer", jobs_all_ai[2][1])

        # 2. Per-link override: global auto_pilot=on, Link 2 explicitly manual; or global off, Link 2 & 3 AI Auto
        jobs_mixed, err2 = webui.build_jobs(
            {
                "source": "vod",
                "auto_pilot": "off",
                "url": "https://www.youtube.com/watch?v=RoHEZmHZxzM",
                "top": "2",
                "url2": "https://www.youtube.com/watch?v=3Q1BjN-CxMg",
                "top2": "3",
                "url3": "https://www.youtube.com/watch?v=09JYAZEoOOk",
                "top3": "1",
                "profile": "cricket",
                "layout": "crop",
                "category": "cricket",
                "streamer": "speed",
                "auto_pilot2": "on",
                "profile3": "auto",
            },
            here,
        )
        self.assertEqual(err2, "")
        self.assertNotIn("--auto-director", jobs_mixed[0][1])
        self.assertIn("--auto-director", jobs_mixed[1][1])
        self.assertIn("--auto-director", jobs_mixed[2][1])

        # 3. Skipped slot (slot 2 empty, slot 3 filled) + per-link top/range/cam/focus/style/zoom/tighten/category
        jobs_slot3, err3 = webui.build_jobs(
            {
                "source": "vod",
                "auto_pilot": "off",
                "url": "https://www.youtube.com/watch?v=RoHEZmHZxzM",
                "top": "5",
                "range": "1:00-10:00",
                "url2": "",
                "top2": "0",
                "url3": "https://www.youtube.com/watch?v=09JYAZEoOOk",
                "top3": "3",
                "range3": "2:00-8:00",
                "profile": "cricket",
                "layout": "crop",
                "category": "cricket",
                "streamer": "speed",
                "profile3": "podcast",
                "layout3": "podcast",
                "cam3": "top-right",
                "focus3": "comedy",
                "style3": "neon",
                "reaction_zoom3": "off",
                "tighten3": "on",
                "category3": "",
                "streamer3": "Joe Rogan",
            },
            here,
        )
        self.assertEqual(err3, "")
        self.assertEqual(len(jobs_slot3), 2)
        cmd1 = jobs_slot3[0][1]
        self.assertIn("--top", cmd1)
        self.assertEqual(cmd1[cmd1.index("--top") + 1], "5")
        self.assertEqual(cmd1[cmd1.index("--range") + 1], "1:00-10:00")
        cmd3 = jobs_slot3[1][1]
        self.assertEqual(cmd3[cmd3.index("--top") + 1], "3")
        self.assertEqual(cmd3[cmd3.index("--range") + 1], "2:00-8:00")
        for flag in ("--profile", "podcast", "--layout", "podcast", "--cam", "top-right", "--focus", "comedy", "--style", "neon", "--no-reaction-zoom", "--tighten", "--category", "auto", "--streamer", "Joe Rogan"):
            self.assertIn(flag, cmd3)
        self.assertNotIn("speed", cmd3)

        # 3b. Clips are strictly individual (Link 1 never auto-fills Link 2/3), and 0/empty blocks generation until provided
        jobs_blocked, err_blk = webui.build_jobs(
            {
                "source": "vod",
                "auto_pilot": "on",
                "url": "https://www.youtube.com/watch?v=RoHEZmHZxzM",
                "top": "3",
                "url2": "https://www.youtube.com/watch?v=3Q1BjN-CxMg",
                "top2": "0",
                "url3": "https://www.youtube.com/watch?v=09JYAZEoOOk",
                "top3": "",
            },
            here,
        )
        self.assertIsNone(jobs_blocked)
        self.assertIn("Link #2", err_blk)

        jobs_indiv, err4 = webui.build_jobs(
            {
                "source": "vod",
                "auto_pilot": "on",
                "url": "https://www.youtube.com/watch?v=RoHEZmHZxzM",
                "top": "3",
                "range": "1:00:00-1:20:00",
                "url2": "https://www.youtube.com/watch?v=3Q1BjN-CxMg",
                "top2": "2",
                "range2": "",
                "url3": "https://www.youtube.com/watch?v=09JYAZEoOOk",
                "top3": "5",
                "range3": "",
            },
            here,
        )
        self.assertEqual(err4, "")
        self.assertEqual(jobs_indiv[0][1][jobs_indiv[0][1].index("--top") + 1], "3")
        self.assertEqual(jobs_indiv[1][1][jobs_indiv[1][1].index("--top") + 1], "2")
        self.assertNotIn("--range", jobs_indiv[1][1])
        self.assertEqual(jobs_indiv[2][1][jobs_indiv[2][1].index("--top") + 1], "5")
        self.assertNotIn("--range", jobs_indiv[2][1])

        # 4. Batch inspect endpoint inspects all links equally
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            srv = HTTPServer(("127.0.0.1", 0), webui.make_handler(p, p, "tok_batch", webui.Runner(p)))
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                def fake_ad(video_path=None, url="", api_key=None, title_hint="", model=""):
                    if "RoHE" in url:
                        return {"profile": "cricket", "layout": "crop", "category": "cricket", "focus": "viral", "style": "bold", "cam": "auto", "reaction_zoom": True, "tighten": False, "creator_name": "ICC", "video_title": "Match Highlights", "reason": "Cricket pitch"}
                    if "3Q1B" in url:
                        return {"profile": "gaming", "layout": "split", "category": "gaming", "focus": "gaming", "style": "bold", "cam": "mid-left", "reaction_zoom": True, "tighten": False, "creator_name": "IShowSpeed", "video_title": "GTA Chaos", "reason": "Corner cam gaming"}
                    return {"profile": "podcast", "layout": "podcast", "category": "highlights", "focus": "trending", "style": "bold", "cam": "auto", "reaction_zoom": True, "tighten": True, "creator_name": "Rogan", "video_title": "Episode 2100", "reason": "2 speakers"}

                with mock.patch("viral_engine.auto_direct_video", side_effect=fake_ad):
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/auto-configure-batch",
                        data=json.dumps({
                            "source": "vod",
                            "targets": [
                                {"slot": 1, "url": "https://www.youtube.com/watch?v=RoHEZmHZxzM"},
                                {"slot": 2, "url": "https://www.youtube.com/watch?v=3Q1BjN-CxMg"},
                                {"slot": 3, "url": "https://www.youtube.com/watch?v=09JYAZEoOOk"},
                            ],
                        }).encode(),
                        headers={"X-Token": "tok_batch", "Content-Type": "application/json"},
                    )
                    with urllib.request.urlopen(req, timeout=5) as r:
                        res = json.loads(r.read().decode())
                self.assertTrue(res["ok"])
                self.assertEqual(len(res["results"]), 3)
                self.assertEqual(res["results"][0]["plan"]["profile"], "cricket")
                self.assertEqual(res["results"][1]["plan"]["layout"], "split")
                self.assertEqual(res["results"][2]["plan"]["profile"], "podcast")
            finally:
                srv.shutdown()
                srv.server_close()

        # 5. Live mode / single /live /shorts / YouTube Mix URLs must NOT trigger playlist expansion, and presets keep 4K
        live_u = "https://www.youtube.com/@MrBeastGaming/live"
        self.assertEqual(clipwatcher.resolve_playlist_or_channel(live_u), [live_u])
        shorts_u = "https://www.youtube.com/shorts/abc12345678"
        self.assertEqual(clipwatcher.resolve_playlist_or_channel(shorts_u), [shorts_u])
        mix_u = "https://www.youtube.com/watch?v=WRmFAdM9Y7o&list=RDWRmFAdM9Y7o"
        self.assertEqual(clipwatcher.resolve_playlist_or_channel(mix_u), [mix_u])
        with mock.patch.object(clipwatcher, "resolve_playlist_or_channel", return_value=["https://www.youtube.com/watch?v=v1"]) as m_res:
            jobs_live, err_live = webui.build_jobs({"source": "live", "url": "https://www.youtube.com/@MrBeastGaming"}, here)
            self.assertEqual(err_live, "")
            self.assertFalse(m_res.called)
            self.assertEqual(len(jobs_live), 1)
        preset_block = Path("webui.py").read_text(encoding="utf-8").split("function applyPreset(", 1)[1].split("function form(", 1)[0]
        self.assertNotIn('"#quality").value = "2k"', preset_block)
        self.assertIn("bottom-left-wide", clipwatcher.CAM_PRESETS)
        self.assertIn("bottom-right-wide", clipwatcher.CAM_PRESETS)

    def test_4k_enhancer_engine_and_shaders(self):
        import enhancer_engine
        sh_cric = enhancer_engine.select_shader("cricket")
        self.assertIsNotNone(sh_cric)
        self.assertIn("FSRCNNX_x2_16-0-4-1", sh_cric.name)
        sh_cric_fast = enhancer_engine.select_shader("cricket", fast=True)
        self.assertIsNotNone(sh_cric_fast)
        self.assertIn("FSRCNNX_x2_8-0-4-1", sh_cric_fast.name)
        sh_game = enhancer_engine.select_shader("gaming")
        self.assertIsNotNone(sh_game)
        self.assertIn("ArtCNN", sh_game.name)
        hw_args, vf_frag = enhancer_engine.build_placebo_scale_filter(2160, 3840, "shader", "cricket")
        self.assertIn("cas=strength", vf_frag)
        if "libplacebo" in vf_frag:
            self.assertIn("FSRCNNX_x2_8-0-4-1", vf_frag)
            vk_chosen = enhancer_engine.detect_vulkan_gpu_index()
            ok_cfg, fmt_chosen = enhancer_engine._probe_placebo_device_cfg(vk_chosen)
            self.assertTrue(ok_cfg)
            self.assertTrue(enhancer_engine._probe_placebo_chroma(vk_chosen, fmt_chosen))
            devs = enhancer_engine._list_ffmpeg_vulkan_devices()
            if any("nvidia" in name.lower() for _, name in devs):
                self.assertEqual(fmt_chosen, "nv12")
        pre_crop = framing_engine.build_pre_upscale_crop_filter(Path("rec/vod_kI6ez8l7tBc.mp4"), 825.0, 4.0, sports_mode=True) if Path("rec/vod_kI6ez8l7tBc.mp4").exists() else "crop=w=606:h=1080:x='656':y=0"
        self.assertTrue(pre_crop.startswith("crop=w="))
        self.assertNotIn("scale=", pre_crop)
        enc_4k, args_4k = viral_engine.encoder_args_for_height(3840)
        expected_preset = "veryfast" if enc_4k == "h264_qsv" else ("p4" if enc_4k == "h264_nvenc" else "medium")
        self.assertEqual(args_4k[0:2], ["-preset", expected_preset])
        self.assertEqual(webui.DEFAULTS["quality"], "4k")
        self.assertEqual(webui.DEFAULTS["enhance"], "shader")
        self.assertEqual(webui.DEFAULTS["auto_pilot"], "on")
        from unittest import mock
        sample_v = ["-filter_complex", "[0:v]split=2[a][b];[a][b]vstack,hwupload,libplacebo=w=2160:h=3840[v]", "-map", "[v]"]
        with mock.patch("enhancer_engine._probe_fps", return_value=60.0):
            capped_4k = enhancer_engine.cap_4k_filter_fps(sample_v, Path("dummy.mp4"), 3840)
            self.assertIn("fps=30,hwupload", capped_4k[1])
            kept_2k = enhancer_engine.cap_4k_filter_fps(sample_v, Path("dummy.mp4"), 2560)
            self.assertNotIn("fps=30", kept_2k[1])
        with mock.patch("enhancer_engine._probe_fps", return_value=25.0):
            kept_25 = enhancer_engine.cap_4k_filter_fps(sample_v, Path("dummy.mp4"), 3840)
            self.assertNotIn("fps=30", kept_25[1])
        # Batch 4K UI control & multi-layout shader upgrade check
        ui_txt = Path("webui.py").read_text(encoding="utf-8")
        self.assertIn("enhanceAllClips", ui_txt)
        self.assertIn("btn_enhance_all", ui_txt)
        self.assertIn("card-enh-mode", ui_txt)
        self.assertIn("applyEnhanceOverlay", ui_txt)
        self.assertIn("/api/enhance-batch", ui_txt)
        self.assertIn("/api/enhance-status", ui_txt)
        duo_base = clipwatcher.video_filter_args(
            "duo_split", 1920,
            split={"cam": (0.0, 0.311, 0.126, 0.18), "cam2": (0.885, 0.321, 0.115, 0.18), "share": 0.36, "game_x": 0.5, "safe_zone": "none", "is_duo_cam": True},
        )
        duo_sh, applied = clipwatcher._append_placebo_shader(duo_base, 2160, 3840, "gaming")
        self.assertEqual(duo_sh[0], "-filter_complex")
        if applied:
            self.assertIn("libplacebo=w=2160:h=3840", duo_sh[1])
        dyn_pc, pre_pc = clipwatcher._build_podcast_cut_filters(
            Path("rec/vod_RoHEZmHZxzM.mp4") if Path("rec/vod_RoHEZmHZxzM.mp4").exists() else Path("dummy.mp4"),
            165.0, 20.0, 2160, 3840, enh_mode="ai", hint_str="podcast cricket", speech_turns=[5.0, 12.0],
        )
        self.assertIsNotNone(dyn_pc)
        self.assertIsNotNone(pre_pc)
        self.assertNotIn("scale=", pre_pc)

        # Verify background enhance status + stop endpoints
        import threading
        import urllib.request
        from http.server import HTTPServer
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            srv = HTTPServer(("127.0.0.1", 0), webui.make_handler(p, p, "tok_enh", webui.Runner(p)))
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                def call_e(ep, body=None):
                    hdrs = {"X-Token": "tok_enh", "Content-Type": "application/json"}
                    raw = json.dumps(body).encode() if body is not None else None
                    req = urllib.request.Request(f"http://127.0.0.1:{port}{ep}", data=raw, headers=hdrs)
                    with urllib.request.urlopen(req, timeout=5) as r:
                        return json.loads(r.read().decode())

                st = call_e("/api/enhance-status")
                self.assertIn("pct", st)
                self.assertFalse(st["running"])
                empty_batch = call_e("/api/enhance-batch", {"mode": "shader"})
                self.assertFalse(empty_batch["ok"])
                stop_r = call_e("/api/enhance-stop", {})
                self.assertTrue(stop_r["ok"])
            finally:
                srv.shutdown()
                srv.server_close()

            # Verify live progress pipe draining never deadlocks on heavy stderr (>64KB) and orphan temp cleanup works
            seen_lines = []
            rc_live, err_live = enhancer_engine.run_process_live(
                [sys.executable, "-c", "import sys; sys.stderr.write(('W'*200 + '\\n') * 700); sys.stderr.flush(); sys.stdout.write('out_time_us=1000000\\n'); sys.stdout.flush()"],
                stdout_line_cb=lambda ln: seen_lines.append(ln),
                stall_timeout_s=15.0,
            )
            self.assertEqual(rc_live, 0)
            self.assertIn("out_time_us=1000000", seen_lines)
            self.assertIn("WWWW", err_live)

            (p / ".stale_rerender.mp4").write_bytes(b"")
            (p / ".stale_edit.ass").write_text("x", encoding="utf-8")
            (p / "keep_real.mp4").write_bytes(b"ok")
            webui._cleanup_enhance_temps(p)
            self.assertFalse((p / ".stale_rerender.mp4").exists())
            self.assertFalse((p / ".stale_edit.ass").exists())
            self.assertTrue((p / "keep_real.mp4").exists())

    def test_creator_dna_outliers_and_kb_integration(self):
        import threading
        import types
        import urllib.request
        from http.server import HTTPServer
        import clipwatcher
        import creator_dna

        sample_vtt = (
            "WEBVTT\nKind: captions\nLanguage: en\n\n"
            "00:00:01.000 --> 00:00:03.000\n"
            "<00:00:01.100><c> Yo</c> Karl check this out\n\n"
            "00:00:03.000 --> 00:00:05.000\n"
            "Yo Karl check this out\n"
            "[Music]\n"
            "Nobody steals the $100,000 car!\n"
        )
        cleaned = creator_dna.clean_vtt_text(sample_vtt)
        self.assertNotIn("WEBVTT", cleaned)
        self.assertNotIn("<c>", cleaned)
        self.assertEqual(cleaned.count("Yo Karl check this out"), 1)
        self.assertIn("Nobody steals the $100,000 car!", cleaned)

        entries = [
            {"id": "1", "title": "Normal chill build", "url": "u1", "view_count": 100_000, "duration": 620, "is_short": False},
            {"id": "2", "title": "Another regular match", "url": "u2", "view_count": 120_000, "duration": 540, "is_short": False},
            {"id": "3", "title": "Quick stream warmup", "url": "u3", "view_count": 80_000, "duration": 420, "is_short": False},
            {"id": "4", "title": "INSANE GTA 6 Heist Steal", "url": "u4", "view_count": 900_000, "duration": 29, "is_short": True},
            {"id": "5", "title": "I Stole Karl Secret Supercar", "url": "u5", "view_count": 1_200_000, "duration": 35, "is_short": True},
        ]
        perf = creator_dna.compute_channel_outliers(entries, creator_hint="MrBeast Gaming")
        self.assertEqual(perf["max_views"], 1_200_000)
        self.assertEqual(perf["median_views"], 120_000)
        self.assertEqual(perf["viral_outliers"][0]["outlier_ratio"], 10.0)
        self.assertEqual(perf["best_clip_len_s"], 32)

        with tempfile.TemporaryDirectory() as d:
            kb_p = Path(d) / "creator_kb.json"
            dna_core, status = creator_dna._summarize_dna_with_gemini(
                {"display_name": "MrBeast Gaming", "channel_url": "https://www.youtube.com/@MrBeastGaming"},
                perf,
                [{"url": "u5", "transcript": cleaned}],
                api_key="",
            )
            self.assertEqual(status, "no_api_key")
            dna_core["catchphrases"] = ["yo karl", "steal it", "no way"]
            creator_dna._save_dna_to_kb(
                "mrbeastgaming",
                {"display_name": "MrBeast Gaming", "channel_url": "https://www.youtube.com/@MrBeastGaming"},
                perf, dna_core, status, kb_path=kb_p,
            )
            hit = creator_dna.lookup_creator_dna("https://www.youtube.com/@MrBeastGaming", kb_path=kb_p)
            self.assertIsNotNone(hit)
            self.assertEqual(hit["creator_id"], "mrbeastgaming")

            ctx = viral_engine.creator_context_text("MrBeast Gaming", path=kb_p)
            self.assertIn("MrBeast Gaming", ctx)
            self.assertIn("yo karl", ctx)
            self.assertIn("Acting style:", ctx)

            old_kb = viral_engine.DEFAULT_KB_PATH
            viral_engine.DEFAULT_KB_PATH = kb_p
            try:
                args = types.SimpleNamespace(
                    streamer="", channel="vod_abc", hype_words="clutch,yo karl",
                    profile="auto", auto_director=True, focus="viral", pre=15.0, post=12.0,
                )
                loaded = clipwatcher.apply_creator_dna(args, url="https://www.youtube.com/@MrBeastGaming", learn_missing=False)
                self.assertTrue(bool(loaded))
                self.assertEqual(args.streamer, "MrBeast Gaming")
                self.assertIn("steal it", args.hype_words.lower())
                self.assertEqual(args.hype_words.lower().count("yo karl"), 1)

                # Verify Web UI /api/creator-dna GET & POST delete routes cleanly with isolated KB
                runner = webui.Runner(Path(d))
                srv = HTTPServer(("127.0.0.1", 0), webui.make_handler(Path(d), Path(d), "tok_dna", runner))
                port = srv.server_address[1]
                th = threading.Thread(target=srv.serve_forever, daemon=True)
                th.start()
                try:
                    def call_dna(p, body=None):
                        hdrs = {"X-Token": "tok_dna", "Content-Type": "application/json"}
                        raw = json.dumps(body).encode() if body is not None else None
                        req = urllib.request.Request(f"http://127.0.0.1:{port}{p}", data=raw, headers=hdrs)
                        with urllib.request.urlopen(req, timeout=5) as r:
                            return json.loads(r.read().decode())

                    listed = call_dna("/api/creator-dna")
                    self.assertTrue(listed["ok"])
                    self.assertEqual(listed["creators"][0]["creator_id"], "mrbeastgaming")
                    bad_req = call_dna("/api/creator-dna", {"action": "analyze", "target": ""})
                    self.assertFalse(bad_req["ok"])
                    deleted = call_dna("/api/creator-dna", {"action": "delete", "creator_id": "mrbeastgaming"})
                    self.assertTrue(deleted["ok"])
                    self.assertEqual(deleted["creators"], [])
                finally:
                    srv.shutdown()
                    srv.server_close()
            finally:
                viral_engine.DEFAULT_KB_PATH = old_kb

    def test_clean_clip_naming_and_batch_rename(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            cd = root / "clips"
            info_d = cd / "info"
            info_d.mkdir(parents=True)
            s1 = review.build_clean_clip_stem(
                cd,
                category="gaming",
                streamer="Kai Cenat Live",
                title="Bank Heist Fails!",
                date_str="20261127",
            )
            self.assertTrue(s1.startswith("Gaming_01_KaiCenatLive_"), s1)
            self.assertIn("Bank_Heist_Fails", s1)
            self.assertTrue(s1.endswith("_20261127"), s1)

            s2 = review.build_clean_clip_stem(
                cd,
                category="gaming",
                streamer="Kai Cenat Live",
                title="Next Clutch",
                date_str="20261127",
                reserved={s1},
            )
            self.assertTrue(s2.startswith("Gaming_02_KaiCenatLive_"), s2)

            old_name = "vod_Hcg067atjCU_20261127-010146_HIGHLIGHTS.mp4"
            old_stem = Path(old_name).stem
            (cd / old_name).write_bytes(b"mp4")
            (cd / ".orphaned_tmp.mp4").write_bytes(b"tmp")
            (info_d / f"{old_stem}.jpg").write_bytes(b"jpg")
            (info_d / f"{old_stem}.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nYo\n", encoding="utf-8")
            (info_d / f"{old_stem}_post.txt").write_text("Post body", encoding="utf-8")
            (info_d / f"{old_stem}.meta.json").write_text(
                json.dumps({"category": "gaming", "streamer": "IShowSpeed", "title": "GTA Chase"}, indent=2),
                encoding="utf-8",
            )
            (cd / "clips.jsonl").write_text(
                json.dumps({"clip": old_name, "category": "gaming", "streamer": "IShowSpeed", "title": "GTA Chase"}) + "\n",
                encoding="utf-8",
            )
            (cd / "decisions.json").write_text(json.dumps({old_name: "keep"}), encoding="utf-8")

            res = review.rename_existing_clips(cd)
            self.assertTrue(res["ok"])
            self.assertEqual(res["cleaned_temps"], 1)
            self.assertEqual(res["renamed"], 1)
            self.assertFalse((cd / ".orphaned_tmp.mp4").exists())
            self.assertFalse((cd / old_name).exists())
            new_name = res["map"][old_name]
            new_stem = Path(new_name).stem
            self.assertTrue(new_name.startswith("Gaming_01_IShowSpeed_Gta_Chase_20261127"), new_name)
            self.assertTrue((cd / new_name).exists())
            self.assertTrue((info_d / f"{new_stem}.jpg").exists())
            self.assertTrue((info_d / f"{new_stem}.srt").exists())
            self.assertTrue((info_d / f"{new_stem}_post.txt").exists())
            rows = review.load_clips(cd)
            self.assertEqual(rows[0]["clip"], new_name)
            decs = json.loads((cd / "decisions.json").read_text(encoding="utf-8"))
            self.assertEqual(decs.get(new_name), "keep")
            self.assertNotIn(old_name, decs)

            vid_drive = root / "DriveVideos"
            info_drive = root / "DriveInfo"
            ns_dual = SimpleNamespace(sync_dir=vid_drive, info_sync_dir=info_drive)
            clipwatcher.sync_clip_to_drive(ns_dual, cd / new_name, new_stem, "gaming")
            self.assertTrue((vid_drive / "gaming" / new_name).exists())
            self.assertFalse((vid_drive / "gaming" / f"{new_stem}.jpg").exists())
            self.assertTrue((info_drive / "gaming" / f"{new_stem}.jpg").exists())
            self.assertTrue((info_drive / "gaming" / f"{new_stem}.srt").exists())
            self.assertTrue((info_drive / "gaming" / f"{new_stem}_post.txt").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
