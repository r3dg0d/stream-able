# Recover a recording left in separate files

If a recording stops unexpectedly, Stream-able can leave a finalized
`*-video.mp4` (or MOV/MKV/WebM) next to a `*-audio.wav`. The WAV may still
have zero length fields in its header even though the PCM was written.
Keep the originals and match the sidecar by filename before doing anything.

If Studio reports that the combined recording could not be published, check
the recordings directory for the original video and WAV sidecars. The
recorder stages the combined file privately; a failed mux does not leave a
partial file at the final name, and a late file collision is not overwritten.
Automatic final publication requires hard-link support in the recordings
filesystem. If unavailable, the separate files remain usable for recovery
to a suitable destination.

A failed video encoder exit is not reported as a successful recording.
Stream-able keeps nonempty video and available WAV sidecars instead of
automatically combining them. A retained video may still have a readable
index, or it may be incomplete; inspect it before attempting recovery.

For new **H.264 MP4 or MOV** recordings, Stream-able uses FFmpeg's hybrid
fragmentation when the installed muxer advertises it. Completed keyframe
fragments are flushed while recording. On a clean stop FFmpeg converts
the capture into an ordinary MP4 or MOV, and the normal audio mux
still writes its index at the start. A clean video-only capture can keep
its index at the end. Older FFmpeg builds and other video codecs keep
their existing MP4 or MOV behavior.

**MKV** capture flushes short clusters and also supports recovery after
an encoder crash. A crash can lose the last frames or leave an unreadable
source. A surviving WAV can be longer than the readable video prefix;
verify the retained tracks and timing before using the recovered clip.
These modes do not provide power-loss or disk-failure protection.

Recent recordings with program audio also write a small
`stream-able-….recovery.json` descriptor next to their sidecars when
the recording filesystem supports hard links. Ordinary successful
finalization removes it. After Stop or a crash, you can explicitly
select a retained descriptor rather than type its sibling filenames:

```sh
python3 scripts/recover-recording.py --inspect --session ./stream-able-20261203-180455.recovery.json

python3 scripts/recover-recording.py --session ./stream-able-20261203-180455.recovery.json \
  --audio-offset-ms 0 -o ./recovered.mkv
```

Inspection reads the program WAV header and the microphone WAV header
when the descriptor declares one. It reports each track's complete
sample count and duration, and checks a bounded video sample. It creates
no recovery files. Both original offsets are unknown.

Use the same descriptor to verify an explicitly selected recovered MKV.
For a session with both audio tracks, supply the same program and
microphone offsets you used for recovery:

```sh
python3 scripts/recover-recording.py --session ./stream-able-20261203-180455.recovery.json \
  --verify-output ./recovered.mkv --expect-offset-ms 200 --mic-offset-ms -100 --verify-timeline
```

If recovery used the recorder's combined filename, select that exact
file for verification. A conflicting combined filename still blocks
inspection, recovery or verification of a different candidate.

If the session declares a separate microphone WAV, add its explicit
`--mic-offset-ms` too. The descriptor contains only the video extension
and whether the microphone sidecar was opened. It contains no external
paths, inferred offsets, or proof that a recording is inactive or
complete. Stop the recorder before recovery. The command only opens
the named session's regular sibling files and refuses an already
combined filename, a missing declared file, or an existing destination.
For older recordings, unsupported filesystems, or conflicts, use the
manual inspection and recovery steps below.

## Recover a directory of stopped sessions

Stop recording and select a directory containing only the stopped sessions
you intend to recover. Choose a separate, existing output directory on a
filesystem with hard links. The command uses only top-level recorder
descriptors and the sibling files they declare.

```sh
python3 scripts/recover-recording.py --recover-directory ./stopped-sessions \
  --output-dir ./recovered --audio-offset-ms 200 --mic-offset-ms -100
```

Supply offsets appropriate for every selected session. The microphone
offset applies only to sessions which declare a microphone WAV. Use
individual session recovery for different offsets or a custom PCM prefix.
The descriptor may exist while a recording is running. Select stopped
sessions yourself.

