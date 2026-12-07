# Project Renaissance: unreleased changes

Stream-able now reserves distinct recording paths for simultaneous or same-second starts and preserves existing recordings. If the encoder exits during a recording or pause, the client clears the capture state and can start again. Pressing Stop freezes audio capture before FFmpeg finishes writing video, so shutdown time no longer extends the audio track.

## Verify locally

Use Java 25, FFmpeg with libx264, and ffprobe. From an isolated checkout:

```sh
./gradlew test --tests 'dev.streamable.recording.*'
STREAMABLE_AV_TIMING=1 ./gradlew test --tests '*RecordingAvTimingTest'
```

For the actual F9 workflow, use a private Linux virtual display with software OpenGL and null audio. For example, with Xvfb available:

```sh
xvfb-run -a -s '-screen 0 1280x720x24' \
  env LIBGL_ALWAYS_SOFTWARE=1 GALLIUM_DRIVER=llvmpipe ALSOFT_DRIVERS=null \
  JAVA_TOOL_OPTIONS=-Dfabric.debug.disableModIds=mcef-modern \
  STREAMABLE_RECORDING_GAMETEST=long \
  timeout 110s ./gradlew runClientGameTest --no-daemon
```

Use the test runner's disposable world, not an existing game save. On NixOS, native graphics and audio libraries may need to be available in the test process environment. Keep physical audio devices out of the test. The private Minecraft 26.2 run recorded about 40 seconds, with four synthetic audio/video cues near the start and end. First-to-last cue drift was approximately 25 ms and the track endpoints differed by about 1 ms.

## Inspect and recover interrupted recordings

The [offline recovery tool](RECORDING-RECOVERY.md) can remux readable video and completed PCM samples from a Stream-able stereo 48 kHz PCM16 WAV sidecar, including an unfinished WAV header, into a new MKV without overwriting or editing the originals (`039c909`). It requires an explicit audio offset. It cannot rebuild a missing MP4 index, repair damaged video, or infer the original audio alignment.

Read-only `--inspect` (`0a8ab0f`) reports sampled video decode information and the WAV header state, complete sample count, and payload duration. It does not read PCM samples, verify that the files are a pair, guess an offset, or create any output. It rejects a missing index, an undecodable video sample, and inconsistent sidecar headers. In a separate synthetic cross-project fixture, inspection and recovery fed AI Media CLI successfully: the final output had 36 H.264 frames at 30 fps and retained the synthetic tone in AAC. That fixture did not exercise real microphone audio or interrupted live capture.

Optional `--verify-before-publish` checks the staged MKV against the
stopped source files before publishing it. It verifies the complete
decoded video, selected PCM samples, explicit offsets and track
timestamps. It applies to manual inputs and recorder-authored descriptors.
A failed check discards the stage. See the [recovery guide](RECORDING-RECOVERY.md)
for the timestamp tolerance and timeout. Timeline verification streams
frames and can check recordings beyond the former packet limit.

## Local review scope

`--inspect --session` reads the selected descriptor's video sample and
declared WAV headers, including a separate microphone when present.
It reports each track's duration and sample count without creating an
output or guessing either offset.
`--verify-output` accepts the same descriptor to compare a chosen MKV
against its original declared sidecars and the requested offsets.
`--recover-directory` processes the descriptors in a selected directory
of stopped sessions. It writes verified copies to a separate directory,
reports each outcome, and checks an existing copy on repeat runs.

The offline recovery preview runs with generated files. The game test
above is historical and outside the active preview. The prepared CI
workflow skips its jobs for draft PRs from
`review/renaissance-preview-*`, so that source review can use the local
receipts. Moving a draft to ready for review enables normal CI, including
game boot and artifact uploads. Ordinary PRs and pushes to `main` still
use the normal workflow. Publishing a branch or opening a draft PR
requires separate approval.

## Limits and release gates

The private game test disabled the optional browser integration after a native shutdown issue. It does not verify Chromium integration, physical microphone capture, other Minecraft targets' recording behavior, live streaming, or long-session drift. The software-rendered test is not a hardware performance benchmark. Review the local commits and choose a version and release destination before publishing. Testing does not authorize installation into an existing game profile or publishing a release.
