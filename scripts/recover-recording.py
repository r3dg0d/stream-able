#!/usr/bin/env python3
"""Recover a Stream-able recording into a new MKV without modifying source files."""
from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import math
import os
import re
import selectors
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

_WAV = struct.Struct("<4sI4s4sIHHIIHH4sI")
_VIDEO_FORMATS = {".mp4": "mov", ".mov": "mov", ".mkv": "matroska", ".webm": "matroska"}


def local_file(value: Path) -> Path:
    path = value.absolute()
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"expected a regular local file: {path}")
    return path


def file_signature(path: Path) -> tuple[int, ...]:
    info = path.lstat()
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def pcm_info(source) -> tuple[dict, int]:
    """Inspect the fixed header and file length; do not read or copy audio samples."""
    header = source.read(_WAV.size)
    if len(header) != _WAV.size:
        raise ValueError("WAV is too short for a Stream-able header")
    riff, riff_size, wave, fmt, fmt_len, codec, ch, rate, byte_rate, align, bits, data, data_size = _WAV.unpack(header)
    if ((riff, wave, fmt, fmt_len, codec, ch, rate, byte_rate, align, bits, data)
            != (b"RIFF", b"WAVE", b"fmt ", 16, 1, 2, 48000, 192000, 4, 16, b"data")):
        raise ValueError("unsupported WAV: expected a Stream-able stereo PCM16 48 kHz sidecar")
    payload = os.fstat(source.fileno()).st_size - _WAV.size
    pending = riff_size == data_size == 0
    signed_max = 0x7fff_ffff
    legacy_capped = (payload + 36 > signed_max and payload % align == 0
                     and riff_size == signed_max and data_size == min(signed_max, payload))
    if not (pending or legacy_capped) and (riff_size != data_size + 36 or data_size != payload or data_size % align):
        raise ValueError("WAV header and source size disagree; refusing to guess")
    size = payload - payload % align
    if size <= 0:
        raise ValueError("WAV does not contain a complete audio sample")
    details = {"wav_header_unfinalized": pending, "pcm_frames": size // align,
               "discarded_incomplete_sample_bytes": payload - size}
    if legacy_capped:
        details["wav_header_legacy_capped"] = True
    return details, size


def pcm_prefix_info(source, prefix_ms: int | None) -> tuple[dict, int]:
    """Apply a user's optional exact prefix, measured on the source WAV clock."""
    details, length = pcm_info(source)
    if prefix_ms is None:
        return details, length
    chosen = prefix_ms * 48  # 48 stereo sample frames per millisecond at 48 kHz.
    original = details["pcm_frames"]
    if chosen <= 0 or chosen > original:
        raise ValueError(f"audio prefix must be positive and fit within {original} complete PCM frames")
    return {**details, "pcm_frames": chosen, "source_pcm_frames": original,
            "discarded_pcm_tail_frames": original - chosen, "audio_prefix_ms": prefix_ms}, chosen * 4


def recover_pcm(wav: Path, output: Path, prefix_ms: int | None = None) -> dict:
    """Copy complete PCM samples from Stream-able's fixed 44-byte WAV layout."""
    with wav.open("rb") as src:
        details, remaining = pcm_prefix_info(src, prefix_ms)
        with output.open("xb") as target:
            while remaining:
                block = src.read(min(remaining, 1024 * 1024))
                if not block:
                    raise ValueError("WAV changed while being read")
                target.write(block)
                remaining -= len(block)
    return details


def pcm_input(source: Path, copy: Path, prefix_ms: int | None, use_subfile: bool) -> tuple[dict, list[str]]:
    if use_subfile:
        with source.open("rb") as wav:
            details, length = pcm_prefix_info(wav, prefix_ms)
        # The validated local path follows the fixed numeric options. Limit the
        # demuxer to the selected complete PCM samples, excluding the header.
        url = f"subfile,,start,{_WAV.size},end,{_WAV.size + length},,:file:{source}"
        protocols = "file,subfile"
    else:
        details = recover_pcm(source, copy, prefix_ms)
        url = str(copy)
        protocols = "file"
    args = ["-protocol_whitelist", protocols, "-f", "s16le", "-ar", "48000", "-ac", "2", "-i", url]
    return details, args


def run(argv: list[str], timeout: int) -> str:
    result = subprocess.run(argv, capture_output=True, text=True, errors="replace",
                            timeout=timeout, check=False)
    if result.returncode or result.stderr.strip():
        raise ValueError(result.stderr.strip()[-1200:] or f"{Path(argv[0]).name} exited {result.returncode}")
    return result.stdout