Each new MKV must pass the full decoded content and timeline check before
it appears in the output directory. A repeat run verifies any existing
MKV there without replacing it. A combined filename in the source
directory skips that session for manual review. Errors leave that output
untouched and processing continues with other sessions. The JSON report
lists each outcome, and any failed session makes the command exit with
status 2. The original sidecars and descriptors remain available.

## Discover and inspect individual files

If you do not know which files survived, list the top-level inventory first
(Python 3 only):

```sh
python3 scripts/recover-recording.py --discover ./recordings
```

This lists recorder-named sidecar sets, including same-second numbered sets,
in JSON. Only groups with one regular video and program WAV, no conflicting
entries, and no combined filename are marked `candidate_for_inspection`.
A combined filename does not prove successful recovery; it could have
collided with the recorder. Duplicate or nonregular entries need manual
review. Discovery lists microphone sidecars but does not select or recover them.
Discovery opens no media, does not recurse, and cannot establish file
integrity, pairing, or whether files are still being written. Stop the
recorder before moving on, then explicitly select the video and program WAV.

Start with a read-only inspection (Python 3 and ffprobe on PATH):

```sh
python3 scripts/recover-recording.py --inspect \
  --video ./stream-able-example-video.mp4 \
  --audio ./stream-able-example-audio.wav
```

Inspection reports the sampled video codec, size and decoded-frame count,
plus the WAV header state, complete sample count, and payload duration. It
does not read or copy PCM samples, create a temporary file or output, or
infer that two files came from the same recording. It rejects a missing
video index, an undecodable sample, or an inconsistent sidecar. The
original audio offset is always unknown; verify the matching filenames and
choose an offset only when you are ready to write a recovered copy.

With Python 3, FFmpeg, and ffprobe on PATH, from a Stream-able checkout:

```sh
python3 scripts/recover-recording.py \
  --video ./stream-able-example-video.mp4 \
  --audio ./stream-able-example-audio.wav \
  --audio-offset-ms 0 \
  -o ./recovered.mkv
```

Use an unused output path on a filesystem that supports hard links. The tool
copies complete PCM samples from the original WAV and packages one selected
audio track alongside the video without re-encoding video or changing either
original. It checks for decoded audio and video in a bounded sample before
publishing. Positive `--audio-offset-ms` delays audio, negative values make
it lead. The original measured start gap cannot be recovered from these
files; 0 is a starting point, not a sync guarantee. A manual offset is
required so the tool does not silently guess. The output uses stereo PCM
in MKV.

Add `--verify-before-publish` to the recovery command, including recovery
with `--session`, to require full decoded video and PCM equality, the
explicit track offsets, source video cadence, and continuous PCM
timestamps before the new MKV is published. With a program PCM prefix,
the check compares that prefix. With a separate microphone WAV, it also
checks that track's complete samples and clock. The command reports the
checks in `full_verification`.

Use this for stopped sources and allow time for a full decode. The
timeline check streams decoded timestamps with a 2 ms tolerance.
Each timeline probe must finish within the command's `--timeout`.
A failed or incomplete check leaves the
destination absent and discards the staged copy. The usual recovery
command still checks a bounded sample before publication. To check an
existing MKV read-only, use `--verify-output`.

If the WAV runs past the usable picture, you can choose how much of it
to keep in a **new** MKV. For example, append `--audio-prefix-ms 5300`
to use exactly the first 5.3 seconds of source audio. The WAV stays
unchanged, no video frames are trimmed, and the chosen offset still
applies. The prefix is measured from the start of the WAV, not from the
start of the picture. The tool does not choose an endpoint or infer sync.
Recovery reports how many complete PCM frames were included and omitted.
For a trimmed copy, pass the same `--audio-prefix-ms` to verification.

If you enabled separate audio tracks and also have a matching
`*-mic.wav`, explicitly select it and choose its offset to preserve
both tracks in a new MKV:

