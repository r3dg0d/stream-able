#!/usr/bin/env python3
"""Generate a local browser recording fixture or check a completed synthetic clip."""
from __future__ import annotations

import argparse
from array import array
import base64
import io
import json
import math
from pathlib import Path
import stat
import subprocess
import sys
import wave

RATE = 48000
WEB_HZ, MEDIA_HZ = 997, 1511
WIDTH, HEIGHT = 96, 64
COLORS = ((225, 30, 40), (30, 205, 45), (40, 65, 220), (225, 195, 30))
MAX_SECONDS = 90


def tone_pcm(hz: int, seconds: float) -> bytes:
    values = array("h", (round(5000 * math.sin(2 * math.pi * hz * i / RATE))
                         for i in range(round(RATE * seconds))))
    if sys.byteorder != "little":
        values.byteswap()
    return values.tobytes()


def page(path: Path) -> None:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        audio.writeframes(tone_pcm(MEDIA_HZ, .65))
    wav = base64.b64encode(buffer.getvalue()).decode("ascii")
    # Inline/local only. Tone playback requires an explicit click.
    with path.open("x", encoding="utf-8") as output:
        output.write(f"""<!doctype html>
<meta charset="utf-8">
<title>Stream-able offline browser recording QA</title>
<style>
html,body{{margin:0;padding:0;background:transparent;}}
#marker{{display:grid;width:{WIDTH}px;height:{HEIGHT}px;grid-template-columns:1fr 1fr;}}
</style>
<div id="marker" aria-label="QA color marker">""" +
                     "".join(f'<span style="background:rgb({r},{g},{b})"></span>' for r, g, b in COLORS) +
                     f"""</div>
<button id="play">Play offline QA tones</button>
<span id="status"></span>
<audio id="media" preload="auto" src="data:audio/wav;base64,{wav}"></audio>
<script>
const play = document.getElementById('play');
const status = document.getElementById('status');
play.onclick = async () => {{
  play.disabled = true;
  try {{
    const ctx = new AudioContext();
    await ctx.resume();
    const oscillator = ctx.createOscillator();
    const gain = ctx.createGain();
    oscillator.frequency.value = {WEB_HZ};
    gain.gain.value = .15;
    oscillator.connect(gain).connect(ctx.destination);
    oscillator.start();
    oscillator.stop(ctx.currentTime + .65);
    await new Promise(resolve => oscillator.onended = resolve);
    await ctx.close();
    await new Promise(resolve => setTimeout(resolve, 400));
    const media = document.getElementById('media');
    media.currentTime = 0;
    await media.play();
    await new Promise(resolve => media.onended = resolve);
    status.textContent = 'Both QA tones played';
  }} catch (error) {{
    status.textContent = 'QA tone playback failed: ' + error;
  }} finally {{
    play.disabled = false;
  }}
}};
</script>
""")


def run(argv: list[str]) -> bytes:
    result = subprocess.run(argv, capture_output=True, timeout=45, check=False)
    if result.returncode or result.stderr:
        raise ValueError(result.stderr.decode(errors="replace").strip()[-1600:]
                         or f"{argv[0]} failed ({result.returncode})")
    return result.stdout