@contextmanager
def probe_lines(argv: list[str], timeout: int):
    """Drain a frame probe without retaining its timeline or blocking past the deadline."""
    deadline = time.monotonic() + timeout

    def remaining():
        left = deadline - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired(argv[0], timeout)
        return left

    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE) as probe, selectors.DefaultSelector() as poll:
        def read_lines():
            pending = b""
            while poll.get_map():
                for key, _ in poll.select(remaining()):
                    chunk = os.read(key.fd, 4096)
                    if not chunk:
                        poll.unregister(key.fileobj)
                    elif key.fileobj is probe.stderr:
                        raise ValueError(chunk.decode("utf-8", errors="replace").strip()[-1200:] or "ffprobe reported an error")
                    else:
                        *lines, pending = (pending + chunk).split(b"\n")
                        for line in lines:
                            if len(line) > 4096:
                                raise ValueError("ffprobe returned an oversized frame record")
                            yield line
                        if len(pending) > 4096:
                            raise ValueError("ffprobe returned an oversized frame record")
            if probe.wait(timeout=remaining()):
                raise ValueError(f"ffprobe exited {probe.returncode}")
            if pending:
                raise ValueError("ffprobe ended with an incomplete frame record")

        try:
            poll.register(probe.stdout, selectors.EVENT_READ)
            poll.register(probe.stderr, selectors.EVENT_READ)
            yield read_lines()
        finally:
            if probe.poll() is None:
                probe.kill()
                probe.wait()


def decoded_frames(rows, track: str):
    """Parse selected compact ffprobe frame fields and enforce a monotonic clock."""
    previous = None
    audio = track.startswith("a:")
    for row in rows:
        if not row:
            continue
        section, *fields = row.split(b"|")
        if section != b"frame":
            raise ValueError(f"unexpected ffprobe record for {track}")
        values = dict(field.split(b"=", 1) for field in fields if b"=" in field)
        try:
            pts = float(values[b"pts_time"])
            samples = int(values[b"nb_samples"]) if audio else 0
        except (KeyError, ValueError):
            raise ValueError(f"missing decoded timestamp or sample count for {track}") from None
        if not math.isfinite(pts) or (audio and samples <= 0):
            raise ValueError(f"invalid decoded timestamp or sample count for {track}")
        if previous is not None and pts <= previous:
            raise ValueError(f"decoded {track} timestamps are not strictly increasing")
        previous = pts
        yield pts, samples
    if previous is None:
        raise ValueError(f"no timestamped decoded frames for {track}")


def video_format(video: Path) -> str:
    source_format = _VIDEO_FORMATS.get(video.suffix.lower())
    if source_format is None:
        raise ValueError("video input must be MP4, MOV, MKV or WebM")
    return source_format


def describe_sidecar(audio: Path) -> dict:
    with audio.open("rb") as source:
        pcm, _ = pcm_info(source)
    return {"path": str(audio), **pcm, "sample_rate_hz": 48000, "channels": 2,
            "format": "pcm_s16le", "payload_duration_seconds": pcm["pcm_frames"] / 48000}


def inspect(video: Path, audio: Path, timeout: int, *, mic_audio: Path | None = None) -> dict:
    """Plan only: validate the selected WAV headers and a bounded video decode."""
    if not 1 <= timeout <= 3600:
        raise ValueError("timeout must be between 1 and 3600 seconds")
    video, audio = local_file(video), local_file(audio)
    source_format = video_format(video)
    sidecar = describe_sidecar(audio)
    microphone = {}
    if mic_audio is not None:
        mic_audio = local_file(mic_audio)
        if mic_audio.samefile(audio):
            raise ValueError("program and microphone must be different WAV files")
        try:
            mic_sidecar = describe_sidecar(mic_audio)
        except (OSError, ValueError) as exc:
            raise ValueError(f"could not inspect microphone WAV: {exc}") from exc
        microphone = {"microphone_sidecar": mic_sidecar, "original_microphone_offset_ms": None}
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise ValueError("ffprobe must be on PATH")
    try:
        media = json.loads(run([
            ffprobe, "-v", "error", "-protocol_whitelist", "file",
            "-f", source_format, "-count_frames", "-read_intervals", "%+#240",
            "-show_entries", "stream=codec_type,codec_name,width,height,avg_frame_rate,duration,nb_read_frames",
            "-of", "json", str(video),
        ], min(30, timeout)))
    except ValueError as exc:
        raise ValueError(f"could not inspect video; an MP4 missing its index is not recoverable here: {exc}") from exc
    streams = media.get("streams", [])
    pictures = [stream for stream in streams if stream.get("codec_type") == "video"]
    if len(pictures) != 1:
        raise ValueError("expected exactly one video stream")
    picture = pictures[0]
    frames = picture.get("nb_read_frames", "")
    if not str(frames).isdigit() or int(frames) <= 0:
        raise ValueError("no video frame decoded in the first 240 packets")
    embedded_audio = sum(stream.get("codec_type") == "audio" for stream in streams)
    return {
        "mode": "inspect",
        "video": {"path": str(video), "codec": picture.get("codec_name"),
                  "width": picture.get("width"), "height": picture.get("height"),
                  "average_frame_rate": picture.get("avg_frame_rate"),
                  "reported_duration_seconds": picture.get("duration"),
                  "sampled_frames_decoded": int(frames),
                  "embedded_audio_streams_not_used": embedded_audio},
        "sidecar": sidecar,
        "original_audio_offset_ms": None,
        **microphone,
        "limits": ["No output was created and source files were not modified.",
                   "Checks only a video sample and the WAV header/length; does not verify full integrity.",
                   "Cannot match sessions or infer sync. Confirm the filenames and choose an offset explicitly."],
    }


