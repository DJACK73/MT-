import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from mt_agent import webapi
from mt_agent.ffx import MediaError

HAVE = bool(shutil.which("ffmpeg"))


class WebTools(unittest.TestCase):
    def setUp(self) -> None:
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        inbox = self.root / "inbox"
        inbox.mkdir()
        (inbox / "a.mp4:Zone.Identifier").write_text("x")
        (inbox / "notes.txt").write_text("x")
        if HAVE:
            subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
                            "-f", "lavfi", "-i", "testsrc=size=64x64:rate=10:duration=1",
                            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(inbox / "a.mp4")],
                           check=True, capture_output=True)
        else:
            (inbox / "a.mp4").write_bytes(b"x")

    def test_list_inbox_only_videos(self) -> None:
        self.assertEqual(webapi.list_inbox(self.root), ["a.mp4"])

    def test_bad_names_refused(self) -> None:
        for n in ("../a.mp4", "notes.txt", "absent.mp4", ""):
            with self.assertRaises(ValueError):
                webapi.run_tool(self.root, n, "audio")
        with self.assertRaises(ValueError):
            webapi.run_tool(self.root, "a.mp4", "zzz")

    @unittest.skipUnless(HAVE, "ffmpeg absent")
    def test_audio_and_muet_in_output(self) -> None:
        self.assertEqual(webapi.run_tool(self.root, "a.mp4", "audio")["out"], "audio/a.m4a")
        self.assertEqual(webapi.run_tool(self.root, "a.mp4", "muet")["out"], "muet/a-muet.mp4")
        self.assertTrue((self.root / "output" / "audio" / "a.m4a").is_file())
        self.assertTrue((self.root / "output" / "muet" / "a-muet.mp4").is_file())
        self.assertEqual(webapi.list_inbox(self.root), ["a.mp4"])

    @unittest.skipUnless(HAVE, "ffmpeg absent")
    def test_no_overwrite(self) -> None:
        webapi.run_tool(self.root, "a.mp4", "audio")
        with self.assertRaises(MediaError):
            webapi.run_tool(self.root, "a.mp4", "audio")

    def test_stack_bad(self) -> None:
        for a, b, m in (("../a.mp4", "a.mp4", "cote"), ("a.mp4", "notes.txt", "cote"),
                        ("a.mp4", "absent.mp4", "dessus"), ("a.mp4", "a.mp4", "zzz")):
            with self.assertRaises(ValueError):
                webapi.run_stack(self.root, [a, b], m)

    @unittest.skipUnless(HAVE, "ffmpeg absent")
    def test_stack_ok(self) -> None:
        r = webapi.run_stack(self.root, ["a.mp4", "a.mp4"], "cote")
        self.assertEqual(r["out"], "collage/a__a-cote.mp4")
        self.assertTrue((self.root / "output" / "collage" / "a__a-cote.mp4").is_file())

    def test_video_path(self) -> None:
        self.assertEqual(webapi.video_path(self.root, "a.mp4").name, "a.mp4")
        for n in ("../a.mp4", "notes.txt", "absent.mp4", ""):
            with self.assertRaises(ValueError):
                webapi.video_path(self.root, n)

    def test_split_bad(self) -> None:
        for n, pts in (("../a.mp4", [0.5]), ("a.mp4", []), ("a.mp4", [0.01 * i for i in range(1, 22)])):
            with self.assertRaises(ValueError):
                webapi.run_split(self.root, n, pts)

    @unittest.skipUnless(HAVE, "ffmpeg absent")
    def test_split_two(self) -> None:
        r = webapi.run_split(self.root, "a.mp4", [0.5])
        self.assertEqual([n[-6:] for n in r["out"]], ["_1.mp4", "_2.mp4"])
        self.assertTrue(all(n.startswith("clips/a_") for n in r["out"]))
        for n in r["out"]:
            self.assertTrue((self.root / "output" / n).is_file())
        with self.assertRaises(ValueError):
            webapi.run_split(self.root, "a.mp4", [0.5])
        r2 = webapi.run_split(self.root, "a.mp4", [0.3])  # autres repères : acceptée
        self.assertTrue(set(r["out"]).isdisjoint(r2["out"]))
        for pts in ([0.0], [5.0], [float("nan")], [0.6, 0.3]):
            with self.assertRaises(ValueError):
                webapi.run_split(self.root, "a.mp4", pts)

    @unittest.skipUnless(HAVE, "ffmpeg absent")
    @unittest.skipUnless(HAVE, "ffmpeg")
    def test_split_music(self) -> None:
        m = self.root / "inbox" / "musique"
        m.mkdir()
        subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                        "sine=frequency=440:duration=2", "-c:a", "aac", str(m / "s.m4a")], check=True, capture_output=True)
        r = webapi.run_split_music(self.root, "s.m4a", [1.0])
        self.assertEqual(len(r["out"]), 2)
        for o in r["out"]:
            self.assertTrue((self.root / "output" / o).is_file())
        for n, pts in (("s.m4a", [1.0]), ("../a.mp4", [1.0]), ("s.m4a", [5.0])):
            with self.assertRaises(ValueError):
                webapi.run_split_music(self.root, n, pts)

    @unittest.skipUnless(HAVE, "ffmpeg")
    def test_join_music(self) -> None:
        m = self.root / "inbox" / "musique"
        m.mkdir()
        for n, f in (("a.m4a", 440), ("b.m4a", 660)):
            subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                            f"sine=frequency={f}:duration=1", "-c:a", "aac", str(m / n)], check=True, capture_output=True)
        r = webapi.run_join_music(self.root, ["a.m4a", "b.m4a"])
        self.assertTrue((self.root / "output" / r["out"]).is_file())
        for names in (["a.m4a"], ["a.m4a"] * 5, ["a.m4a", "../a.mp4"], ["a.m4a", "b.m4a"]):
            with self.assertRaises(ValueError):
                webapi.run_join_music(self.root, names)

    def test_split_four(self) -> None:
        r = webapi.run_split(self.root, "a.mp4", [0.25, 0.5, 0.75])
        self.assertEqual(len(r["out"]), 4)
        self.assertTrue(all((self.root / "output" / n).is_file() for n in r["out"]))

    @unittest.skipUnless(HAVE, "ffmpeg absent")
    def test_split_free_count(self) -> None:
        r = webapi.run_split(self.root, "a.mp4", [0.3, 0.7])
        self.assertEqual([n[-6:] for n in r["out"]], ["_1.mp4", "_2.mp4", "_3.mp4"])

    def test_cancel_jobs_idle(self) -> None:
        self.assertEqual(webapi.cancel_jobs(), {"cancelled": 0})

    @unittest.skipUnless(HAVE, "ffmpeg absent")
    def test_cancel_epoch_refuses_next(self) -> None:
        from mt_agent import ffx
        ep = ffx.epoch()
        ffx.cancel_all()
        with ffx.cancellable(ep):
            with self.assertRaises(MediaError):
                ffx.run_ffmpeg(["-version"])
        ffx.run_ffmpeg(["-version"])

    @unittest.skipUnless(HAVE, "ffmpeg absent")
    def test_cancel_kills_running_ffmpeg(self) -> None:
        import threading
        import time
        from mt_agent import ffx
        out = self.root / "output" / "long.mp4"
        out.parent.mkdir(parents=True)
        res: list = []

        def work() -> None:
            try:
                with ffx.cancellable():
                    ffx.run_ffmpeg(["-f", "lavfi", "-i", "testsrc=size=1280x720:rate=30:duration=600",
                                    "-c:v", "libx264", "-preset", "veryslow"], out)
                res.append("fini")
            except MediaError as e:
                res.append(str(e))

        t = threading.Thread(target=work)
        t.start()
        for _ in range(100):
            if ffx._PROCS:
                break
            time.sleep(0.1)
        self.assertEqual(ffx.cancel_all(), 1)
        t.join(15)
        self.assertFalse(t.is_alive())
        self.assertEqual(res, ["annulé"])
        self.assertFalse(out.exists())
        self.assertEqual(list(out.parent.glob("*.part")), [])

    def test_crop_bad(self) -> None:
        for names, side, pct in ((["../a.mp4"], "gauche", 25), ([], "gauche", 25), (["a.mp4"], "haut", 25),
                                 (["a.mp4"], "gauche", 0), (["a.mp4"], "gauche", 80),
                                 (["a.mp4", "a.mp4"], "gauche", 25)):
            with self.assertRaises(ValueError):
                webapi.start_crop(self.root, names, side, pct)

    @unittest.skipUnless(HAVE, "ffmpeg absent")
    def test_crop_job_ok(self) -> None:
        import time
        webapi.start_crop(self.root, ["a.mp4"], "droite", 25)
        j: dict = {}
        for _ in range(300):
            j = webapi.get_cropjob()
            if j.get("state") == "done":
                break
            time.sleep(0.1)
        self.assertEqual(j.get("results"), ["recadre/a_sans-visage.mp4"])
        self.assertEqual(j.get("errors"), [])
        self.assertTrue((self.root / "output" / "recadre" / "a_sans-visage.mp4").is_file())
        with self.assertRaises(ValueError):
            webapi.start_crop(self.root, ["a.mp4"], "droite", 25)

    @unittest.skipUnless(HAVE, "ffmpeg absent")
    def test_crop_sides(self) -> None:
        from mt_agent import avtools
        for side in ("gauche", "droite"):
            out = self.root / "output" / f"c_{side}.mp4"
            out.parent.mkdir(exist_ok=True)
            avtools.crop_video(self.root / "inbox" / "a.mp4", out, side, 25.0)
            w = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                "stream=width", "-of", "csv=p=0", str(out)],
                               capture_output=True, text=True).stdout.strip()
            self.assertEqual(w, "48")


