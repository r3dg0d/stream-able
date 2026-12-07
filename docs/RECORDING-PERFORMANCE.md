# Opt-in software recorder acceptance

The CPU-only test feeds moving synthetic 1280×720 RGB at 30 fps and generated
48 kHz stereo PCM into the actual recorder for 25 wall-clock seconds. It
uses software libx264 (veryfast, constant-quality default) and the normal
video-only encode, audio mix and Stop mux path. It opens no capture device,
game session or streaming destination. Use a disposable, network-isolated
environment with a private runtime and no physical audio/GPU/video devices.
From an offline checkout with cached Gradle dependencies, JDK 25, FFmpeg
with libx264 and ffprobe:

```sh
export STREAMABLE_HD_RECORDER=1
export STREAMABLE_AV_TIMING_EVIDENCE="$(mktemp -d)"
./gradlew --offline test --tests 'dev.streamable.recording.RecordingHdPerformanceTest'
```

The test decodes the expected 750 video frames and checks four synchronized
200 ms flash/tone markers at 2, 8, 14 and 23 seconds. Cue offset must be within
120 ms; change from the first to last cue must be within 80 ms. The selected
evidence directory receives the actual synthetic MP4 and a per-submission
CSV. Use a new directory for each run. Standard output reports wall time
for capture and Stop, encoder queue capacity and overflow events.

For a stronger bounded profile, set `STREAMABLE_HD_PROFILE=1080p30-dual`.
This substitutes 1920×1080 frames and enables a separate generated
microphone bus signal, while still using no microphone device. The same
four flashes are checked against both audio tracks. The program mix can
contain the microphone signal by design; an independent frequency check
can distinguish the fixture's 1 kHz program marker and 2 kHz microphone
marker. Pre-generated scene frames are copied into the submission pool to
keep the measured producer from also spending CPU generating a full new
image for each 1080p frame. This makes the 720p and 1080p fill-time figures
different workloads, not a direct scaling comparison.

For a bounded Linux comparison, choose six allowed logical CPUs from
`/proc/self/status` and prefix the test invocation with `taskset -c`
followed by that list (for example `taskset -c 0-5`). The JVM and its FFmpeg
children inherit that affinity. CPU affinity is not a system-wide CPU cap
or an exclusive reservation, and logical CPUs are not necessarily separate
physical cores.

The CSV reports producer deadline lateness and RGB-fill/submit time, not
per-frame encode latency. Queue depth is sampled after each submission,
not its continuously observed maximum. Linux-only RSS estimates are
sampled once per second and exclude child processes; the JVM and FFmpeg
cumulative CPU measurements cover the fixture as a whole. For a rough
CPU-use rate, divide each process's CPU-time delta by its elapsed-time
delta. A ratio of 1 means one logical CPU's worth of time. Report the
host and FFmpeg version when comparing runs.

This is a repeatable performance and A/V smoke test, not a gameplay,
hardware, power, high-resolution load, or streaming benchmark. The
pattern is more demanding than a flat-color clip but does not represent
any specific game or the Minecraft render/UI pipeline.