def recover(video: Path, audio: Path, output: Path, offset_ms: float, timeout: int,
            audio_prefix_ms: int | None = None, mic_audio: Path | None = None,
            mic_offset_ms: float | None = None, *, verify_before_publish: bool = False) -> dict:
    if (mic_audio is None) != (mic_offset_ms is None):
        raise ValueError("microphone recovery requires both its WAV and its own offset")
    if mic_offset_ms is not None and (not math.isfinite(mic_offset_ms) or abs(mic_offset_ms) > 10_000):
        raise ValueError("use a finite microphone offset within ±10000 ms")
    if not math.isfinite(offset_ms) or abs(offset_ms) > 10_000 or not 1 <= timeout <= 3600:
        raise ValueError("use a finite offset within ±10000 ms and a timeout of 1–3600 seconds")
    video, audio = local_file(video), local_file(audio)
    if mic_audio is not None:
        mic_audio = local_file(mic_audio)
        if mic_audio.samefile(audio):
            raise ValueError("program and microphone must be different WAV files")
    source_files = (video, audio) if mic_audio is None else (video, audio, mic_audio)
    source_signatures = [file_signature(path) for path in source_files]
    source_format = video_format(video)
    output = output.absolute()
    if output.suffix.lower() != ".mkv" or os.path.lexists(output):
        raise ValueError("choose a new .mkv output path; existing files are never overwritten")
    if not output.parent.is_dir():
        raise ValueError("the output directory must already exist")
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise ValueError("FFmpeg and ffprobe must be on PATH")
    with tempfile.TemporaryDirectory(prefix=".streamable-recovery-", dir=output.parent) as temp:
        stage = Path(temp)
        mux = stage / "recovered.mkv"
        protocols = run([ffmpeg, "-hide_banner", "-protocols"], min(5, timeout))
        use_subfile = any(line.strip() == "subfile" for line in protocols.partition("Output:")[0].splitlines())
        details, inputs = pcm_input(audio, stage / "audio.pcm", audio_prefix_ms, use_subfile)
        microphone_details = None
        tracks = ["-map", "0:v:0", "-map", "1:a:0",
                  "-filter:a:0", f"asetpts=PTS-STARTPTS+({offset_ms / 1000:.6f})/TB"]
        if mic_audio is not None:
            microphone_details, mic_args = pcm_input(mic_audio, stage / "microphone.pcm", None, use_subfile)
            microphone_details["audio_offset_ms"] = mic_offset_ms
            inputs += mic_args
            tracks += ["-map", "2:a:0",
                       "-filter:a:1", f"asetpts=PTS-STARTPTS+({mic_offset_ms / 1000:.6f})/TB",
                       "-metadata:s:a:0", "title=Program", "-metadata:s:a:1", "title=Microphone"]
        mov_flags = ["-enable_drefs", "0", "-use_absolute_path", "0"] if source_format == "mov" else []
        try:
            run([ffmpeg, "-nostdin", "-v", "error", "-xerror", "-n",
                 "-protocol_whitelist", "file", "-f", source_format, *mov_flags, "-i", str(video),
                 *inputs, "-map_metadata", "-1", "-map_chapters", "-1", *tracks,
                 "-c:v", "copy", "-c:a", "pcm_s16le", str(mux)], timeout)
        except ValueError as exc:
            raise ValueError(f"could not remux input; an MP4 missing its index is not recoverable here: {exc}") from exc
        full_verification = {}
        if verify_before_publish:
            verified = verify_output(video, audio, mux, timeout, expected_offset_ms=offset_ms,
                                     verify_timeline=True, audio_prefix_ms=audio_prefix_ms,
                                     mic_audio=mic_audio, mic_offset_ms=mic_offset_ms)
            verification = verified["verified"]
            full_verification = {"full_verification": {
                key: value for key, value in verified.items() if key not in {"mode", "recovered"}
            }}
        else:
            probe = json.loads(run([ffprobe, "-v", "error", "-protocol_whitelist", "file",
                                    "-f", "matroska", "-count_frames", "-read_intervals", "%+#240",
                                    "-show_entries", "stream=codec_type,nb_read_frames",
                                    "-of", "json", str(mux)], min(30, timeout)))
            decoded = sorted(stream["codec_type"] for stream in probe.get("streams", [])
                             if str(stream.get("nb_read_frames", "")).isdigit() and int(stream["nb_read_frames"]) > 0)
            expected = ["audio", "audio", "video"] if mic_audio is not None else ["audio", "video"]
            if decoded != expected:
                raise ValueError("could not decode all selected tracks from the first 240 packets of the recovered clip")
            verification = f"decoded {'all three' if mic_audio is not None else 'both'} tracks in first 240 packets"
        if [file_signature(path) for path in source_files] != source_signatures:
            raise ValueError("a source changed during recovery; stop the recorder and retry")
        try:
            os.link(mux, output, follow_symlinks=False)
        except FileExistsError as exc:
            raise ValueError("output appeared during recovery; refusing to overwrite it") from exc
    return {**details, **({"microphone_audio": microphone_details} if microphone_details is not None else {}),
            "output": str(output), "audio_offset_ms": offset_ms, "verification": verification, **full_verification}


