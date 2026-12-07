"""Independent synthetic controls for the offline browser QA checker."""
import base64
import io
import math
import os
import re
import struct
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path

CHECKER = Path(__file__).with_name("browser-recording-qa.py")


class BrowserQaAcceptance(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def cli(self, *args):
        return subprocess.run([sys.executable, str(CHECKER), *map(str, args)],
                              capture_output=True, text=True, timeout=50)

    def test_generated_fixture_contains_nonempty_local_pcm_and_is_exclusive(self):
        target = self.root / "fixture.html"
        made = self.cli("make-page", target)
        self.assertEqual(made.returncode, 0, made.stderr)
        html = target.read_text()
        self.assertNotIn("http://", html)
        self.assertNotIn("https://", html)
        self.assertIn("oscillator.frequency.value = 997", html)
        encoded = re.search(r"data:audio/wav;base64,([A-Za-z0-9+/=]+)", html)
        self.assertIsNotNone(encoded)
        with wave.open(io.BytesIO(base64.b64decode(encoded[1])), "rb") as pcm:
            self.assertEqual((pcm.getframerate(), pcm.getsampwidth(), pcm.getnchannels()), (48000, 2, 1))
            count = pcm.getnframes()
            self.assertEqual(count, 31200)
            raw = struct.unpack(f"<{count}h", pcm.readframes(count))
            windows = sum(a <= 0 < b for a, b in zip(raw, raw[1:]))
            self.assertAlmostEqual(windows / .65, 1511, delta=3)
        self.assertEqual(self.cli("make-page", target).returncode, 2)
        self.assertEqual(target.read_text(), html)

    def make_clip(self, label, web, media, overlay):
        wav = self.root / f"{label}.wav"
        clip = self.root / f"{label}.mp4"
        with wave.open(str(wav), "wb") as stream:
            stream.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
            samples = []
            for i in range(48000 * 3):
                time = i / 48000
                hz = web if .35 <= time < 1.0 else media if 1.4 <= time < 2.05 else 0
                sample = round(5000 * math.sin(2 * math.pi * hz * time)) if hz else 0
                samples.append(sample)
            stream.writeframes(struct.pack(f"<{len(samples)}h", *samples))
        command = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-f", "lavfi", "-i",
                   "color=c=0x20242a:s=160x96:r=24:d=3", "-i", str(wav)]
        if overlay:
            # Author the same four expected colors independently in the reference video.
            command += ["-vf", ",".join(f"drawbox=x={x}:y={y}:w=48:h=32:color={color}:t=fill"
                                         for x, y, color in ((16,16,"0xe11e28"),(64,16,"0x1ecd2d"),
                                                             (16,48,"0x2841dc"),(64,48,"0xe1c31e")))]
        subprocess.run([*command, "-c:v", "libx264", "-threads", "2", "-c:a", "aac",
                        "-n", str(clip)], check=True, timeout=15)
        return clip

    def test_checker_accepts_expected_witnesses_and_rejects_control_clips(self):
        for label, web, media, overlay, expected in (
                ("positive", 997, 1511, True, None),
                ("wrong_tone", 997, 1791, True, "missing expected QA tones"),
                ("silence", 0, 0, True, "missing expected QA tones"),
                ("wrong_order", 1511, 997, True, "expected one Web Audio tone"),
                ("no_overlay", 997, 1511, False, "overlay marker was not found")):
            with self.subTest(label=label):
                clip = self.make_clip(label, web, media, overlay)
                result = self.cli("check", clip, "--x", "16", "--y", "16")
                if expected:
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn(expected, result.stderr)
                    self.assertFalse(result.stdout)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("cannot establish browser routing provenance", result.stdout)
                    out = os.getenv("STREAMABLE_BROWSER_QA_EVIDENCE")
                    if out:
                        Path(out).write_text(result.stdout)


if __name__ == "__main__":
    unittest.main()
