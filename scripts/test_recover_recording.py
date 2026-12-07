"""CPU-only recovery acceptance with generated local media and no game or network."""
import hashlib
import importlib.util
import json
import math
import os
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).with_name("recover-recording.py")
SPEC = importlib.util.spec_from_file_location("recover_recording", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class LargeWavHeaders(unittest.TestCase):
    def test_inspects_unsigned_and_recognizes_only_exact_legacy_cap(self):
        payload = 0x8000_0040
        for riff_size, data_size, legacy in (
            (payload + 36, payload, False),
            (0x7fff_ffff, 0x7fff_ffff, True),
            (0x7fff_ffff, 123, None),
        ):
            with self.subTest(legacy=legacy), tempfile.TemporaryFile() as source:
                source.write(MODULE._WAV.pack(
                    b"RIFF", riff_size, b"WAVE", b"fmt ", 16, 1, 2,
                    48000, 192000, 4, 16, b"data", data_size,
                ))
                source.truncate(MODULE._WAV.size + payload)
                source.seek(0)
                if legacy is None:
                    with self.assertRaisesRegex(ValueError, "disagree"):
                        MODULE.pcm_info(source)
                else:
                    report, size = MODULE.pcm_info(source)
                    self.assertEqual(size, payload)
                    self.assertEqual(report.get("wav_header_legacy_capped", False), legacy)


class ProbeStreaming(unittest.TestCase):
    def test_no_partial_timeline_passes_when_the_probe_fails_at_end(self):
        code = "print('frame|pts_time=0.000000', flush=True); raise SystemExit(7)"
        with MODULE.probe_lines([sys.executable, "-c", code], 5) as rows:
            self.assertEqual(next(rows), b"frame|pts_time=0.000000")
            with self.assertRaisesRegex(ValueError, "ffprobe exited 7"):
                next(rows)

    def test_a_probe_that_keeps_its_pipe_open_is_timed_out(self):
        code = "import time; print('frame|pts_time=0.000000', flush=True); time.sleep(30)"
        with self.assertRaises(subprocess.TimeoutExpired):
            with MODULE.probe_lines([sys.executable, "-c", code], 1) as rows:
                self.assertEqual(next(rows), b"frame|pts_time=0.000000")
                next(rows)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg with libx264 and ffprobe required")
class RecoveryAcceptance(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.video = self.root / "fixture-video.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x96:r=20",
                        "-t", "0.8", "-c:v", "libx264", "-threads", "2", str(self.video)], check=True, timeout=15)
        self.audio = self.root / "fixture-audio.wav"
        pcm = b"".join(struct.pack("<hh", sample, sample) for sample in (
            round(7000*math.sin(2*math.pi*1000*i/48000)) for i in range(24000)))
        self.header = (b"RIFF", 0, b"WAVE", b"fmt ", 16, 1, 2, 48000, 192000, 4, 16, b"data", 0)
        self.pcm = pcm
        self.audio.write_bytes(MODULE._WAV.pack(*self.header) + pcm + b"\x10\x00")
        self.target = self.root / "rescue.mkv"

    def cli(self, *args):
        return subprocess.run([sys.executable, str(SCRIPT), "--video", str(self.video),
                               "--audio", str(self.audio), "--audio-offset-ms", "200",
                               "-o", str(self.target), *args],
                              capture_output=True, text=True, timeout=20)

    def test_sigterm_clears_staging_and_allows_verified_dual_track_retry(self):
        self.check_interrupted_dual_track_retry("mux")

    def test_sigterm_during_timeline_verification_allows_dual_track_retry(self):
        self.check_interrupted_dual_track_retry("timeline")

    def check_interrupted_dual_track_retry(self, phase):
        tools = self.root / "tools"
        tools.mkdir()
        marker = self.root / "child.pid"
        start_fixture = (
            f"Path({str(marker)!r}).write_text(str(os.getpid()))\n"
            "time.sleep(30)\n"
        )
        imports = f"#!{sys.executable}\nimport os, sys, time\nfrom pathlib import Path\n"
        if phase == "mux":
            tool = tools / "ffmpeg"
            tool.write_text(imports +
                "if '-protocols' in sys.argv: raise SystemExit(0)\n"
                "Path(sys.argv[-1]).write_bytes(b'partial mux')\n" + start_fixture)
        else:
            tool = tools / "ffprobe"
            real_probe = shutil.which("ffprobe")
            tool.write_text(imports +
                "if '-show_frames' in sys.argv and 'compact' in sys.argv:\n"
                "    path = next((Path(p) for p in sys.argv if p.endswith('/recovered.mkv')), None)\n"
                "    if path is not None:\n"
                "        assert path.stat().st_size > 1000\n"
                "        " + start_fixture.replace("\n", "\n        ").rstrip() + "\n"
                f"os.execv({real_probe!r}, [{real_probe!r}, *sys.argv[1:]])\n")
        tool.chmod(0o700)
        mic = self.root / "fixture-mic.wav"
        mic.write_bytes(MODULE._WAV.pack(*self.header) + self.pcm[::-1])
        retry_args = ("--mic-audio", str(mic), "--mic-offset-ms", "-100", "--verify-before-publish")
        sources = {file: file.read_bytes() for file in (self.video, self.audio, mic)}
        env = {**os.environ, "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"}
        with subprocess.Popen(
            [sys.executable, str(SCRIPT), "--video", str(self.video), "--audio", str(self.audio),
             "--audio-offset-ms", "200", "-o", str(self.target), *retry_args],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as proc:
            child = None
            try:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and proc.poll() is None:
                    if marker.exists() and marker.stat().st_size:
                        child = int(marker.read_text())
                        break
                    time.sleep(0.01)
                self.assertIsNotNone(child, f"fixture {phase} did not start")
                proc.terminate()
                stdout, stderr = proc.communicate(timeout=5)
                self.assertEqual(proc.returncode, 128 + signal.SIGTERM, stderr)
                self.assertEqual(stdout, "")
                self.assertIn("Recovery interrupted", stderr)
                with self.assertRaises(ProcessLookupError):
                    os.kill(child, 0)
                self.assertFalse(self.target.exists())
                self.assertEqual(list(self.root.glob(".streamable-recovery-*")), [])
                self.assertEqual({file: file.read_bytes() for file in sources}, sources)
            finally:
                if proc.poll() is None:
                    proc.kill()
                if child is not None:
                    try:
                        os.kill(child, signal.SIGKILL)
                    except ProcessLookupError:
                        pass

        retried = self.cli(*retry_args)
        self.assertEqual(retried.returncode, 0, retried.stderr)
        proof = json.loads(retried.stdout)["full_verification"]
        self.assertTrue(self.target.is_file())
        self.assertEqual(proof["timeline_check"]["decoded_video_frames"], 16)
        self.assertEqual(proof["pcm_sha256"], hashlib.sha256(self.pcm).hexdigest())
        self.assertAlmostEqual(proof["start_offset_check"]["audio_minus_video_ms"], 200, delta=2)
        microphone = proof["microphone_audio"]
        self.assertEqual(microphone["pcm_sha256"], hashlib.sha256(self.pcm[::-1]).hexdigest())
        self.assertAlmostEqual(microphone["start_offset_check"]["audio_minus_video_ms"], -100, delta=2)
        published = self.target.read_bytes()
        self.assertNotEqual(self.cli(*retry_args).returncode, 0)
        self.assertEqual(self.target.read_bytes(), published)
        self.assertEqual({file: file.read_bytes() for file in sources}, sources)

    def plan(self, *args):
        return subprocess.run([sys.executable, str(SCRIPT), "--inspect", "--video", str(self.video),
                               "--audio", str(self.audio), *args],
                              capture_output=True, text=True, timeout=20)

    def copy_session(self, directory, stem, *, microphone=False):
        descriptor = directory / f"{stem}.recovery.json"
        descriptor.write_text(json.dumps({"version": 1, "video_extension": "mp4", "microphone": microphone}))
        shutil.copyfile(self.video, directory / f"{stem}-video.mp4")
        shutil.copyfile(self.audio, directory / f"{stem}-audio.wav")
        if microphone:
            (directory / f"{stem}-mic.wav").write_bytes(MODULE._WAV.pack(*self.header) + self.pcm[::-1])
        return descriptor

    def batch(self, source, destination, *options):
        return subprocess.run([sys.executable, str(SCRIPT), "--recover-directory", str(source),
                               "--output-dir", str(destination), "--audio-offset-ms", "200", *options],
                              capture_output=True, text=True, timeout=45)

    def test_batch_recovers_declared_tracks_and_verifies_a_repeated_run(self):
        source, destination = self.root / "sidecars", self.root / "rescued"
        source.mkdir()
        destination.mkdir()
        single = "stream-able-20261203-180455"
        dual = single + "-2"
        self.copy_session(source, single)
        self.copy_session(source, dual, microphone=True)
        # Without a descriptor these names never select themselves.
        shutil.copyfile(self.video, source / f"{single}-3-video.mp4")
        shutil.copyfile(self.audio, source / f"{single}-3-audio.wav")
        # A combined file marks a finalized session even if sidecars remain.
        completed = "stream-able-20261203-184500"
        self.copy_session(source, completed)
        shutil.copyfile(self.video, source / f"{completed}.mp4")
        sources = {path.name: path.read_bytes() for path in source.iterdir()}

        result = self.batch(source, destination, "--mic-offset-ms", "-100")
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = {row["stem"]: row for row in json.loads(result.stdout)["sessions"]}
        self.assertEqual(set(rows), {single, dual, completed})
        self.assertEqual(rows[single]["status"], "recovered")
        self.assertEqual(rows[dual]["status"], "recovered")
        self.assertEqual(rows[completed]["status"], "combined_source_present")
        proof = rows[dual]["report"]["full_verification"]
        self.assertEqual(proof["pcm_sha256"], hashlib.sha256(self.pcm).hexdigest())
        self.assertEqual(proof["microphone_audio"]["pcm_sha256"], hashlib.sha256(self.pcm[::-1]).hexdigest())
        self.assertAlmostEqual(proof["microphone_audio"]["start_offset_check"]["audio_minus_video_ms"], -100, delta=2)
        outputs = {path.name: (path.stat().st_ino, path.read_bytes()) for path in destination.iterdir()}
        self.assertEqual(set(outputs), {f"{single}.mkv", f"{dual}.mkv"})

        replay = self.batch(source, destination, "--mic-offset-ms", "-100")
        self.assertEqual(replay.returncode, 0, replay.stderr)
        replay_rows = {row["stem"]: row["status"] for row in json.loads(replay.stdout)["sessions"]}
        self.assertEqual(replay_rows, {single: "verified_existing", dual: "verified_existing",
                                       completed: "combined_source_present"})
        self.assertEqual({path.name: (path.stat().st_ino, path.read_bytes()) for path in destination.iterdir()}, outputs)
        self.assertEqual({path.name: path.read_bytes() for path in source.iterdir()}, sources)

    def test_batch_reports_independent_failures_and_leaves_conflicting_outputs(self):
        source, destination = self.root / "sidecars", self.root / "rescued"
        source.mkdir()
        destination.mkdir()
        first = "stream-able-20261203-180455"
        malformed, missing_mic, conflict = (first + f"-{index}" for index in range(2, 5))
        self.copy_session(source, first)
        self.copy_session(source, malformed).write_text("{}")
        self.copy_session(source, missing_mic, microphone=True)
        self.copy_session(source, conflict)
        occupied = destination / f"{conflict}.mkv"
        occupied.write_bytes(b"keep unrelated output")

        result = self.batch(source, destination)
        self.assertEqual(result.returncode, 2, result.stderr)
        rows = {row["stem"]: row for row in json.loads(result.stdout)["sessions"]}
        self.assertEqual({stem: row["status"] for stem, row in rows.items()},
                         {first: "recovered", malformed: "failed", missing_mic: "failed", conflict: "failed"})
        self.assertIn("supply --mic-offset-ms", rows[missing_mic]["error"])
        self.assertEqual(occupied.read_bytes(), b"keep unrelated output")
        self.assertEqual({path.name for path in destination.iterdir()}, {f"{first}.mkv", f"{conflict}.mkv"})
        same_directory = self.batch(source, source)
        self.assertEqual(same_directory.returncode, 2)
        self.assertIn("different", same_directory.stderr)
        self.assertFalse(list(source.glob("*.mkv")))

    def test_verified_recovery_publishes_after_full_selected_track_checks(self):
        mic = self.root / "fixture-mic.wav"
        mic.write_bytes(MODULE._WAV.pack(*self.header) + self.pcm[::-1])
        sources = {path: path.read_bytes() for path in (self.video, self.audio, mic)}
        result = self.cli("--verify-before-publish", "--audio-prefix-ms", "400",
                          "--mic-audio", str(mic), "--mic-offset-ms", "-100")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        proof = report["full_verification"]
        self.assertEqual(proof["pcm_frames"], 19_200)
        self.assertEqual(proof["pcm_sha256"], hashlib.sha256(self.pcm[:19_200 * 4]).hexdigest())
        self.assertEqual(proof["timeline_check"]["decoded_video_frames"], 16)
        self.assertAlmostEqual(proof["start_offset_check"]["audio_minus_video_ms"], 200, delta=2)
        microphone = proof["microphone_audio"]
        self.assertEqual(microphone["pcm_sha256"], hashlib.sha256(self.pcm[::-1]).hexdigest())
        self.assertAlmostEqual(microphone["start_offset_check"]["audio_minus_video_ms"], -100, delta=2)
        self.assertTrue(self.target.is_file())
        self.assertEqual({path: path.read_bytes() for path in sources}, sources)
        self.assertFalse(list(self.root.glob(".streamable-recovery-*")))

    def test_verified_recovery_refuses_a_source_changed_after_verification(self):
        verify_output = MODULE.verify_output

        def change_source(*args, **kwargs):
            report = verify_output(*args, **kwargs)
            with self.audio.open("ab") as source:
                source.write(b"\0\0\0\0")
            return report

        with patch.object(MODULE, "verify_output", side_effect=change_source):
            with self.assertRaisesRegex(ValueError, "source changed during recovery"):
                MODULE.recover(self.video, self.audio, self.target, 200, 15, verify_before_publish=True)
        self.assertFalse(self.target.exists())
        self.assertFalse(list(self.root.glob(".streamable-recovery-*")))

    def test_verified_recovery_rejects_decodable_but_altered_pcm_before_publication(self):
        original_run = MODULE.run
        sources = {path: path.read_bytes() for path in (self.video, self.audio)}

        def alter_staged_audio(argv, timeout):
            result = original_run(argv, timeout)
            if "-n" in argv and "-map_chapters" in argv:
                mux = Path(argv[-1])
                altered = mux.with_name("altered.mkv")
                original_run([
                    argv[0], "-nostdin", "-v", "error", "-i", str(mux), "-map", "0",
                    "-c:v", "copy", "-c:a", "pcm_s16le",
                    "-af", "volume=0:enable='gte(t,0.5)'", str(altered),
                ], timeout)
                altered.replace(mux)
            return result

        with patch.object(MODULE, "run", side_effect=alter_staged_audio):
            bounded = MODULE.recover(self.video, self.audio, self.target, 200, 15)
            self.assertEqual(bounded["verification"], "decoded both tracks in first 240 packets")
            with self.assertRaisesRegex(ValueError, "PCM samples differ"):
                MODULE.verify_output(self.video, self.audio, self.target, 15, 200)
            self.target.unlink()
            with self.assertRaisesRegex(ValueError, "PCM samples differ"):
                MODULE.recover(self.video, self.audio, self.target, 200, 15, verify_before_publish=True)
        self.assertFalse(self.target.exists())
        self.assertFalse(list(self.root.glob(".streamable-recovery-*")))
        self.assertEqual({path: path.read_bytes() for path in sources}, sources)

    def test_recovery_reads_two_bounded_pcm_ranges_without_staging(self):
        protocols = MODULE.run(["ffmpeg", "-hide_banner", "-protocols"], 5)
        if not any(line.strip() == "subfile" for line in protocols.splitlines()):
            self.skipTest("FFmpeg does not support the subfile protocol")
        unusual = self.audio.rename(self.root / "program, : # voice.wav")
        mic = self.root / "mic.wav"
        mic.write_bytes(unusual.read_bytes())
        original = unusual.read_bytes()
        with patch.object(MODULE, "recover_pcm", side_effect=AssertionError("unexpected PCM copy")):
            report = MODULE.recover(self.video, unusual, self.target, 75, 15, 200, mic, -125,
                                    verify_before_publish=True)
        self.assertEqual(report["pcm_frames"], 9600)
        self.assertEqual(report["microphone_audio"]["pcm_frames"], 24000)
        self.assertEqual(unusual.read_bytes(), original)
        self.assertEqual(mic.read_bytes(), original)

    def test_recovery_falls_back_to_copy_when_ffmpeg_lacks_subfile(self):
        original_run = MODULE.run

        def legacy_run(argv, timeout):
            return "Input:\n  file\nOutput:\n  file\n" if "-protocols" in argv else original_run(argv, timeout)

        with patch.object(MODULE, "run", side_effect=legacy_run), \
             patch.object(MODULE, "recover_pcm", wraps=MODULE.recover_pcm) as copy:
            MODULE.recover(self.video, self.audio, self.target, 75, 15, verify_before_publish=True)
        copy.assert_called_once()
        self.assertTrue(self.target.is_file())
        self.assertFalse(list(self.root.glob(".streamable-recovery-*")))

    def test_discovery_then_explicit_inspection_and_recovery(self):
        primary = "stream-able-20261203-123456"
        secondary = primary + "-2"
        blocked = "stream-able-20261204-123456"
        collision = "stream-able-20261205-123456"
        orphan = "stream-able-20261206-123456"
        self.video = self.video.rename(self.root / (primary + "-video.mp4"))
        self.audio = self.audio.rename(self.root / (primary + "-audio.wav"))
        (self.root / (primary + "-mic.wav")).touch()
        (self.root / (secondary + "-video.mp4")).touch()
        (self.root / (secondary + "-video.webm")).touch()
        (self.root / (blocked + "-video.mp4")).symlink_to(self.video)
        (self.root / (blocked + "-audio.wav")).touch()
        for suffix in ("-video.mp4", "-audio.wav", ".mp4"):
            (self.root / (collision + suffix)).touch()
        (self.root / (orphan + "-audio.wav")).touch()
        (self.root / "stream-able-20261207-123456.mp4").touch()
        (self.root / "nested").mkdir()
        (self.root / "nested" / (orphan + "-video.mp4")).touch()
        (self.root / "stream-able-20261208-123456-video.mp4").mkdir()
        (self.root / "stream-able-20261209-123456-audio.wav").symlink_to("missing")

        def snapshot():
            return {p.name: (p.lstat().st_mtime_ns, p.lstat().st_size)
                    for p in self.root.rglob("*")}

        before = snapshot()
        cmd = [sys.executable, str(SCRIPT), "--discover", str(self.root)]
        # The discovery entry point works without either FFmpeg tool on PATH.
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10,
                                env={**os.environ, "PATH": "/missing"})
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["mode"], "discover")
        groups = {group["stem"]: group for group in report["recordings"]}
        self.assertEqual(list(groups), [
            primary, secondary, blocked, collision, orphan,
            "stream-able-20261208-123456", "stream-able-20261209-123456",
        ])
        self.assertEqual([g["status"] for g in groups.values()], [
            "candidate_for_inspection", "ambiguous_or_nonregular", "ambiguous_or_nonregular",
            "combined_name_present", "missing_video_or_program_audio",
            "ambiguous_or_nonregular", "ambiguous_or_nonregular",
        ])
        self.assertEqual(groups[primary]["files"]["mic"], [
            {"name": primary + "-mic.wav", "regular": True},
        ])
        self.assertEqual(snapshot(), before)
        for flags in (["--inspect"], ["--verify-before-publish"], ["--timeout", "2"], ["--audio-offset-ms", "0"],
                      ["--video", str(self.video)], ["-o", str(self.target)]):
            invalid = subprocess.run(cmd + flags, capture_output=True, text=True, timeout=10)
            self.assertEqual(invalid.returncode, 2)
            self.assertIn("--discover takes only", invalid.stderr)
        symlink = self.root / "alias"
        symlink.symlink_to(self.root)
        invalid = subprocess.run(cmd[:-1] + [str(symlink)], capture_output=True, text=True, timeout=10)
        self.assertEqual(invalid.returncode, 2)
        self.assertIn("not a symlink", invalid.stderr)

        inspection = self.plan()
        self.assertEqual(inspection.returncode, 0, inspection.stderr)
        self.assertEqual(json.loads(inspection.stdout)["video"]["sampled_frames_decoded"], 16)
        recovery = self.cli()
        self.assertEqual(recovery.returncode, 0, recovery.stderr)
        self.assertEqual(json.loads(recovery.stdout)["verification"], "decoded both tracks in first 240 packets")

    def test_full_output_verification_matches_and_detects_content_changes(self):
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        verify = [sys.executable, str(SCRIPT), "--verify-output", str(self.target),
                  "--video", str(self.video), "--audio", str(self.audio)]

        def check(*extra):
            return subprocess.run([*verify, *extra], capture_output=True, text=True, timeout=20)

        snapshot = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.root.iterdir()}
        result = check()
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["mode"], "verify-output")
        self.assertEqual(report["pcm_frames"], 24000)
        self.assertEqual(report["pcm_sha256"], hashlib.sha256(self.pcm).hexdigest())
        self.assertEqual({p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.root.iterdir()}, snapshot)
        for extra in (["--inspect"], ["-o", str(self.root / "another.mkv")], ["--audio-offset-ms", "0"]):
            self.assertEqual(check(*extra).returncode, 2)

        old_audio = self.audio.read_bytes()
        self.audio.write_bytes(old_audio[:44] + bytes(len(self.pcm)) + old_audio[-2:])
        result = check()
        self.assertEqual(result.returncode, 2)
        self.assertIn("PCM samples differ", result.stderr)
        self.audio.write_bytes(old_audio)
        self.video.unlink()
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi",
                        "-i", "color=blue:size=160x96:rate=20", "-t", "0.8", "-c:v", "libx264",
                        "-threads", "2", str(self.video)], check=True, timeout=15)
        result = check()
        self.assertEqual(result.returncode, 2)
        self.assertIn("decoded video differs", result.stderr)
        self.video.write_bytes(snapshot[self.video][1])

        self.target.write_bytes(snapshot[self.target][1][:800])
        result = check()
        self.assertEqual(result.returncode, 2)
        self.assertFalse(result.stdout)

    def test_verify_output_checks_decoded_start_offset_only_when_explicit(self):
        for requested in (200, -150, 0, 4000):
            with self.subTest(requested=requested):
                recovered = self.cli("--audio-offset-ms", str(requested))
                self.assertEqual(recovered.returncode, 0, recovered.stderr)
                verify = [sys.executable, str(SCRIPT), "--verify-output", str(self.target),
                          "--video", str(self.video), "--audio", str(self.audio)]

                def check(*extra):
                    return subprocess.run([*verify, *extra], capture_output=True, text=True, timeout=20)

                unchecked = check()
                self.assertEqual(unchecked.returncode, 0, unchecked.stderr)
                self.assertIsNone(json.loads(unchecked.stdout)["start_offset_check"])
                match = check("--expect-offset-ms", str(requested))
                self.assertEqual(match.returncode, 0, match.stderr)
                timing = json.loads(match.stdout)["start_offset_check"]
                self.assertAlmostEqual(timing["audio_minus_video_ms"], requested, places=4)
                self.assertEqual(timing["tolerance_ms"], 2)
                self.assertEqual(check("--expect-offset-ms", str(requested + 2)).returncode, 0)
                wrong = check("--expect-offset-ms", str(requested + 3))
                self.assertEqual(wrong.returncode, 2)
                self.assertIn("decoded audio start offset", wrong.stderr)
                self.assertFalse(wrong.stdout)
                invalid = check("--expect-offset-ms", "nan")
                self.assertEqual(invalid.returncode, 2)
                self.assertIn("finite", invalid.stderr)
                self.target.unlink()
        invalid = self.plan("--expect-offset-ms", "0")
        self.assertEqual(invalid.returncode, 2)
        self.assertIn("requires --verify-output", invalid.stderr)

    def test_full_timeline_rejects_retimed_content_with_matching_hashes(self):
        recovered = self.cli()
        self.assertEqual(recovered.returncode, 0, recovered.stderr)

        def check(path, *flags):
            return subprocess.run([sys.executable, str(SCRIPT), "--verify-output", str(path),
                                   "--video", str(self.video), "--audio", str(self.audio),
                                   "--expect-offset-ms", "200", *flags],
                                  capture_output=True, text=True, timeout=20)

        verified = check(self.target, "--verify-timeline")
        self.assertEqual(verified.returncode, 0, verified.stderr)
        report = json.loads(verified.stdout)["timeline_check"]
        self.assertEqual(report["decoded_video_frames"], 16)
        self.assertGreater(report["decoded_audio_frames"], 1)
        self.assertLessEqual(report["max_audio_clock_error_ms"], 1)
        self.assertEqual(report["max_video_cadence_error_ms"], 0)
        wrong_mode = self.plan("--verify-timeline")
        self.assertEqual(wrong_mode.returncode, 2)
        self.assertIn("--verify-timeline requires --verify-output", wrong_mode.stderr)

        alterations = {
            "video": (["-c", "copy", "-bsf:v",
                       "setts=pts=PTS+if(gte(PTS\\,0.4/TB)\\,0.08/TB\\,0):"
                       "dts=DTS+if(gte(DTS\\,0.4/TB)\\,0.08/TB\\,0)"],
                      "decoded video timeline differs"),
            "audio": (["-c:v", "copy", "-c:a", "pcm_s16le",
                       "-af", "asetpts=PTS+if(gte(T,0.4),0.08/TB,0)".replace(",", r"\,")],
                      "decoded audio timeline is discontinuous"),
        }
        for name, (options, expected_error) in alterations.items():
            with self.subTest(name=name):
                shifted = self.root / f"shifted-{name}.mkv"
                subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(self.target),
                                *options, str(shifted)], check=True, timeout=15)
                matching_content_and_start = check(shifted)
                self.assertEqual(matching_content_and_start.returncode, 0, matching_content_and_start.stderr)
                failed = check(shifted, "--verify-timeline")
                self.assertEqual(failed.returncode, 2)
                self.assertIn(expected_error, failed.stderr)

    def test_explicit_audio_prefix_omits_tail_from_output_only(self):
        originals = {path: path.read_bytes() for path in (self.video, self.audio)}
        for value in ("0", "-1", "501", "1.5"):
            rejected = self.cli("--audio-prefix-ms", value)
            self.assertEqual(rejected.returncode, 2, rejected.stderr)
            self.assertFalse(self.target.exists())
            self.assertFalse(list(self.root.glob(".streamable-recovery-*")))
        invalid_mode = self.plan("--audio-prefix-ms", "225")
        self.assertEqual(invalid_mode.returncode, 2)
        self.assertIn("--audio-prefix-ms", invalid_mode.stderr)

        result = self.cli("--audio-prefix-ms", "225")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["pcm_frames"], 10800)
        self.assertEqual(report["source_pcm_frames"], 24000)
        self.assertEqual(report["discarded_pcm_tail_frames"], 13200)
        self.assertEqual(report["audio_prefix_ms"], 225)

        match = [sys.executable, str(SCRIPT), "--verify-output", str(self.target),
                 "--video", str(self.video), "--audio", str(self.audio),
                 "--expect-offset-ms", "200", "--verify-timeline"]
        for flags in ([], ["--audio-prefix-ms", "226"]):
            failed = subprocess.run(match + flags, capture_output=True, text=True, timeout=20)
            self.assertEqual(failed.returncode, 2, failed.stderr)
            self.assertIn("recovered PCM samples differ", failed.stderr)
        verified = subprocess.run(match + ["--audio-prefix-ms", "225"], capture_output=True,
                                  text=True, timeout=20)
        self.assertEqual(verified.returncode, 0, verified.stderr)
        report = json.loads(verified.stdout)
        self.assertEqual(report["pcm_sha256"], hashlib.sha256(self.pcm[:10800 * 4]).hexdigest())
        self.assertEqual(report["timeline_check"]["decoded_video_frames"], 16)
        self.assertEqual(report["start_offset_check"]["audio_minus_video_ms"], 200)
        self.assertEqual({path: path.read_bytes() for path in originals}, originals)

    def test_explicit_recovery_preserves_two_separate_pcm_tracks_and_offsets(self):
        mic = self.root / "fixture-mic.wav"
        samples = b"".join(struct.pack("<hh", n, -n) for n in range(12000))
        mic.write_bytes(MODULE._WAV.pack(*self.header) + samples)
        originals = {path: path.read_bytes() for path in (self.video, self.audio, mic)}
        for options in (("--mic-audio", str(mic)), ("--mic-offset-ms", "0"),
                        ("--mic-audio", str(self.audio), "--mic-offset-ms", "0"),
                        ("--mic-audio", str(mic), "--mic-offset-ms", "nan")):
            rejected = self.cli(*options)
            self.assertEqual(rejected.returncode, 2, rejected.stderr)
            self.assertFalse(self.target.exists())
            self.assertFalse(list(self.root.glob(".streamable-recovery-*")))
        inspected = self.plan("--mic-audio", str(mic), "--mic-offset-ms", "0")
        self.assertEqual(inspected.returncode, 2)
        mic.write_bytes(b"RIFF")
        rejected = self.cli("--mic-audio", str(mic), "--mic-offset-ms", "-100")
        self.assertEqual(rejected.returncode, 2)
        self.assertFalse(self.target.exists())
        mic.write_bytes(originals[mic])

        result = self.cli("--mic-audio", str(mic), "--mic-offset-ms", "-100")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["pcm_frames"], 24000)
        self.assertEqual(data["microphone_audio"]["pcm_frames"], 12000)
        self.assertEqual(data["microphone_audio"]["audio_offset_ms"], -100)
        self.assertIn("all three tracks", data["verification"])
        probe = json.loads(subprocess.check_output([
            "ffprobe", "-v", "error", "-show_entries",
            "stream=codec_type,start_time:stream_tags=title", "-of", "json", str(self.target),
        ], timeout=15))
        video, program, microphone = probe["streams"]
        self.assertEqual([s["codec_type"] for s in probe["streams"]], ["video", "audio", "audio"])
        self.assertEqual([s["tags"]["title"] for s in (program, microphone)], ["Program", "Microphone"])
        origin = float(video["start_time"])
        self.assertAlmostEqual(float(program["start_time"]) - origin, .2, places=3)
        self.assertAlmostEqual(float(microphone["start_time"]) - origin, -.1, places=3)
        for track, expected in enumerate((self.pcm, samples)):
            decoded = subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", "-xerror",
                                               "-i", str(self.target), "-map", f"0:a:{track}",
                                               "-f", "s16le", "-"], timeout=15)
            self.assertEqual(decoded, expected)
        self.assertEqual({path: path.read_bytes() for path in originals}, originals)

    def test_dual_read_only_verification_rejects_mic_payload_timing_and_late_clock_gap(self):
        mic = self.root / "microphone.wav"
        pcm = b"".join(struct.pack("<hh", i, -i) for i in range(16000))
        mic.write_bytes(MODULE._WAV.pack(*self.header) + pcm)
        result = self.cli("--mic-audio", str(mic), "--mic-offset-ms", "-100")
        self.assertEqual(result.returncode, 0, result.stderr)
        sources = {p: p.read_bytes() for p in (self.video, self.audio, mic, self.target)}

        def verify(path, *flags):
            return subprocess.run([sys.executable, str(SCRIPT), "--verify-output", str(path),
                                   "--video", str(self.video), "--audio", str(self.audio), *flags],
                                  capture_output=True, text=True, timeout=20)

        dual = ["--expect-offset-ms", "200", "--mic-audio", str(mic), "--mic-offset-ms", "-100"]
        result = verify(self.target, *dual)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["pcm_sha256"], hashlib.sha256(self.pcm).hexdigest())
        self.assertEqual(report["timeline_check"]["decoded_video_frames"], 16)
        self.assertEqual(report["start_offset_check"]["audio_minus_video_ms"], 200)
        microphone = report["microphone_audio"]
        self.assertEqual(microphone["pcm_frames"], 16000)
        self.assertEqual(microphone["pcm_sha256"], hashlib.sha256(pcm).hexdigest())
        self.assertEqual(microphone["start_offset_check"]["audio_minus_video_ms"], -100)
        self.assertLessEqual(microphone["timeline_check"]["max_audio_clock_error_ms"], 1)
        self.assertEqual({p: p.read_bytes() for p in sources}, sources)

        rejected = verify(self.target)
        self.assertEqual(rejected.returncode, 2)
        self.assertIn("exactly one video and one audio", rejected.stderr)
        rejected = verify(self.target, *dual[2:])
        self.assertEqual(rejected.returncode, 2)
        self.assertIn("requires --expect-offset-ms", rejected.stderr)
        rejected = verify(self.target, *dual[:-1], "100")
        self.assertEqual(rejected.returncode, 2)
        self.assertIn("decoded microphone start offset", rejected.stderr)
        mic.write_bytes(MODULE._WAV.pack(*self.header) + bytes(len(pcm)))
        rejected = verify(self.target, *dual)
        self.assertEqual(rejected.returncode, 2)
        self.assertIn("microphone PCM samples differ", rejected.stderr)
        mic.write_bytes(sources[mic])

        shifted = self.root / "mic-timeline-shift.mkv"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(self.target),
                        "-map", "0", "-c", "copy", "-c:a:1", "pcm_s16le", "-filter:a:1",
                        "asetpts=PTS+if(gte(T,0.12),0.08/TB,0)".replace(",", r"\,"), str(shifted)],
                       check=True, timeout=15)
        decoded = subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", "-xerror",
                                           "-i", str(shifted), "-map", "0:a:1", "-f", "s16le", "-"], timeout=15)
        self.assertEqual(decoded, pcm, "the negative changes timing only")
        rejected = verify(shifted, *dual)
        self.assertEqual(rejected.returncode, 2)
        self.assertIn("decoded microphone timeline is discontinuous", rejected.stderr)

    def test_selected_session_recovers_only_its_declared_siblings(self):
        stem = "stream-able-20261203-180455-2"
        self.video = self.video.rename(self.root / (stem + "-video.mp4"))
        self.audio = self.audio.rename(self.root / (stem + "-audio.wav"))
        manifest = self.root / (stem + ".recovery.json")
        correct = b'{"version":1,"video_extension":"mp4","microphone":false}'
        cmd = [sys.executable, str(SCRIPT), "--session", str(manifest),
               "--audio-offset-ms", "0", "-o", str(self.target)]
        for invalid in (b'{', correct[:-1] + b',"video":"../outside"}',
                        b'{"version":1,"version":1,"video_extension":"mp4","microphone":false}',
                        b'{"version":true,"video_extension":"mp4","microphone":false}',
                        b'{"version":1,"video_extension":"../mp4","microphone":false}',
                        correct + b" " * 4096):
            manifest.write_bytes(invalid)
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertFalse(self.target.exists())
        manifest.write_bytes(correct)
        collision = self.root / (stem + ".mp4")
        collision.symlink_to("missing")
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 2)
        self.assertIn("already has a combined filename", result.stderr)
        collision.unlink()
        for extra in (["--mic-offset-ms", "0"], ["--audio", str(self.audio)]):
            result = subprocess.run(cmd + extra, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 2)
            self.assertFalse(self.target.exists())
        other = self.audio.rename(self.root / "other.wav")
        self.audio.symlink_to(other)
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 2)
        self.assertIn("expected a regular local file", result.stderr)
        self.audio.unlink()
        other.rename(self.audio)
        original = {p: p.read_bytes() for p in (manifest, self.video, self.audio)}
        result = subprocess.run(cmd + ["--verify-before-publish"], capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["session"], str(manifest))
        self.assertEqual(report["full_verification"]["timeline_check"]["decoded_video_frames"], 16)
        self.assertEqual({p: p.read_bytes() for p in original}, original)
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 2)
        self.assertIn("existing files are never overwritten", result.stderr)

    def test_inspects_both_sidecars_from_the_selected_session_without_writing(self):
        stem = "stream-able-20261203-180455"
        video = self.video.rename(self.root / (stem + "-video.mp4"))
        audio = self.audio.rename(self.root / (stem + "-audio.wav"))
        mic = self.root / (stem + "-mic.wav")
        mic.write_bytes(MODULE._WAV.pack(*self.header) + self.pcm[:8000 * 4])
        descriptor = self.root / (stem + ".recovery.json")
        descriptor.write_text('{"version":1,"video_extension":"mp4","microphone":true}')
        command = [sys.executable, str(SCRIPT), "--inspect", "--session", str(descriptor)]

        def inspect(*extra):
            return subprocess.run(command + list(extra), capture_output=True, text=True, timeout=10)

        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (video, audio, mic, descriptor)}
        result = inspect()
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["session"], str(descriptor))
        self.assertEqual(report["video"]["sampled_frames_decoded"], 16)
        self.assertEqual(report["sidecar"]["pcm_frames"], 24000)
        self.assertEqual(report["microphone_sidecar"]["pcm_frames"], 8000)
        self.assertIsNone(report["original_audio_offset_ms"])
        self.assertIsNone(report["original_microphone_offset_ms"])
        for args in (("-o", str(self.target)), ("--mic-offset-ms", "0"), ("--audio-prefix-ms", "10"),
                     ("--verify-before-publish",), ("--audio", str(audio))):
            refused = inspect(*args)
            self.assertEqual(refused.returncode, 2)
            self.assertFalse(refused.stdout)
        self.assertEqual(set(self.root.iterdir()), set(before))
        self.assertEqual({p: (p.read_bytes(), p.stat().st_mtime_ns) for p in before}, before)

        mic.write_bytes(b"broken")
        result = inspect()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("microphone WAV", result.stderr)
        self.assertFalse(result.stdout)

    def test_session_verification_uses_the_declared_tracks_and_explicit_offsets(self):
        stem = "stream-able-20261203-180456"
        video = self.root / (stem + "-video.mkv")
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(self.video),
                        "-map", "0:v:0", "-c:v", "copy", str(video)], check=True, timeout=10)
        audio = self.audio.rename(self.root / (stem + "-audio.wav"))
        mic = self.root / (stem + "-mic.wav")
        mic.write_bytes(MODULE._WAV.pack(*self.header) + self.pcm[:12_000 * 4])
        descriptor = self.root / (stem + ".recovery.json")
        descriptor.write_text('{"version":1,"video_extension":"mkv","microphone":true}')
        combined = self.root / (stem + ".mkv")
        command = [sys.executable, str(SCRIPT), "--session", str(descriptor)]
        recover = subprocess.run(command + ["--audio-offset-ms", "200", "--mic-offset-ms", "-100",
                                            "-o", str(combined)], capture_output=True, text=True, timeout=10)
        self.assertEqual(recover.returncode, 0, recover.stderr)
        snapshot = {path: path.read_bytes() for path in (combined, descriptor, video, audio, mic)}
        verify = command + ["--verify-output", str(combined), "--mic-offset-ms", "-100"]
        result = subprocess.run(verify + ["--expect-offset-ms", "200", "--verify-timeline"],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["session"], str(descriptor))
        self.assertEqual(report["pcm_frames"], 24_000)
        self.assertEqual(report["microphone_audio"]["pcm_frames"], 12_000)
        self.assertEqual(report["timeline_check"]["decoded_video_frames"], 16)
        self.assertEqual({path: path.read_bytes() for path in snapshot}, snapshot)

        result = subprocess.run(verify + ["--expect-offset-ms", "0"], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 2)
        self.assertIn("differs from expected", result.stderr)
        other = self.root / "another.mkv"
        other.write_bytes(snapshot[combined])
        result = subprocess.run(command + ["--verify-output", str(other), "--expect-offset-ms", "200",
                                           "--mic-offset-ms", "-100"], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 2)
        self.assertIn("already has a combined filename", result.stderr)

    def test_read_only_inspection_measures_video_and_crash_header(self):
        files = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in self.root.iterdir()}
        result = self.plan()
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["mode"], "inspect")
        self.assertEqual(report["video"]["codec"], "h264")
        self.assertEqual([report["video"]["width"], report["video"]["height"]], [160, 96])
        self.assertEqual(report["video"]["sampled_frames_decoded"], 16)
        self.assertEqual(report["sidecar"]["pcm_frames"], 24000)
        self.assertEqual(report["sidecar"]["payload_duration_seconds"], 0.5)
        self.assertEqual(report["sidecar"]["discarded_incomplete_sample_bytes"], 2)
        self.assertTrue(report["sidecar"]["wav_header_unfinalized"])
        self.assertIsNone(report["original_audio_offset_ms"])
        self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns)
                          for path in self.root.iterdir()}, files)

    def test_inspection_rejects_writes_even_with_a_valid_pair(self):
        for flags in [("-o", str(self.target)), ("--audio-offset-ms", "0")]:
            result = self.plan(*flags)
            self.assertEqual(result.returncode, 2)
            self.assertIn("does not take --output or --audio-offset-ms", result.stderr)
            self.assertFalse(result.stdout)
            self.assertFalse(self.target.exists())
        result = self.plan("--verify-before-publish")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--verify-before-publish requires recovery", result.stderr)
        self.assertFalse(self.target.exists())

    def test_inspection_fails_closed_on_invalid_pair(self):
        self.video.write_bytes(self.video.read_bytes()[:48])
        result = self.plan()
        self.assertEqual(result.returncode, 2)
        self.assertIn("missing its index", result.stderr)
        self.assertFalse(result.stdout)
        self.audio.write_bytes(b"RIFF")
        result = self.plan()
        self.assertEqual(result.returncode, 2)
        self.assertIn("WAV is too short", result.stderr)
        self.assertFalse(result.stdout)
        self.assertEqual({p.name for p in self.root.iterdir()}, {self.audio.name, self.video.name})

    def test_unfinalized_wav_is_recovered_and_offset_applied(self):
        originals = {file: hashlib.sha256(file.read_bytes()).hexdigest() for file in (self.audio, self.video)}
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        status = json.loads(result.stdout)
        self.assertTrue(status["wav_header_unfinalized"])
        self.assertEqual(status["discarded_incomplete_sample_bytes"], 2)
        self.assertEqual(status["pcm_frames"], 24000)
        for file, hash_value in originals.items():
            self.assertEqual(hashlib.sha256(file.read_bytes()).hexdigest(), hash_value)
        probe = json.loads(subprocess.check_output(
            ["ffprobe", "-v", "error", "-count_frames", "-show_entries", "stream=codec_type,start_time,nb_read_frames",
             "-of", "json", str(self.target)], timeout=10))
        video, audio = probe["streams"]
        self.assertEqual(video["nb_read_frames"], "16")
        self.assertAlmostEqual(float(audio["start_time"]) - float(video["start_time"]), 0.200, places=3)
        decoded = subprocess.check_output(
            ["ffmpeg", "-nostdin", "-v", "error", "-i", str(self.target), "-map", "0:a:0", "-f", "s16le", "-"], timeout=10)
        self.assertEqual(decoded, self.pcm)

    def test_negative_offset_means_audio_leads_video(self):
        result = self.cli("--audio-offset-ms", "-150")
        self.assertEqual(result.returncode, 0, result.stderr)
        probe = json.loads(subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,start_time",
             "-of", "json", str(self.target)], timeout=10))
        video, audio = probe["streams"]
        self.assertAlmostEqual(float(audio["start_time"]) - float(video["start_time"]), -0.150, places=3)

    def test_normal_wav_is_accepted_and_mismatched_counts_fail_closed(self):
        header = list(self.header)
        header[1], header[-1] = len(self.pcm) + 36, len(self.pcm)
        data = MODULE._WAV.pack(*header) + self.pcm
        self.audio.write_bytes(data)
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(json.loads(result.stdout)["wav_header_unfinalized"])
        self.target.unlink()
        self.audio.write_bytes(data[:-4])
        failed = self.cli()
        self.assertEqual(failed.returncode, 2, failed.stdout)
        self.assertIn("header and source size disagree", failed.stderr)
        self.assertFalse(self.target.exists())

    def test_unindexed_mp4_never_publishes_a_file(self):
        self.video.write_bytes(self.video.read_bytes()[:48])
        result = self.cli()
        self.assertEqual(result.returncode, 2)
        self.assertIn("missing its index", result.stderr)
        self.assertFalse(self.target.exists())
        self.assertFalse(list(self.root.glob(".streamable-recovery-*")))

    def test_never_overwrites_even_if_another_process_wins_the_publish_race(self):
        self.target.symlink_to("missing.mkv")
        self.assertEqual(self.cli().returncode, 2)
        self.assertTrue(self.target.is_symlink())
        self.target.unlink()
        link = os.link
        def competitor(src, target, **kwargs):
            target.write_bytes(b"another recording")
            link(src, target, **kwargs)
        for strict in (False, True):
            with self.subTest(verify_before_publish=strict):
                with patch.object(MODULE.os, "link", competitor):
                    with self.assertRaisesRegex(ValueError, "during recovery"):
                        MODULE.recover(self.video, self.audio, self.target, 0, 10, verify_before_publish=strict)
                self.assertEqual(self.target.read_bytes(), b"another recording")
                self.assertFalse(list(self.root.glob(".streamable-recovery-*")))
                self.target.unlink()


if __name__ == "__main__":
    unittest.main()