def verify_output(video: Path, audio: Path, recovered: Path, timeout: int,
                  expected_offset_ms: float | None = None, verify_timeline: bool = False,
                  audio_prefix_ms: int | None = None, mic_audio: Path | None = None,
                  mic_offset_ms: float | None = None) -> dict:
    """Compare full decoded video and original complete PCM samples read-only."""
    if not 1 <= timeout <= 3600:
        raise ValueError("timeout must be between 1 and 3600 seconds")
    if expected_offset_ms is not None and (
        not math.isfinite(expected_offset_ms) or abs(expected_offset_ms) > 10_000
    ):
        raise ValueError("expected offset must be finite and within ±10000 ms")
    video, audio, recovered = map(local_file, (video, audio, recovered))
    if (mic_audio is None) != (mic_offset_ms is None):
        raise ValueError("microphone verification requires both its WAV and its expected offset")
    if mic_audio is not None:
        if expected_offset_ms is None:
            raise ValueError("dual-track verification requires --expect-offset-ms for program audio")
        if not math.isfinite(mic_offset_ms) or abs(mic_offset_ms) > 10_000:
            raise ValueError("expected microphone offset must be finite and within ±10000 ms")
        mic_audio = local_file(mic_audio)
        if mic_audio.samefile(audio):
            raise ValueError("program and microphone must be different WAV files")
        verify_timeline = True
    if recovered.suffix.lower() != ".mkv":
        raise ValueError("expected a recovered .mkv")
    checked_files = (video, audio, recovered) if mic_audio is None else (video, audio, recovered, mic_audio)
    checked_signatures = [file_signature(path) for path in checked_files]
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise ValueError("FFmpeg and ffprobe must be on PATH")

    def input_args(path: Path, kind: str) -> list[str]:
        # Never allow an input MOV to dereference external media.
        flags = ["-enable_drefs", "0", "-use_absolute_path", "0"] if kind == "mov" else []
        return ["-protocol_whitelist", "file", "-f", kind, *flags, "-i", str(path)]

    def decoded_hashes(path: Path, kind: str, audio_count: int) -> list[str]:
        tracks = ["-map", "0:v:0", "-c:v", "rawvideo", "-threads:v", "1", "-fps_mode", "passthrough"]
        for index in range(audio_count):
            tracks += ["-map", f"0:a:{index}"]
        if audio_count:
            tracks += ["-c:a", "pcm_s16le"]
        text = run([ffmpeg, "-nostdin", "-v", "error", "-xerror", *input_args(path, kind),
                    *tracks, "-f", "streamhash", "-hash", "sha256", "-"], timeout)
        expected_types = ["v"] + ["a"] * audio_count
        lines = text.splitlines()
        if len(lines) != len(expected_types):
            raise ValueError("could not obtain a decoded hash for each selected track")
        hashes = []
        for index, (line, media_type) in enumerate(zip(lines, expected_types)):
            match = re.fullmatch(rf"{index},{media_type},SHA256=([0-9a-f]{{64}})", line)
            if not match or match[1] == hashlib.sha256(b"").hexdigest():
                raise ValueError("could not hash a nonempty decoded track")
            hashes.append(match[1])
        return hashes

    source_format = video_format(video)
    picture_fields = ("width", "height", "pix_fmt")
    source_info = json.loads(run([ffprobe, "-v", "error", *input_args(video, source_format),
                                  "-select_streams", "v:0", "-show_entries",
                                  "stream=width,height,pix_fmt", "-of", "json"], min(timeout, 30)))
    pictures = source_info.get("streams", [])
    info = json.loads(run([ffprobe, "-v", "error", *input_args(recovered, "matroska"),
                           "-show_entries", "stream=codec_type,codec_name,sample_rate,channels,width,height,pix_fmt",
                           "-of", "json"], min(timeout, 30)))
    streams = info.get("streams", [])
    video_tracks = [stream for stream in streams if stream.get("codec_type") == "video"]
    audio_tracks = [stream for stream in streams if stream.get("codec_type") == "audio"]
    count = 2 if mic_audio is not None else 1
    if len(video_tracks) != 1 or len(audio_tracks) != count or len(streams) != 1 + count:
        expected = "two audio tracks" if count == 2 else "one audio track"
        raise ValueError(f"expected a recovered file with exactly one video and {expected}")
    if len(pictures) != 1 or any(field not in pictures[0] or pictures[0][field] != video_tracks[0].get(field)
                                 for field in picture_fields):
        raise ValueError("recovered video geometry or pixel format differs from the original video")
    for wave in audio_tracks:
        if (wave.get("codec_name"), wave.get("sample_rate"), wave.get("channels")) != ("pcm_s16le", "48000", 2):
            raise ValueError("expected stereo 48 kHz PCM16 audio in the recovered file")

    def first_decoded_pts(selector: str) -> float:
        probe = json.loads(run([
            ffprobe, "-v", "error", *input_args(recovered, "matroska"),
            "-select_streams", selector, "-read_intervals", "%+#32",
            "-show_frames", "-show_entries", "frame=pts_time", "-of", "json",
        ], min(timeout, 30)))
        try:
            first = float(probe.get("frames", [])[0]["pts_time"])
        except (IndexError, KeyError, TypeError, ValueError):
            raise ValueError(f"could not read the first decoded {selector} frame timestamp") from None
        if not math.isfinite(first):
            raise ValueError(f"first decoded {selector} frame timestamp is not finite")
        return first

    def offset_check(label: str, selector: str, origin: float, expected: float) -> dict:
        start = first_decoded_pts(selector)
        actual = round((start - origin) * 1000, 6)
        tolerance = 2.0  # Allow rounding in the recovered MKV's millisecond timebase.
        if abs(actual - expected) > tolerance:
            raise ValueError(f"decoded {label} start offset {actual:+.3f} ms differs from "
                             f"expected {expected:+.3f} ms (tolerance ±{tolerance:g} ms)")
        return {"first_decoded_video_pts_seconds": origin, "first_decoded_audio_pts_seconds": start,
                "audio_minus_video_ms": actual, "expected_offset_ms": expected, "tolerance_ms": tolerance}

    timing = microphone_timing = None
    if expected_offset_ms is not None:
        video_start = first_decoded_pts("v:0")
        timing = offset_check("audio", "a:0", video_start, expected_offset_ms)
        if mic_audio is not None:
            microphone_timing = offset_check("microphone", "a:1", video_start, mic_offset_ms)

    def wav_hash(path: Path, prefix: int | None) -> tuple[dict, str]:
        pcm = hashlib.sha256()
        with path.open("rb") as source:
            details, length = pcm_prefix_info(source, prefix)
            while length:
                block = source.read(min(length, 1024 * 1024))
                if not block:
                    raise ValueError("WAV changed while being read")
                pcm.update(block)
                length -= len(block)
        return details, pcm.hexdigest()

    details, pcm_hash = wav_hash(audio, audio_prefix_ms)
    original_video, = decoded_hashes(video, source_format, 0)
    recovered_video, recovered_audio, *mic_hashes = decoded_hashes(recovered, "matroska", count)
    if original_video != recovered_video:
        raise ValueError("recovered decoded video differs from the original video")
    if pcm_hash != recovered_audio:
        raise ValueError("recovered PCM samples differ from the original WAV payload")
    microphone = None
    if mic_audio is not None:
        mic_details, mic_hash = wav_hash(mic_audio, None)
        if mic_hashes != [mic_hash]:
            raise ValueError("recovered microphone PCM samples differ from the original microphone WAV payload")
        microphone = {"pcm_sha256": mic_hash, "pcm_frames": mic_details["pcm_frames"],
                      "start_offset_check": microphone_timing}
    timeline = None
    if verify_timeline:
        tolerance_ms = 2.0

        def timeline_probe(path: Path, kind: str, selector: str):
            return probe_lines([
                ffprobe, "-v", "error", *input_args(path, kind),
                "-select_streams", selector, "-show_frames",
                "-show_entries", "frame=pts_time,nb_samples:frame_side_data=",
                "-of", "compact",
            ], timeout)

        peak_video = 0.0
        with (timeline_probe(video, source_format, "v:0") as source_rows,
              timeline_probe(recovered, "matroska", "v:0") as recovered_rows):
            pictures = itertools.zip_longest(decoded_frames(source_rows, "v:0"), decoded_frames(recovered_rows, "v:0"))
            for video_frames, (left, right) in enumerate(pictures, 1):
                if left is None or right is None:
                    raise ValueError("decoded video timeline frame count differs from the source")
                if video_frames == 1:
                    video_origin, recovered_origin = left[0], right[0]
                error_ms = abs(round(((right[0] - recovered_origin) - (left[0] - video_origin)) * 1000, 6))
                if error_ms > tolerance_ms:
                    raise ValueError(f"decoded video timeline differs at frame {video_frames} by {error_ms:.3f} ms")
                peak_video = max(peak_video, error_ms)

        def audio_clock(selector: str, label: str, sample_count: int) -> tuple[int, float]:
            peak_audio = 0.0
            samples_so_far = 0
            with timeline_probe(recovered, "matroska", selector) as rows:
                for index, (pts, samples) in enumerate(decoded_frames(rows, selector), 1):
                    if index == 1:
                        audio_origin = pts
                    error_ms = abs(round(((pts - audio_origin) - samples_so_far / 48000) * 1000, 6))
                    if error_ms > tolerance_ms:
                        raise ValueError(f"decoded {label} timeline is discontinuous at frame {index} by {error_ms:.3f} ms")
                    peak_audio = max(peak_audio, error_ms)
                    samples_so_far += samples
            if samples_so_far != sample_count:
                raise ValueError(f"decoded {label} timeline sample count differs from the source")
            return index, peak_audio

        frame_count, peak_audio = audio_clock("a:0", "audio", details["pcm_frames"])
        timeline = {"decoded_video_frames": video_frames, "decoded_audio_frames": frame_count,
                    "max_video_cadence_error_ms": peak_video, "max_audio_clock_error_ms": peak_audio,
                    "tolerance_ms": tolerance_ms}
        if microphone is not None:
            mic_frames, mic_peak = audio_clock("a:1", "microphone", microphone["pcm_frames"])
            microphone["timeline_check"] = {"decoded_audio_frames": mic_frames,
                                            "max_audio_clock_error_ms": mic_peak, "tolerance_ms": tolerance_ms}

    if [file_signature(path) for path in checked_files] != checked_signatures:
        raise ValueError("a file changed during verification; use stopped and stable inputs")
    verification = ("full decoded video and complete PCM samples match" if audio_prefix_ms is None
                    else "full decoded video and selected PCM prefix match")
    if microphone is not None:
        verification += "; separate microphone PCM and both timelines verified"
    return {
        "mode": "verify-output", "recovered": str(recovered),
        "verified": verification,
        "decoded_video_sha256": recovered_video, "pcm_sha256": recovered_audio,
        "pcm_frames": details["pcm_frames"],
        **({key: details[key] for key in ("source_pcm_frames", "discarded_pcm_tail_frames", "audio_prefix_ms")}
           if audio_prefix_ms is not None else {}),
        "start_offset_check": timing,
        "timeline_check": timeline,
        **({"microphone_audio": microphone} if microphone is not None else {}),
        "limits": ["Timestamp checks do not measure perceptual sync or the final video frame hold.",
                   "Cannot infer the original audio alignment or match recording sessions.",
                   "Use stopped recordings; files must not change during verification."],
    }


