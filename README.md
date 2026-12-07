# Stream-able

[![CI](https://github.com/r3dg0d/stream-able/actions/workflows/ci.yml/badge.svg)](https://github.com/r3dg0d/stream-able/actions/workflows/ci.yml)

**An OBS-like recording, livestreaming and multistreaming studio that runs inside Minecraft.**

Stream-able is the successor to [Record-able](https://modrinth.com/mod/record-able) by JoEusebe. It keeps the recorder and adds what you need to actually go live: RTMP/RTMPS streaming, multistreaming, interactive Chromium **browser sources** composited over gameplay, a professional microphone chain with local AI noise cancellation, and first-class ultrawide support - without a second application on your machine.

**One jar per Minecraft version** (26.1.2, 26.2 and 26.3). Drop the one that matches your game - `stream-able-<version>-mc26.1.2-fabric.jar`, `stream-able-<version>-mc26.2-fabric.jar` or `stream-able-<version>-mc26.3-fabric.jar` - into `mods/` next to Fabric API. The browser engine library (MCEF Modern) is bundled; FFmpeg, the Chromium engine and the optional noise-cancellation models are downloaded on demand, pinned by version and SHA-256, and verified before anything runs.

---

## What it does

### The Studio (F6)
- One screen for everything: sidebar pages, record / go-live controls that are always visible, and a status bar summarising FFmpeg, encoder, canvas and outputs, frame rate, microphone and network.
- **Home**: live program preview at the canvas's true shape, safe-area guides, the region each output actually shows (for example the 16:9 crop of an ultrawide canvas), both outputs, destinations and a mixer.
- **Sources, Video, Audio, Recording, Streaming, Destinations, Stream Health, Components, Advanced** pages.
- Keyboard navigation: Tab / Shift+Tab, Enter or Space, Ctrl+1...0 for pages, Ctrl+R to record, Esc closes popups, then leaves text fields, then the Studio.
- While a Stream-able screen is open, recordings and streams keep showing the last game frame, so viewers never see your settings or keys.

### Recording
- Local recording through FFmpeg with hardware encoding (NVIDIA NVENC, Intel Quick Sync, AMD AMF, VA-API) or software x264/x265/VP9/SVT-AV1. **Auto** picks the best encoder that passed a *real test encode* on your machine.
- MP4, MKV, MOV and WebM, with container/codec combinations validated before recording starts.
- Constant-quality, VBR or CBR; optional size limit; pause/resume.
- Game audio, voice chat (Simple Voice Chat or Plasmo Voice), browser-source audio and your processed microphone - optionally on its own track for editing.
- A/V alignment by measured start offsets, and a timeline that never loses time: when the game renders slower than the output rate, frames are repeated and audio is padded, so a 60 FPS recording is 60 FPS in real time.
- Files are tagged BT.709 with square pixels, so players display them correctly.

### Replay buffer and clips
- Keeps the last 10 s to 10 min of gameplay (default 60 s) and saves it on **F12** as an MP4 in `recordings/clips`. It can start by itself whenever you join a world.
- **Automatic clips** (each optional): your death, a kill you landed, an advancement, a dimension change. A clip is saved 4 s after the moment, so the aftermath is in it, and triggers within 10 s of each other share one clip.
- Video goes to disk as 2-second segments that overwrite themselves, so the buffer's memory cost is its audio only. Saving copies the segments and joins them without re-encoding the video.

### Watermark
- Optional text in any corner, with size and opacity, shown on recordings and clips, on the stream, or both. It is drawn into each output after scaling, so it sits in the same corner of a 21:9 recording and a 16:9 crop.

### Ultrawide and custom resolutions
- Independent **program canvas**, **recording output** and **streaming output** sizes. Presets for 16:9, 16:10, 21:9 and 32:9, "match game window", and exact custom sizes.
- Per-output scaling: **Native, Fit, Fill, Center Crop, Stretch** - never stretched silently. The Video page describes exactly what each output shows, and warns about distortion, odd sizes, encoder limits and services that may handle ultrawide differently.
- Suggested 16:9 stream size for an ultrawide canvas: the largest common 16:9 that fits (no upscale, at most 1440p tall), center-cropped so the frame is full. Record at native 21:9 or 32:9 while streaming 16:9.
- Scaling happens on the GPU before readback.

### Streaming and multistreaming
- RTMP and RTMPS to Twitch, YouTube, X, Kick or any endpoint. If a service gives you a Stream URL and a Stream Key, Stream-able can publish to it.
- Destinations sharing an encode profile are served by **one encoder** fanned out with FFmpeg's FIFO-backed `tee` muxer; bounded packet queues isolate slow ingests. Congested outputs may drop packets and resume at a keyframe; [connection details](docs/NETWORK_RELIABILITY.md).
- Reconnect with backoff, bounded queues and live health: encoded bitrate when available, encoder FPS and latency, dropped and repeated frames, output condition and destination queue overflow episodes.
- **Upload budget:** enter measured upload Mbps on Streaming to share 80% across all destinations, including audio and VBR ceilings. Bitrate preferences are retained; caps apply at the next start. Stream Health shows planned total upload.
- **Destination test**: for Twitch, a real `?bandwidthtest=true` publish that does not make your channel live. For other services, which offer no known private test mode, Stream-able checks DNS, TCP, TLS and the RTMP handshake, then runs your exact encoder settings locally - and says so plainly.

### Microphone
- A full processing chain, in order: input gain, high-pass, **AI noise cancellation**, gate/expander, EQ (with a live response graph and draggable bands), de-esser, compressor, automatic gain, limiter, output gain. The EQ can sit before or after the compressor.
- **Simple mode** (preset, noise-cancellation strength, level, calibration, test) and **Advanced mode** (every stage, live gain-reduction meters, presets, diagnostics).
- **Calibration** measures room noise and your speaking level and recommends input gain and a gate threshold; nothing changes until you apply it.
- **Test recording with raw vs processed playback**, and optional live monitoring (off by default, never saved on).
- Mute, push-to-talk, push-to-mute and AI-bypass hotkeys (unbound by default).
- Mono microphones are centred; interfaces that put a mic on input 1 only are detected automatically.
- Everything runs on the DSP worker thread in 10 ms blocks with a bounded queue; the mixer clock is never slowed by the microphone.

### AI noise cancellation - local only
No audio ever leaves your computer. Stream-able runs open models through ONNX Runtime, in-process and without Python:

| Model | Rate | Measured on an Intel i9-14900K, one inference thread | Added latency |
| --- | --- | --- | --- |
| DPDFNet-2 | 48 kHz | 1.02 ms per 10 ms hop (RTF 0.12) | 40 ms model + 10 ms stage |
| DeepFilterNet2-architecture (DPDFNet baseline) | 16 kHz | 0.30 ms per hop (RTF 0.04) | 40 ms |
| GTCRN | 16 kHz | 0.39 ms per hop (RTF 0.03) | no model look-ahead |

**Auto** tries them in that order, keeps the first that runs in real time on your machine, and demotes to a lighter model if the CPU falls behind. If none can load, the voice passes through untouched and the Audio page says why.

### Browser sources
- Live Chromium pages rendered off-screen and composited over the game, with real transparency.
- Full interaction in the canvas editor (F7): clicking, scrolling, typing, clipboard shortcuts.
- Transform box with resize handles and a rotation knob, snapping, and numeric fields.
- Per-source routing: your screen, the recording, the stream - in any combination.
- Page audio (alert sounds, music widgets) can reach recordings and the stream, with a per-source volume - see Audio.

### Stream HUD
A compact panel (LIVE / REC time, bitrate, encoder FPS, drops, network; replay buffer fill as `REPLAY N%` / `SAVING`; microphone DSP pressure as a `MIC DSP` / `MIC DROP` pill; detailed mode adds encoder, destinations, replay seconds and a mic meter). It is drawn **after** the frame is captured, so it is only ever on your screen. Pick a corner in Advanced → Stream HUD, or drag it in the canvas editor (free-drag is remembered as a fraction of the screen). Toggle with F8.

---

## Recording *and* streaming, independently

Recording and streaming are separate state machines that share only the composed frame. Stopping a recording never touches a running broadcast, and a stream failure never corrupts the file on disk. They run as separate FFmpeg processes on purpose.

---

## How browser-source transparency works

Getting a web overlay to composite correctly takes four things, and CSS is only one of them:

1. **The browser is created transparent.** Stream-able passes `transparent = true` to MCEF, so CEF produces a BGRA buffer with a real alpha channel.
2. **CSS is injected on every page load**: a forced-transparency base (clears background colour and image), then your own CSS on top (clamped to 64 KiB). The script re-applies after `DOMContentLoaded` and if a SPA clears `<head>`, so redirects and widget reloads stay transparent.
3. **The pixel path preserves alpha** - CEF buffer, `GL_BGRA` upload, RGBA8 texture, compositor shader, program framebuffer.
4. **Blending is premultiplied.** If overlay edges ever look haloed, flip **Advanced > Browser pages use premultiplied alpha**.

The acceptance test is blunt: a red circle on an otherwise empty page must show Minecraft everywhere outside the circle. The bundled test page (**Sources > Add test page**) includes exactly that.

---

## Source editor controls

Open with **F7**, or from the Studio.

| Action | Result |
| --- | --- |
| Drag inside the box | Move |
| Drag a red handle | Resize, preserving aspect ratio |
| **Shift** + drag a handle | Free / non-uniform stretch |
| Drag the round knob | Rotate |
| **Shift** while rotating | Snap to 15 degrees |
| Arrow keys | Nudge 1 px (**Shift**: 10 px) |
| **Delete** | Remove the selected source |
| Drag the stream HUD | Move the HUD |
| **Esc** | Leave Interact mode, then close the editor |

In **Interact** mode, mouse and keyboard go to Chromium instead. While no editor screen is open, browser sources receive no input at all.

---

## Streaming destinations

Each destination has a name, service, enabled flag, Server URL, Stream Key and connection state. Presets exist for Twitch (RTMP), YouTube (**RTMPS** `a.rtmps.youtube.com`), and X (RTMPS); every field is overridable. "Custom RTMP/RTMPS" accepts anything FFmpeg can write to.

**Kick has no preset, deliberately.** Its Amazon IVS ingest host is per-account. Use **Custom RTMP/RTMPS** with the exact URL from your Kick dashboard.

For Kick's `*.global-contribute.live-video.net` hosts, the FFmpeg server URL is
`rtmps://<your-ingest-host>:443/app`; enter the stream key separately. Stream-able
repairs known pathless Kick endpoints and preserves `/app` when loading saved
destinations. Twitch, YouTube, X and other custom server paths stay unchanged.
See [Kick's connection guide](https://help.kick.com/en/articles/14994318-obs-or-streamlabs-not-connecting-to-kick)
and [Amazon IVS's FFmpeg setup](https://docs.aws.amazon.com/ivs/latest/LowLatencyUserGuide/getting-started-set-up-streaming.html).

A destination reports **Live** once FFmpeg shows encoding progress; shared asynchronous outputs provide only a coarse session indicator, not confirmation of delivery to every ingest. A stream that has never published is treated as a configuration problem, not a dropped connection, and the Destinations page and Stream Health explain the likely cause.

---

## Security of stream keys

A stream key is a credential.

- Never written to logs, toasts, crash reports, FFmpeg command previews or diagnostic exports, and never in `toString()`
- Redacted centrally by `SecretRedactor`, which strips the configured keys *and* anything shaped like one; **Copy diagnostics** passes every line through it
- Entered in a masked field (show / paste / clear); a masked key cannot be copied out of the field
- Arguments reach FFmpeg as a process argument array, never through a shell
- Config saves use unique temporary files; on Linux and macOS permissions are restricted before writing keys, and the published config is `chmod 600`. On Windows it keeps default permissions, because Java cannot set restrictive ACLs portably.

---

## Audio

```
Game ───────────┐
Microphone ─────┤ (processed chain)
Voice chat ─────┼──> program mix ──> AAC ──> stream / recording / replay buffer
Browser audio ──┘   (in-page tap, see below)
```

The mixer is clocked by time, not by any input: every tick emits exactly the samples elapsed time calls for, so no bus can drift from the video, and a silent input never stalls FFmpeg's muxer.

### Simple Voice Chat (optional)
With Simple Voice Chat 2.6 or newer installed, Stream-able registers as a voice chat plugin: other players' voices go to the Voice chat bus - fading with distance for proximity voices, as you hear them - and several people talking at once are mixed, not queued. You can also use Simple Voice Chat's microphone as your mic source, optionally still processed by Stream-able's chain. Stream-able only compiles against Simple Voice Chat's public API; the mod is never bundled.

### Plasmo Voice (optional)
Plasmo Voice plays through its own OpenAL context, so Stream-able integrates through its client API (`pv-addon-streamable`): other players' voices go to the Plasmo Voice bus, and you can choose Plasmo Voice's already-processed microphone as your mic source. Stream-able warns if you stack aggressive noise suppression on top of Plasmo Voice's own. Plasmo Voice is never bundled.

### Browser audio
The JCEF build MCEF Modern 0.3.3 (`jcef146.0.10`) ships has no `CefAudioHandler`, so Chromium's audio cannot be intercepted natively. Stream-able taps it **inside the page** instead: a small script, registered through DevTools to run before the page's own scripts, routes `<audio>`/`<video>` elements and the page's Web Audio through a Web Audio graph and hands 16-bit PCM to Stream-able over a JCEF message router. Nothing is sent anywhere else. Each source's audio mode is applied in the page:

| Mode | Your speakers | Recording and stream |
| --- | --- | --- |
| Off | - | - |
| Monitor only | yes | - |
| Recording & stream only | - | yes |
| Monitor + recording & stream | yes | yes |

The tap is injected into every frame (main document and iframes), so media and Web Audio inside iframes reach recordings and the stream whenever the engine can script that frame. Measured on Minecraft 26.2 (2026-09-30): a page with a 440 Hz tone, a same-origin iframe at 880 Hz and a cross-origin iframe at 1320 Hz put all three into the recording, 8-17 dB above off-frequency controls. `speechSynthesis` still cannot be captured (Chromium plays it outside Web Audio); "Off" / "Recording & stream only" cancel or mute it locally so it is not heard on your speakers. Latency is about one Web Audio block (~40 ms) plus the mixer's.

Note that MCEF Modern itself starts Chromium with `--disable-web-security` and autoplay without a user gesture. That is why media from other sites can be tapped, and it is also why browser sources should only point at pages you trust.

---

## Requirements

| | |
| --- | --- |
| Minecraft | **26.1.2**, **26.2** or **26.3** (Java Edition) - one jar per version |
| Loader | Fabric >= 0.19.5 |
| Java | **25** (what these Minecraft versions themselves require) |
| Fabric API | 0.155.3+26.1.2 / 0.161.0+26.2 / 0.161.0+26.3 (the one for your Minecraft version) |
| Graphics API | **OpenGL** (Minecraft's default). Stream-able captures the game through OpenGL, so with Video Settings > Graphics API set to Vulkan it stays out of the way and Stream Health explains why; set "Prefer OpenGL" and restart. |
| Everything else | Bundled or downloaded on demand - see Components |

### Components (downloaded on demand)
All pinned in `assets/streamable/runtime/manifest.json` with SHA-256, fetched over HTTPS with resume and retries, extracted with path-traversal and symlink checks, and installed atomically. The **Components** page shows progress, errors, source and licence for each, with Install / Retry / Verify.

| Component | Version | Used for |
| --- | --- | --- |
| FFmpeg (BtbN GPL build) | 8.1.3 | All encoding. The 8.1 branch is used because FFmpeg 9 builds need NVIDIA driver 610+ for NVENC. |
| Chromium engine (jcef-natives) | CEF 146.0.10 | Browser sources |
| ONNX Runtime | 1.30.0 | Noise cancellation |
| DPDFNet-2 48 kHz, DPDFNet baseline 16 kHz, GTCRN | pinned revisions | Noise cancellation models |

FFmpeg lookup order: a path you configure (Components page) > the verified managed install > `ffmpeg` on `PATH` (can be turned off). Old unpinned downloads from Record-able or Stream-able 1.0 are **not executed**, because they were never checksum-verified.

---

## Upgrading

- **From Stream-able 1.0**: your config migrates automatically (schema 1 to 2). The canvas, outputs and microphone settings are carried over; the old single microphone gain and noise toggle map onto the new chain.
- **From Record-able**: recordings stay where they are; **Advanced > Import Record-able settings** copies your settings. Record-able's files are never modified.

---

## Platforms

Linux and Windows are both first-class. Frame capture reads Minecraft's own render target through OpenGL - **no X11 screen capture, no display-server dependency**, so it works the same on Wayland. Live audio reaches FFmpeg over a loopback TCP socket on both.

**Browser sources on NixOS / Guix and other non-FHS systems.** The downloaded Chromium links against about 28 system libraries (`libnss3`, `libgbm`, `libX11`, ...). Stream-able detects missing ones with `ldd` and prints the real cause instead of the misleading "cannot open shared object file". Run the launcher in an FHS environment (`steam-run`) or add the listed libraries to `programs.nix-ld.libraries`. Recording and streaming keep working either way.

---

## Known issues

- **MCEF issue #4 (Backspace / Enter in off-screen browsers).** Stream-able sends the character events a real keyboard would, through MCEF's public API, plus a self-verifying JavaScript fallback that only acts if the page did not change. See the source for details.
- **Browser `speechSynthesis` is not captured** (OS/Chromium path outside Web Audio); Off / Stream-only mute it locally. Iframe media is tapped when CEF can script the frame (see Audio).
- **Per-destination `tee` reporting**: mid-stream slave failures that mention a destination URL are attributed to that row (others stay live); Stream Health names the failed/reconnecting destinations instead of claiming the session is smooth. Failed rows are **recovered automatically** onto a dedicated encoder on the session reconnect backoff (extra encode cost; healthy slaves stay up); Destinations → Reconnect splits immediately; Disable cancels a pending recovery; exhausted retries leave a clear ERROR. Full process death still reconnects the shared encoder as a unit; FFmpeg has no richer per-slave API.
- **Shader mods** replace parts of the render pipeline; Stream-able hooks the tail of `GameRenderer.render`, the most compatible point available, but exotic pipelines may interact badly.

---

## Verification status

What has been checked, and how (Stream-able **1.4.2** on Minecraft **26.1.2**, **26.2** and **26.3**):

- **Unit and integration tests** (`./gradlew test`): runtime manifest and installer, archive safety, scaling maths, command building, frame pacing and timelines, the audio mixer, every DSP stage, the noise-cancellation stage and manager, real model inference against the pinned ONNX Runtime and model files (optional, `STREAMABLE_MODEL_DIR`), the destination tester against a local sink, config migration, diagnostics redaction, container compatibility, voice chat mixing and distance fading, replay segment and audio-ring handling, clip triggers, watermark rasterising, parsing of browser audio chunks, the disk-space
  guardian thresholds and shared recording ETA (`secondsRemaining`), Stream
  Health findings for a broken GPU capture / readback-skip backlog, actionable
  mic DSP overload findings (backlog / overruns / drops), Stream HUD mic DSP /
  mic DROP badge thresholds, Stream HUD disk WARN / LOW ETA badge (same 2 h /
  30 min thresholds as Stream Health), Stream HUD replay fill-% / SAVING badge
  / detailed Replay N / M s, Stream HUD corner placement (`streamHudPosition`),
  InterfaceSettings NaN HUD clamps, browser CSS injector clamp / SPA re-apply
  guards, Legacy Record-able import field mapping, and retirement of
  never-wired killMontages / deferred-capture config keys (ignored on load,
  dropped on save).
- **Run on this machine (Linux, i9-14900K, RTX 4090 driver 595) in a dev client** on a virtual display with software OpenGL, so the game itself drew at about 13 FPS; encoding used the real GPU: managed FFmpeg install and encoder probing; the Studio pages at GUI scales 2 and 4 on a 2560x1080 window; a 2560x1080 NVENC recording (60 FPS constant, SAR 1:1, BT.709 tags; audio and video track lengths within 0.13 s); a live RTMP stream of the 1920x1080 center crop to a local server (104 s, 6.16 Mbps, reconnect back-off after the server stopped); the destination test (both reachable and unreachable server); browser sources on screen and in outputs; local-only routing; the stream HUD kept out of recordings; HUD dragging; microphone capture and meters; Simple Voice Chat 2.6.24 loading the plugin and connecting in singleplayer (no second player, so incoming voices were tested by unit tests only); the replay buffer starting on world join and saving a 20 s clip with aligned audio and video; the watermark in a recorded frame; browser-source audio in a recording (a Web Audio tone and an `<audio>` element tone from a test page, both measured in the file).
- **CI boots every version.** A Fabric client game test starts a real client and a world on 26.1.2, 26.2 and 26.3 (Xvfb, software graphics), presses the Studio key through the game's input path, opens the Studio and the canvas editor, takes screenshots, and asserts the render mixin is firing and the OpenGL/Vulkan guard matches the backend (`./gradlew runClientGameTest -Pmc_target=<mc>`).
- **Local recording acceptance** (optional): with FFmpeg/libx264, ffprobe and an OpenGL display available, run Linux's `STREAMABLE_RECORDING_GAMETEST=1 ./gradlew runClientGameTest`. It starts and stops an H.264 recording via F9 in Fabric's disposable single-player world, with real audio buses muted and a synthetic 1 kHz signal injected into the program mix. FFmpeg and ffprobe check the decoded video, AAC track, and presence of the tone. Set `STREAMABLE_RECORDING_GAMETEST=long` to record 40 seconds and compare four compositor-watermark flashes with their synthetic 1 kHz audio cues, including one near the end.
- **Recording recovery**: [recover a finalized video and an unfinished WAV sidecar](docs/RECORDING-RECOVERY.md) into a new MKV without modifying the original files.
- **Recording timing smoke** (optional): run `STREAMABLE_AV_TIMING=1 ./gradlew test --tests '*RecordingAvTimingTest'` with FFmpeg/libx264 and ffprobe. In a 24-second capture, independent flash and tone markers near the start and end are decoded through the normal recorder and mux paths. It uses generated RGB and PCM buffers, no GPU, game, or audio device; it does not establish hours-long sync.
- **Each Minecraft version, in a dev client** (Linux, virtual display, software OpenGL; 26.3 through headless Wayland because its OpenGL context needs an sRGB-capable visual that Xvfb lacks): the game boots with every mixin applied; the Studio opens on F6 and its pages render and respond to mouse clicks; on 26.1.2 and 26.2 a 15 s H.264 recording at 854x480 contains real game frames (measured); on 26.3 the replay buffer fills to 100% and its segments contain real game frames, and the stream HUD is drawn by the second GUI pass. A live local Chromium browser source (each version's own MCEF build) is composited into the recorded output on all three. On 26.3 with Vulkan the game no longer aborts and Stream Health shows the OpenGL requirement.
- **Not verified on 26.1.2 / 26.3**: browser-source audio on 26.1.2 / 26.3 (checked on 26.2 only) and browser-source interaction, Simple Voice Chat / Plasmo Voice, F12 clip saving and a manual 26.3 recording on OpenGL (the Wayland run had no key injection), Windows, and a real (non-software) OpenGL driver on 26.3.
- **Not verified at runtime**: automatic clip triggers in a real session (the trigger logic is unit-tested), a browser source's "Recording & stream only" mode being silent on speakers (the test display had no audio device), browser audio on a live stream rather than a recording.
- **CI on Windows**: unit/integration tests and jar build run on `windows-latest` (Temurin 25). A live Windows Minecraft client session is still unverified — see [`docs/WINDOWS.md`](docs/WINDOWS.md) and [#3](https://github.com/r3dg0d/stream-able/issues/3) for the smoke checklist and platform quirks.
- **Ingest reachability (handshake only, 2026-09-29 PT, no stream keys / no publish)**: default Twitch RTMP (`live.twitch.tv`), YouTube RTMPS (`a.rtmps.youtube.com`) and plain RTMP fallback (`a.rtmp.youtube.com`), and X RTMPS (`va.pscp.tv`) completed DNS → TCP → (TLS) → RTMP handshake from this machine. Optional regression: `STREAMABLE_LIVE_INGEST=1 ./gradlew test --tests '*LiveIngestReachabilityTest*'`.
- **User-reported live publishing (2026-09-30, Minecraft 26.2)**: streaming to X, Twitch and YouTube succeeded. Kick failed with a pathless IVS URL; the `/app` migration and runtime URL handling are corrected and regression-tested, but a live Kick retry has not yet been verified.
- **User-reported stream continuity (2026-10-01, Minecraft 26.2)**: after budgeting all four destination copies against measured upload capacity, the user confirms the stream works without the reported missing sections. A controlled four-receiver regression also checks every delivered video frame and contiguous audio; this does not establish hours-long stability.
- **Not verified on real services or hardware**: hours-long publishing, reconnect under real ingest drops and multistream tee reporting — see [#2](https://github.com/r3dg0d/stream-able/issues/2). Also unverified: a live Windows game client, AMD/Intel encoders, 32:9 at 5120x1440 in a real game session, high-refresh pacing on a real GPU display, and hours-long recordings.

---

## Building from source

```bash
./gradlew build         # jar in build/libs/ for the default target (Minecraft 26.2)
./gradlew build -Pmc_target=26.3    # 26.1.2, 26.2 or 26.3: one jar per Minecraft version
./gradlew test          # tests, no Minecraft needed
./gradlew runClient     # dev client (add -Pmc_target=... and -Prun_dir=run/26.3 to keep versions apart)
./gradlew test -Dstreamable.benchmarks=true --tests '*DspBenchmarkTest*'   # DSP cost on your machine
```

Every dependency is pinned: shared ones in `gradle.properties`, and what differs per Minecraft version (Minecraft, Fabric API, MCEF Modern, the compat source directory and the shader set) in `versions/<mc>.properties`. Minecraft 26.x ships deobfuscated, so the buildscript declares no mapping layer. How the per-version code is organised is described in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#supported-minecraft-versions-and-the-compat-layer).

CI (`.github/workflows/ci.yml`) runs version-sync (every supported Minecraft
version has its version file, compat directory and README entry) plus Temurin 25
test and jar build for **each of the three Minecraft versions on Linux** and the
default version on **Windows**, for every push and pull request to `main`. Model
and DSP benchmark suites stay opt-in skips when `STREAMABLE_MODEL_DIR` /
`-Dstreamable.benchmarks` are unset.

GitHub Actions runs `./gradlew test` and `./gradlew build -x test` on Temurin 25 for every push and pull request to `main`. ONNX model and DSP benchmark suites stay opt-in (`STREAMABLE_MODEL_DIR`, `-Dstreamable.benchmarks=true`) and skip when unset.

---

## Architecture

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

```
dev/streamable/
  runtime/      pinned, verified, atomic downloads (FFmpeg, Chromium, ONNX Runtime, models)
  video/        resolutions, aspect classes, scaling maths, validation
  compositor/   program canvas, GPU scaling, PBO readback, game snapshot, local overlay
  pipeline/     per-output frame pacing and capture
  ffmpeg/       discovery, capability probe, command building, processes, progress
  recording/    recording state machine, audio tracks, muxing; replay/ replay buffer and clip triggers
  streaming/    destinations, encoder groups, health, reconnect; test/ destination tester
  audio/        buses and mixer; dsp/ chain stages; ai/ noise cancellation; mic/ capture,
                calibration, presets, test, monitoring
  browser/      MCEF integration, runtime, input, CSS; audio/ in-page audio tap
  source/       source model, z-order; transform/ geometry and the editor
  diagnostics/  Stream Health report, redacted diagnostics
  config/       versioned settings, migration, atomic IO, Record-able import
  ui/           kit/ design system; studio/ Studio pages; HUD; canvas editor
  mixin/        the render hook and GUI renderer accessor; audio library hook
```

---

## License and attribution

Stream-able is MIT licensed and is a derivative work of **Record-able** by JoEusebe, whose copyright notice is retained in `LICENSE`. `NOTICE` lists the inherited files and every third-party component, what is bundled (MCEF Modern under LGPL-2.1, unmodified and replaceable; XZ for Java; the Inter font) and what is downloaded (FFmpeg under the GPL, run as a separate program; Chromium; ONNX Runtime; the noise models), with their licences.

No OBS Studio code or assets are used. OBS is referenced only as inspiration for workflow and terminology.