import unittest
from mt_agent import webapi


class TestLoopAndOutputs(unittest.TestCase):
    def test_find_loop_beat_aligned(self):
        import numpy as np
        from mt_agent import loopmusic as L
        sr, T = L.ASR, 40
        t = np.arange(T * sr) / sr
        y = np.zeros_like(t)
        for k in np.arange(0, T, 0.5):
            i, n = int(k * sr), int(0.1 * sr)
            tt = np.arange(n) / sr
            y[i:i + n] += np.sin(2 * np.pi * (60 + 120 * np.exp(-tt * 30)) * tt) * np.exp(-tt * 25)
        for k in range(int(T / 0.5)):
            i, n = int(k * 0.5 * sr), int(0.45 * sr)
            tt = np.arange(n) / sr
            y[i:i + n] += 0.3 * np.sin(2 * np.pi * [220, 262, 330, 294, 247, 311, 392, 349][k % 8] * tt) * np.exp(-tt * 3)
        a, b, sim, tim = L.find_loop(y.astype(np.float32))
        beats = (b - a) * L.HOP / sr / 0.5
        self.assertLess(abs(beats - round(beats)), 0.1)
        self.assertGreater(sim, L.MINRHY)

    def test_loop_validations(self):
        import tempfile
        from pathlib import Path
        for bad in (None, True, 5, 901, "60"):
            with self.assertRaises(ValueError):
                webapi.run_loop_music(Path("."), "x.m4a", bad)
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(ValueError):
                webapi.run_loop_music(Path(d), "../x.m4a", 60)
            with self.assertRaises(ValueError):
                webapi.run_loop_music(Path(d), "absente.m4a", 60)

    def test_output_path(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.assertEqual(webapi.list_outputs(root), [])
            (root / "output" / "audio").mkdir(parents=True)
            (root / "output" / "audio" / "a.m4a").write_bytes(b"x")
            (root / "output" / "audio" / "b.txt").write_bytes(b"x")
            self.assertEqual(webapi.list_outputs(root), ["audio/a.m4a"])
            self.assertEqual(webapi.output_path(root, "audio/a.m4a").name, "a.m4a")
            for bad in ("../a.m4a", "audio/b.txt", "audio", "", "absent.m4a"):
                with self.assertRaises(ValueError):
                    webapi.output_path(root, bad)