# Match RecordingFiles.reserve names, not arbitrary lookalike media.
_STEM = re.compile(r"(stream-able-[0-9]{8}-[0-9]{6}(?:-[0-9]+)?)(-video|-(?:audio|mic))?(\.[a-z0-9]+)")


_SESSION = re.compile(r"(stream-able-[0-9]{8}-[0-9]{6}(?:-[0-9]+)?)\.recovery\.json")


class CombinedRecordingPresent(ValueError):
    """The recorder has already reserved the combined output name."""


def session_files(value: Path, *, verification_target: Path | None = None) -> tuple[Path, Path, Path | None]:
    """Resolve a specifically selected, bounded recorder descriptor to sibling files."""
    descriptor = local_file(value)
    match = _SESSION.fullmatch(descriptor.name)
    if not match:
        raise ValueError("expected a recorder-named .recovery.json descriptor")

    def no_duplicate_keys(items):
        result = dict(items)
        if len(result) != len(items):
            raise ValueError("duplicate key in recovery descriptor")
        return result

    with descriptor.open("rb") as source:
        encoded = source.read(4097)
    if len(encoded) > 4096:
        raise ValueError("recovery descriptor exceeds 4096 bytes")
    try:
        session = json.loads(encoded, object_pairs_hook=no_duplicate_keys)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise ValueError("invalid or incomplete recovery descriptor") from error
    if (not isinstance(session, dict)
        or set(session) != {"version", "video_extension", "microphone"}
        or type(session["version"]) is not int or session["version"] != 1
        or not isinstance(session["video_extension"], str)
        or "." + session["video_extension"] not in _VIDEO_FORMATS
        or type(session["microphone"]) is not bool
    ):
        raise ValueError("unsupported recovery descriptor")
    stem = match[1]
    directory = descriptor.parent
    extension = session["video_extension"]
    combined = directory / f"{stem}.{extension}"
    if os.path.lexists(combined) and (
        verification_target is None or os.path.abspath(combined) != os.path.abspath(verification_target)
    ):
        raise CombinedRecordingPresent("the session already has a combined filename; review the sidecars manually")
    return (local_file(directory / f"{stem}-video.{extension}"),
            local_file(directory / f"{stem}-audio.wav"),
            local_file(directory / f"{stem}-mic.wav") if session["microphone"] else None)