def inspect(clip: Path, x: int, y: int, audio_track: int) -> dict:
    clip = clip.absolute()
    if not stat.S_ISREG(clip.lstat().st_mode):
        raise ValueError("choose a regular local clip, not a symlink")
    kind = {".mp4": "mov", ".mkv": "matroska"}.get(clip.suffix.lower())
    if kind is None:
        raise ValueError("choose an MP4 or MKV fixture clip")
    mov_flags = ["-enable_drefs", "0", "-use_absolute_path", "0"] if kind == "mov" else []
    source = ["-protocol_whitelist", "file", "-f", kind, *mov_flags, "-i", str(clip)]
    meta = json.loads(run(["ffprobe", "-v", "error", *source,
                           "-show_entries", "format=duration:stream=codec_type,width,height", "-of", "json"]))
    duration = float(meta.get("format", {}).get("duration", "nan"))
    if not math.isfinite(duration) or not 0 < duration <= MAX_SECONDS:
        raise ValueError(f"record a clip no longer than {MAX_SECONDS} seconds")
    video = [track for track in meta["streams"] if track["codec_type"] == "video"]
    audio = [track for track in meta["streams"] if track["codec_type"] == "audio"]
    if len(video) != 1 or not 0 <= audio_track < len(audio):
        raise ValueError("expected one video and the selected audio track")
    if not (0 <= x <= video[0]["width"] - WIDTH and 0 <= y <= video[0]["height"] - HEIGHT):
        raise ValueError("marker crop is outside the video")
    if video[0]["width"] > 4096 or video[0]["height"] > 2160:
        raise ValueError("fixture video exceeds 4096×2160")

    ff = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", *source, "-t", str(MAX_SECONDS)]
    pixels = run([*ff, "-map", "0:v:0", "-vf", f"crop={WIDTH}:{HEIGHT}:{x}:{y}:exact=1,scale=16:16:flags=area,fps=10",
                  "-c:v", "rawvideo", "-threads:v", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"])
    stride = 16 * 16 * 3
    if len(pixels) % stride:
        raise ValueError("video marker decode returned a partial frame")

    def patch_matches(frame: bytes, cx: int, cy: int, target: tuple[int, int, int]) -> bool:
        points = [(row * 16 + col) * 3 for row in range(cy - 1, cy + 2) for col in range(cx - 1, cx + 2)]
        return all(abs(sum(frame[p + channel] for p in points) / len(points) - value) <= 48
                   for channel, value in enumerate(target))

    marker_frames = sum(all(patch_matches(pixels[i:i+stride], cx, cy, target)
                            for (cx, cy), target in zip(((4, 4), (12, 4), (4, 12), (12, 12)), COLORS))
                        for i in range(0, len(pixels), stride))
    if marker_frames < 5:
        raise ValueError("expected four-quadrant overlay marker was not found in at least five 10 fps samples")

    pcm = array("h", run([*ff, "-map", f"0:a:{audio_track}", "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"]))
    if sys.byteorder != "little":
        pcm.byteswap()

    def marker_windows(hz: int) -> list[int]:
        size = 960  # 20 ms; time bins below are not a sample-precise sync claim.
        cos = [math.cos(2 * math.pi * hz * i / RATE) for i in range(size)]
        sin = [math.sin(2 * math.pi * hz * i / RATE) for i in range(size)]
        matching = []
        for start in range(0, len(pcm) - size + 1, size):
            samples = pcm[start:start + size]
            re = sum(x * c for x, c in zip(samples, cos))
            im = sum(x * s for x, s in zip(samples, sin))
            if 2 * math.hypot(re, im) / size > 600:
                matching.append(start // size)
        return matching

    web, media = marker_windows(WEB_HZ), marker_windows(MEDIA_HZ)
    if len(web) < 15 or len(media) < 15:
        raise ValueError(f"missing expected QA tones: Web Audio {WEB_HZ} Hz ({len(web)} bins), "
                         f"media {MEDIA_HZ} Hz ({len(media)} bins)")
    if media[0] - web[-1] < 5:
        raise ValueError("expected one Web Audio tone followed by the distinct media tone")
    return {"marker_matching_10fps_frames": marker_frames, "web_audio": {"hz": WEB_HZ, "bins": len(web)},
            "html_media": {"hz": MEDIA_HZ, "bins": len(media)}, "clip_seconds": duration,
            "limits": "Decoded synthetic witnesses only; this checker cannot establish browser routing provenance."}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    generate = commands.add_parser("make-page", help="write a new standalone fixture HTML")
    generate.add_argument("output", type=Path)
    check = commands.add_parser("check", help="check overlay/tones in a synthetic recorded clip")
    check.add_argument("clip", type=Path)
    check.add_argument("--x", type=int, default=0)
    check.add_argument("--y", type=int, default=0)
    check.add_argument("--audio-track", type=int, default=0)
    args = parser.parse_args()
    try:
        if args.command == "make-page":
            page(args.output)
        else:
            print(json.dumps(inspect(args.clip, args.x, args.y, args.audio_track), indent=2))
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        parser.exit(2, f"error: {exc}\n")


if __name__ == "__main__":
    main()