```sh
python3 scripts/recover-recording.py \
  --video ./stream-able-example-video.mkv --audio ./stream-able-example-audio.wav \
  --audio-offset-ms 0 --mic-audio ./stream-able-example-mic.wav \
  --mic-offset-ms 0 -o ./recovered-with-mic.mkv
```

Both offsets are relative to the picture; a negative value makes its
track lead. The output labels the two independent PCM tracks **Program**
and **Microphone**. It does not mix them, align them automatically, or
remove any microphone sound already in the program mix. If supplied,
`--audio-prefix-ms` applies to the program WAV only. Inspect each WAV
separately and review both tracks in playback. To verify a dual-track
recovery, select both original WAVs and provide the two offsets explicitly:

```sh
python3 scripts/recover-recording.py --verify-output ./recovered-with-mic.mkv \
  --video ./stream-able-example-video.mkv --audio ./stream-able-example-audio.wav \
  --expect-offset-ms 0 --mic-audio ./stream-able-example-mic.wav --mic-offset-ms 0
```

The dual-track check matches decoded picture data, Program and Microphone
PCM separately, both signed start offsets, and the full picture/PCM
timelines. It checks each track's own clock independently. Include the
same `--audio-prefix-ms` if recovery trimmed the program WAV. Microphone
is always compared in full. This verification is read-only and does not
establish original or perceptual sync.

For a stronger read-only check after recovery:

```sh
python3 scripts/recover-recording.py --verify-output ./recovered.mkv \
  --video ./stream-able-example-video.mp4 \
  --audio ./stream-able-example-audio.wav
```

This decodes the whole video in both files and compares pixel data in frame
order. It also checks that the recovered MKV contains exactly one video
and one stereo 48 kHz PCM16 audio track, and compares all decoded PCM
samples with the complete samples in the source WAV. It reports SHA-256
values and exits with an error if either track differs or cannot be
decoded. It creates no new files. Large recordings may need a higher
`--timeout` for each decode. Verify only stopped recordings with stable
files.

To also check the start offset you chose at recovery, append
`--expect-offset-ms 200` (or the signed value you passed to
`--audio-offset-ms`). The tool reads the first decoded frame timestamp
of each track and checks audio minus video against that value, with a
±2 ms tolerance for MKV rounding. A negative result means audio leads.
If either timestamp is unavailable or the offset is outside the tolerance,
the command fails without changing the recording. This checks the start
only. It neither infers the original alignment nor verifies sync or drift
later in the clip; review playback at the start, middle and end.

For a stricter check across the recording, also add
`--verify-timeline`. It compares each decoded video frame's timestamp
relative to the first source frame and checks that every recovered PCM
frame starts where the earlier sample count says it should. Both checks
allow ±2 ms for MKV rounding. The check reads frames incrementally.
A timeout or decoder error fails the full check.
It cannot infer original source alignment, assess lip sync, or measure
how long the final video frame is displayed.

This is not a repair tool for an MP4 missing its index (`moov`) or for a
damaged video stream. It supports Stream-able's own stereo 48 kHz PCM16 WAV
layout, not arbitrary WAV chunk layouts or mixing audio tracks together.
It rejects inconsistent nonzero length fields and never overwrites an existing
path. Check the whole recovered recording and retain the originals until you
are satisfied.

CPU-only regression check (requires FFmpeg with libx264):
`python3 scripts/test_recover_recording.py -v`.

Large PCM sidecars use unsigned RIFF lengths, up to the format's 4 GiB
limit. If a track exceeds the limit, Stop keeps the separate originals for
recovery. The recovery tool recognizes the exact size pattern left by
older Stream-able builds that capped RIFF lengths at the signed 32-bit
limit. An inspection report identifies that legacy header.

When FFmpeg includes the `subfile` protocol, recovery reads only the
selected PCM byte ranges directly from the local WAVs. The destination
directory needs room for the staged MKV. Builds without that protocol
also need temporary space for copies of the selected PCM ranges.