def discover(directory: Path) -> dict:
    """List filename evidence only; never open media or enter subdirectories."""
    directory = directory.absolute()
    if not stat.S_ISDIR(directory.lstat().st_mode):
        raise ValueError("choose a real recordings directory, not a symlink")
    groups: dict[str, dict] = {}
    with os.scandir(directory) as entries:
        for entry in entries:
            match = _STEM.fullmatch(entry.name)
            if match is None:
                continue
            stem, suffix, ext = match.groups()
            if suffix in ("-audio", "-mic"):
                if ext != ".wav":
                    continue
                role = suffix[1:]
            elif ext in _VIDEO_FORMATS:
                role = "video" if suffix else "combined"
            else:
                continue
            groups.setdefault(stem, {}).setdefault(role, []).append({
                "name": entry.name,
                "regular": entry.is_file(follow_symlinks=False),
            })

    recordings = []
    for stem, roles in sorted(groups.items()):
        # A combined file alone is ordinary completed output, not a sidecar.
        if not (roles.keys() - {"combined"}):
            continue
        for records in roles.values():
            records.sort(key=lambda item: item["name"])
        if any(len(records) != 1 or not records[0]["regular"] for records in roles.values()):
            status = "ambiguous_or_nonregular"
        elif "combined" in roles:
            status = "combined_name_present"
        elif "video" in roles and "audio" in roles:
            status = "candidate_for_inspection"
        else:
            status = "missing_video_or_program_audio"
        recordings.append({"stem": stem, "status": status,
                           "files": {role: roles[role] for role in sorted(roles)}})
    return {
        "mode": "discover",
        "directory": str(directory),
        "recordings": recordings,
        "limits": [
            "Filename inventory only. No source media was opened or modified.",
            "Entries may be live, empty, mismatched or damaged. Stop recording before inspecting.",
            "Microphone sidecars are listed but not selected by this workflow.",
        ],
    }


def recover_directory(source: Path, destination: Path, offset_ms: float, timeout: int,
                      mic_offset_ms: float | None) -> dict:
    """Process the recorder descriptors in an explicitly selected directory of stopped sessions."""
    if not math.isfinite(offset_ms) or abs(offset_ms) > 10_000 or not 1 <= timeout <= 3600:
        raise ValueError("use a finite offset within ±10000 ms and a timeout of 1–3600 seconds")
    if mic_offset_ms is not None and (not math.isfinite(mic_offset_ms) or abs(mic_offset_ms) > 10_000):
        raise ValueError("use a finite microphone offset within ±10000 ms")
    source, destination = source.absolute(), destination.absolute()
    if any(not stat.S_ISDIR(path.lstat().st_mode) for path in (source, destination)):
        raise ValueError("choose two existing directories rather than symlinks")
    if source.samefile(destination):
        raise ValueError("choose different source and output directories")

    with os.scandir(source) as entries:
        sessions = sorted(entry.name for entry in entries if _SESSION.fullmatch(entry.name))
    reports = []
    for name in sessions:
        stem = name.removesuffix(".recovery.json")
        target = destination / f"{stem}.mkv"
        try:
            video, audio, mic = session_files(source / name)
            if mic is not None and mic_offset_ms is None:
                raise ValueError("this session declares a microphone WAV; supply --mic-offset-ms")
            selected_mic_offset = mic_offset_ms if mic is not None else None
            if os.path.lexists(target):
                report = verify_output(video, audio, target, timeout, expected_offset_ms=offset_ms,
                                       verify_timeline=True, mic_audio=mic, mic_offset_ms=selected_mic_offset)
                status = "verified_existing"
            else:
                report = recover(video, audio, target, offset_ms, timeout, mic_audio=mic,
                                 mic_offset_ms=selected_mic_offset, verify_before_publish=True)
                status = "recovered"
            reports.append({"stem": stem, "status": status, "report": report})
        except CombinedRecordingPresent:
            reports.append({"stem": stem, "status": "combined_source_present"})
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            reports.append({"stem": stem, "status": "failed", "error": str(exc)})
    return {"mode": "recover_directory", "sessions": reports}


def main() -> int | None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--video", type=Path)
    parser.add_argument("--session", type=Path, metavar="RECOVERY_JSON",
                        help="use explicitly selected recording sidecars from this descriptor")
    parser.add_argument("--discover", type=Path, metavar="DIRECTORY",
                        help="list possible sidecar sets by filename without opening media")
    parser.add_argument("--recover-directory", type=Path, metavar="STOPPED_SESSIONS",
                        help="recover explicitly selected stopped sessions with recorder descriptors")
    parser.add_argument("--output-dir", type=Path,
                        help="existing separate output directory for fully verified recovery copies")
    parser.add_argument("--audio", type=Path)
    parser.add_argument("--mic-audio", type=Path, help="recover or verify a second explicit microphone WAV track")
    parser.add_argument("--mic-offset-ms", type=float, help="required explicit microphone offset in milliseconds")
    parser.add_argument("--verify-output", type=Path, metavar="RECOVERED_MKV",
                        help="compare all decoded video and PCM from a previously recovered file")
    parser.add_argument("--verify-timeline", action="store_true",
                        help="with --verify-output, check decoded video cadence and PCM continuity")
    parser.add_argument("--verify-before-publish", action="store_true",
                        help="recover only after full decoded content and timeline checks pass")
    parser.add_argument("--expect-offset-ms", type=float,
                        help="with --verify-output, require this decoded audio-minus-video start offset")
    parser.add_argument("--inspect", action="store_true", help="inspect only; do not create an output file")
    parser.add_argument("--audio-prefix-ms", type=int,
                        help="recover/verify only this many ms of PCM from the start of the original WAV")
    parser.add_argument("--audio-offset-ms", type=float,
                        help="explicit A/V offset: positive delays audio; use 0 if no offset is known")
    parser.add_argument("-o", "--output", type=Path)
    parser.add_argument("--timeout", type=int, help="FFmpeg timeout (default 120) in seconds")
    args = parser.parse_args()
    if args.recover_directory is not None:
        if args.inspect or args.verify_timeline or args.verify_before_publish or any(value is not None for value in
                (args.session, args.discover, args.video, args.audio, args.mic_audio, args.verify_output,
                 args.expect_offset_ms, args.audio_prefix_ms, args.output)):
            parser.error("--recover-directory takes an output directory, explicit offsets and optional timeout")
        if args.output_dir is None or args.audio_offset_ms is None:
            parser.error("--recover-directory requires --output-dir and --audio-offset-ms")
        try:
            report = recover_directory(args.recover_directory, args.output_dir, args.audio_offset_ms,
                                       120 if args.timeout is None else args.timeout, args.mic_offset_ms)
        except (OSError, ValueError) as exc:
            parser.exit(2, f"error: {exc}\n")
        print(json.dumps(report, indent=2))
        return 2 if any(row["status"] == "failed" for row in report["sessions"]) else 0
    if args.output_dir is not None:
        parser.error("--output-dir requires --recover-directory")
    if args.discover is not None:
        if args.inspect or args.verify_timeline or args.verify_before_publish or any(value is not None for value in
                               (args.video, args.audio, args.output, args.audio_offset_ms, args.timeout,
                                args.verify_output, args.expect_offset_ms, args.audio_prefix_ms, args.mic_audio,
                                args.mic_offset_ms, args.session)):
            parser.error("--discover takes only a recordings directory")
        try:
            print(json.dumps(discover(args.discover), indent=2))
        except (OSError, ValueError) as exc:
            parser.exit(2, f"error: {exc}\n")
        return
    if args.session is not None:
        if any(value is not None for value in (args.video, args.audio, args.mic_audio)):
            parser.error("--session supplies the source filenames")
        if args.verify_output is None and (args.verify_timeline or args.expect_offset_ms is not None):
            parser.error("--verify-timeline and --expect-offset-ms require --verify-output")
        if args.verify_output is not None and (
            args.inspect or args.output is not None or args.audio_offset_ms is not None or args.verify_before_publish
        ):
            parser.error("--session --verify-output requires read-only verification options")
        if args.inspect and (args.verify_before_publish or any(value is not None for value in
                (args.output, args.audio_offset_ms, args.mic_offset_ms, args.audio_prefix_ms))):
            parser.error("--session --inspect does not take an output, offsets, trimming or publication checks")
        if not args.inspect and args.verify_output is None and (args.output is None or args.audio_offset_ms is None):
            parser.error("--session requires --output and --audio-offset-ms")
        try:
            video, audio, mic = session_files(args.session, verification_target=args.verify_output)
            timeout = 120 if args.timeout is None else args.timeout
            if args.inspect:
                report = inspect(video, audio, timeout, mic_audio=mic)
            else:
                if mic is not None and args.mic_offset_ms is None:
                    raise ValueError("this session declares a microphone WAV; supply --mic-offset-ms")
                if mic is None and args.mic_offset_ms is not None:
                    raise ValueError("this session does not declare a microphone WAV")
                if args.verify_output is not None:
                    report = verify_output(video, audio, args.verify_output, timeout, args.expect_offset_ms,
                                           args.verify_timeline, args.audio_prefix_ms, mic, args.mic_offset_ms)
                else:
                    report = recover(video, audio, args.output, args.audio_offset_ms, timeout,
                                     args.audio_prefix_ms, mic, args.mic_offset_ms,
                                     verify_before_publish=args.verify_before_publish)
            print(json.dumps({**report, "session": str(args.session.absolute())}, indent=2))
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            parser.exit(2, f"error: {exc}\n")
        return
    if (args.mic_audio is None) != (args.mic_offset_ms is None):
        parser.error("--mic-audio and --mic-offset-ms must be supplied together")
    if args.mic_audio is not None and args.inspect:
        parser.error("--mic-audio and --mic-offset-ms are not used in inspection")
    if args.verify_timeline and args.verify_output is None:
        parser.error("--verify-timeline requires --verify-output")
    if args.verify_before_publish and (args.verify_output is not None or args.inspect):
        parser.error("--verify-before-publish requires recovery")
    if args.expect_offset_ms is not None and args.verify_output is None:
        parser.error("--expect-offset-ms requires --verify-output")
    if args.video is None or args.audio is None:
        parser.error("--video and --audio are required for inspection, recovery and verification")
    timeout = 120 if args.timeout is None else args.timeout
    if args.verify_output is not None:
        if args.inspect or args.output is not None or args.audio_offset_ms is not None:
            parser.error("--verify-output does not take --inspect, --output or --audio-offset-ms")
        try:
            print(json.dumps(verify_output(args.video, args.audio, args.verify_output, timeout,
                                           args.expect_offset_ms, args.verify_timeline, args.audio_prefix_ms,
                                           args.mic_audio, args.mic_offset_ms), indent=2))
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            parser.exit(2, f"error: {exc}\n")
        return
    if args.inspect and (args.output is not None or args.audio_offset_ms is not None or args.audio_prefix_ms is not None):
        parser.error("--inspect does not take --output or --audio-offset-ms or --audio-prefix-ms")
    if not args.inspect and (args.output is None or args.audio_offset_ms is None):
        parser.error("recovery requires --output and --audio-offset-ms; use --inspect to plan only")
    try:
        report = (inspect(args.video, args.audio, timeout) if args.inspect
                  else recover(args.video, args.audio, args.output, args.audio_offset_ms, timeout, args.audio_prefix_ms,
                               args.mic_audio, args.mic_offset_ms, verify_before_publish=args.verify_before_publish))
        print(json.dumps(report, indent=2))
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        parser.exit(2, f"error: {exc}\n")


class RecoveryTerminated(KeyboardInterrupt):
    """Unwind active subprocesses and private staging on a CLI termination."""


def terminate_recovery(_signum, _frame):
    raise RecoveryTerminated


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, terminate_recovery)
    try:
        raise SystemExit(main())
    except KeyboardInterrupt as error:
        print("Recovery interrupted.", file=sys.stderr)
        interrupted_by = signal.SIGTERM if isinstance(error, RecoveryTerminated) else signal.SIGINT
        raise SystemExit(128 + interrupted_by) from None
