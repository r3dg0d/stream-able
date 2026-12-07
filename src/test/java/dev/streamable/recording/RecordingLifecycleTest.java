package dev.streamable.recording;

import dev.streamable.audio.AudioBus;
import dev.streamable.audio.AudioMixer;
import dev.streamable.config.RecordingSettings;
import dev.streamable.ffmpeg.FFmpegCapabilityProbe;
import dev.streamable.ffmpeg.FFmpegManager;
import dev.streamable.ffmpeg.FFmpegProcesses;
import dev.streamable.ffmpeg.VideoEncoder;
import dev.streamable.pipeline.FrameBufferPool;
import dev.streamable.pipeline.PooledFrame;
import dev.streamable.video.Resolution;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.Timeout;
import org.junit.jupiter.api.io.TempDir;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Arrays;
import java.util.List;
import java.util.regex.Pattern;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.TimeUnit;

import static org.junit.jupiter.api.Assertions.*;
import static org.junit.jupiter.api.Assumptions.assumeTrue;

@Timeout(35)
class RecordingLifecycleTest {
    private static final Resolution SIZE = new Resolution(320, 240);

    @TempDir Path directory;

    @Test
    void encoderCrashWhilePausedTriggersCleanupAndAllowsAnotherRecording() throws Exception {
        RecordingController recorder = recorder();
        try {
            assertNull(recorder.start(settings(), SIZE));
            recorder.pause();
            assertEquals(RecordingController.State.PAUSED, recorder.state());

            ProcessHandle encoder = ProcessHandle.of(recorder.process().pid()).orElseThrow();
            assertTrue(encoder.destroyForcibly());
            encoder.onExit().get(10, TimeUnit.SECONDS);
            assertTrue(recorder.tick(), "client tick must stop an exited encoder, even while paused");
            assertTrue(recorder.lastError().contains("encoder stopped unexpectedly"), recorder.lastError());
            assertNull(recorder.stop(), "a killed encoder with no frames did not produce a recording");
            assertNull(recorder.lastOutputFile());
            assertEquals(RecordingController.State.IDLE, recorder.state());
            try (var paths = Files.list(directory.resolve("recordings"))) {
                assertEquals(0, paths.count(), "remove only the empty reservation");
            }

            assertNull(recorder.start(settings(), SIZE));
            assertEquals("", recorder.lastError());
            submit(recorder, 12);
            assertValidVideo(recorder.stop(), "12");
        } finally {
            recorder.stop();
        }
    }

    @Test
    void pausedFramesDoNotEnterTheOutputAndStopIsRepeatable() throws Exception {
        RecordingController recorder = recorder();
        try {
            assertNull(recorder.start(settings(), SIZE));
            submit(recorder, 12);
            recorder.pause();
            assertFalse(recorder.tick(), "a healthy paused encoder must not stop");
            submit(recorder, 19);
            recorder.resume();
            submit(recorder, 12);

            Path output = recorder.stop();
            assertValidVideo(output, "24");
            assertEquals(output, recorder.stop());
            assertEquals(RecordingController.State.IDLE, recorder.state());
        } finally {
            recorder.stop();
        }
    }

    @Test
    void overlappingStopCannotExposeUnpublishedPathOrStartAnotherSession() throws Exception {
        assumeTrue(java.io.File.separatorChar == '/', "requires POSIX for the encoder gate");
        Path encoder = directory.resolve("gated-ffmpeg");
        Files.writeString(encoder, """
                #!/bin/sh
                case " $* " in
                    *" -f rawvideo "*)
                        ffmpeg "$@" || exit $?
                        touch "$0.finished-encoding"
                        n=0
                        while [ ! -e "$0.release" ] && [ "$n" -lt 100 ]; do
                            sleep .05
                            n=$((n+1))
                        done
                        test -e "$0.release"
                        ;;
                    *) exec ffmpeg "$@" ;;
                esac
                """);
        assertTrue(encoder.toFile().setExecutable(true));
        Path encoded = directory.resolve("gated-ffmpeg.finished-encoding");
        Path release = directory.resolve("gated-ffmpeg.release");
        RecordingController recorder = recorder(new AudioMixer(), encoder);
        CompletableFuture<Path> stopping = null;
        try {
            assertNull(recorder.start(settings(), SIZE));
            submit(recorder, 12);
            stopping = CompletableFuture.supplyAsync(recorder::stop);
            long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(4);
            while (!Files.exists(encoded) && System.nanoTime() < deadline) {
                Thread.sleep(10);
            }
            assertTrue(Files.exists(encoded), "the actual encoder reached the stop gate");
            assertEquals(RecordingController.State.STOPPING, recorder.state());
            recorder.pause();
            assertEquals(RecordingController.State.STOPPING, recorder.state());
            assertNull(recorder.stop(), "a duplicate stop must not return a pending path");
            assertNull(recorder.lastOutputFile(), "only a completed file is visible");
            assertNotNull(recorder.start(settings(), SIZE), "cannot restart during stop");
            assertFalse(stopping.isDone(), "the first stop still owns finalization");

            Files.createFile(release);
            Path first = stopping.get(10, TimeUnit.SECONDS);
            assertValidVideo(first, "12");
            assertEquals(first, recorder.stop(), "repeat stop after completion is idempotent");
            assertNull(recorder.start(settings(), SIZE));
            submit(recorder, 8);
            Path second = recorder.stop();
            assertValidVideo(second, "8");
            assertNotEquals(first, second);
        } finally {
            if (!Files.exists(release)) {
                Files.createFile(release);
            }
            if (stopping != null) {
                stopping.get(10, TimeUnit.SECONDS);
            }
            recorder.stop();
        }
    }

    @Test
    void slowVideoFinalizationDoesNotRecordAudioAfterStopOrMoveTheLeadingCue() throws Exception {
        assumeTrue(java.io.File.separatorChar == '/', "requires a POSIX shell for the slow encoder wrapper");
        Path encoder = directory.resolve("slow-ffmpeg");
        Files.writeString(encoder, """
                #!/bin/sh
                case " $* " in
                    *" -f rawvideo "*)
                        ffmpeg "$@"
                        result=$?
                        sleep 1
                        exit "$result"
                        ;;
                    *)
                        exec ffmpeg "$@"
                        ;;
                esac
                """);
        assumeTrue(encoder.toFile().setExecutable(true));
        AudioMixer mixer = new AudioMixer();
        RecordingController recorder = recorder(mixer, encoder);
        RecordingSettings settings = settings();
        settings.captureGameAudio = true; // add an audio track; only synthetic PCM is submitted
        FrameBufferPool pool = new FrameBufferPool(SIZE.width() * SIZE.height() * 3, 2);
        mixer.start();
        try {
            assertNull(recorder.start(settings, SIZE));
            long first = System.nanoTime();
            submitCueFrame(recorder, pool, first, 9, (byte) 0);
            submitCueFrame(recorder, pool, first + 300_000_000L, 27, (byte) 255);

            // The black-to-white video cue is 300 ms into the 36-frame video.
            // Submit the synthetic 1 kHz audio cue at the same capture time.
            byte[] tone = new byte[AudioMixer.SAMPLE_RATE / 20 * 4];
            for (int sample = 0; sample < tone.length / 4; sample++) {
                short value = (short) Math.round(7000 * Math.sin(2 * Math.PI * 1000 * sample / 48000));
                for (int channel = 0; channel < 2; channel++) {
                    tone[sample * 4 + channel * 2] = (byte) value;
                    tone[sample * 4 + channel * 2 + 1] = (byte) (value >> 8);
                }
            }
            sleepUntil(first + 300_000_000L);
            for (int block = 0; block < 16; block++) {
                mixer.submit(AudioBus.Kind.BROWSER, tone, tone.length);
                sleepUntil(first + 350_000_000L + block * 50_000_000L);
            }
            sleepUntil(first + 1_200_000_000L);
            Path output = recorder.stop();
            assertValidVideo(output, "36");

            FFmpegProcesses.Result levels = FFmpegProcesses.run(List.of(
                    "ffmpeg", "-nostdin", "-i", output.toString(), "-vn",
                    "-af", "silencedetect=n=-35dB:d=0.1", "-f", "null", "-"), 10);
            assertEquals(0, levels.exitCode(), levels.output());
            var cue = Pattern.compile("silence_end: ([0-9.]+)").matcher(levels.output());
            assertTrue(cue.find(), levels.output());
            assertEquals(0.3, Double.parseDouble(cue.group(1)), 0.12,
                    "do not shift or trim the leading alignment cue");
            FFmpegProcesses.Result duration = FFmpegProcesses.run(List.of(
                    "ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=duration",
                    "-of", "csv=p=0", output.toString()), 10);
            assertEquals(0, duration.exitCode(), duration.output());
            assertEquals(1.2, Double.parseDouble(duration.output().trim()), 0.15,
                    "do not record another second of audio while the video encoder finalizes after Stop");
        } finally {
            recorder.stop();
            mixer.stop();
        }
    }

    private static void submitCueFrame(RecordingController recorder, FrameBufferPool pool,
                                       long time, int repeat, byte colour) {
        PooledFrame frame = pool.acquire(time);
        assertNotNull(frame);
        try {
            Arrays.fill(frame.data(), colour);
            recorder.submitFrame(frame, repeat);
        } finally {
            frame.release();
        }
    }

    private static void sleepUntil(long deadline) throws InterruptedException {
        long remaining = deadline - System.nanoTime();
        if (remaining > 0) {
            TimeUnit.NANOSECONDS.sleep(remaining);
        }
    }

    @Test
    void normalMuxPublishesBothTracksAndRemovesSidecars() throws Exception {
        AudioMixer mixer = new AudioMixer();
        RecordingController recorder = recorder(mixer, null);
        Path output = recordWithAudio(recorder, mixer);
        assertValidVideo(output, "12");
        assertTrue(output.getFileName().toString().endsWith(".mp4"));
        assertFalse(output.getFileName().toString().endsWith("-video.mp4"));
        FFmpegProcesses.Result audio = FFmpegProcesses.run(List.of("ffprobe", "-v", "error",
                "-count_frames", "-select_streams", "a:0", "-show_entries", "stream=codec_name",
                "-of", "csv=p=0", output.toString()), 10);
        assertEquals(0, audio.exitCode(), audio.output());
        assertEquals("aac", audio.output().trim());
        try (var files = Files.list(output.getParent())) {
            assertEquals(List.of(output), files.toList(), "only the combined recording should remain");
        }
    }

    @Test
    void failedVideoEncoderKeepsRecoverableSidecarsWithoutPublishing() throws Exception {
        assumeTrue(java.io.File.separatorChar == '/', "requires a POSIX encoder wrapper");
        Path wrapper = directory.resolve("finalization-failure");
        Files.writeString(wrapper, """
                #!/bin/sh
                case " $* " in
                    *" -f rawvideo "*)
                        ffmpeg "$@" || exit $?
                        exit 73
                        ;;
                    *" -c:v copy "*)
                        touch "$0.mux-attempted"
                        exec ffmpeg "$@"
                        ;;
                    *) exec ffmpeg "$@" ;;
                esac
                """);
        assertTrue(wrapper.toFile().setExecutable(true));
        AudioMixer mixer = new AudioMixer();
        RecordingController recorder = recorder(mixer, wrapper);
        assertNull(recordWithAudio(recorder, mixer),
                "a nonzero encoder exit is not a successful recording");
        assertEquals(RecordingController.State.IDLE, recorder.state());
        assertNull(recorder.lastOutputFile());
        assertTrue(recorder.lastError().contains("73"), recorder.lastError());
        assertFalse(Files.exists(directory.resolve("finalization-failure.mux-attempted")),
                "never remux the unconfirmed encoder output automatically");
        Path video;
        Path wav;
        try (var files = Files.list(directory.resolve("recordings"))) {
            List<Path> retained = files.toList();
            assertEquals(3, retained.size(), "video, WAV and their recovery descriptor remain");
            Path descriptor = retained.stream().filter(path -> path.toString().endsWith(".recovery.json"))
                    .findFirst().orElseThrow();
            assertEquals("{\"version\":1,\"video_extension\":\"mp4\",\"microphone\":false}\n",
                    Files.readString(descriptor));
            video = retained.stream().filter(path -> path.toString().endsWith("-video.mp4")).findFirst().orElseThrow();
            wav = retained.stream().filter(path -> path.toString().endsWith("-audio.wav")).findFirst().orElseThrow();
        }
        assertValidVideo(video, "12");
        FFmpegProcesses.Result audio = FFmpegProcesses.run(List.of("ffprobe", "-v", "error",
                "-show_entries", "stream=codec_name", "-of", "csv=p=0", wav.toString()), 10);
        assertEquals(0, audio.exitCode(), audio.output());
        assertEquals("pcm_s16le", audio.output().trim());
        assertTrue(Files.size(wav) > 44);
        String evidence = System.getenv("STREAMABLE_FAILURE_RECOVERY_EVIDENCE");
        if (evidence != null && !evidence.isBlank()) {
            Path destination = Path.of(evidence);
            Files.copy(video, destination.resolve("fixture-video.mp4"));
            Files.copy(wav, destination.resolve("fixture-audio.wav"));
        }
    }

    @ParameterizedTest
    @ValueSource(strings = {"partial-failure", "empty-success", "collision"})
    void invalidOrOccupiedMuxNeverPublishesAndKeepsVideoAndWav(String mode) throws Exception {
        assumeTrue(java.io.File.separatorChar == '/', "requires a POSIX shell for the FFmpeg wrapper");
        Path wrapper = directory.resolve("mux-ffmpeg");
        String operation = switch (mode) {
            case "partial-failure" -> """
                    printf invalid > "$last"
                    exit 7
                    """;
            case "empty-success" -> """
                    : > "$last"
                    exit 0
                    """;
            default -> """
                    printf competitor > "${first%-video.mp4}.mp4"
                    exec ffmpeg "$@"
                    """;
        };
        Files.writeString(wrapper, """
                #!/bin/sh
                case " $* " in
                    *" -c:v copy "*)
                        first=
                        expecting=
                        for arg; do
                            last="$arg"
                            if [ "$expecting" = yes ]; then
                                first="$arg"
                                expecting=
                            elif [ "$arg" = -i ] && [ -z "$first" ]; then
                                expecting=yes
                            fi
                        done
                """ + operation.indent(8) + """
                        ;;
                    *)
                        exec ffmpeg "$@"
                        ;;
                esac
                """);
        assumeTrue(wrapper.toFile().setExecutable(true));

        AudioMixer mixer = new AudioMixer();
        RecordingController recorder = recorder(mixer, wrapper);
        Path output = recordWithAudio(recorder, mixer);
        assertNotNull(output);
        String stem = output.getFileName().toString().replaceFirst("(-video)?\\.mp4$", "");
        Path combined = output.resolveSibling(stem + ".mp4");
        Path wav = output.resolveSibling(stem + "-audio.wav");
        if (mode.equals("collision")) {
            assertArrayEquals("competitor".getBytes(java.nio.charset.StandardCharsets.UTF_8),
                    Files.readAllBytes(combined), "never overwrite a competing file");
        } else {
            assertFalse(Files.exists(combined), "no broken file at the published name");
        }
        assertValidVideo(output, "12");
        assertEquals(output, recorder.lastOutputFile());
        assertTrue(output.getFileName().toString().endsWith("-video.mp4"), output.toString());
        assertTrue(recorder.lastError().contains("kept separately"), recorder.lastError());
        assertTrue(Files.size(wav) > 44, "keep the source WAV samples");
        try (var files = Files.list(output.getParent())) {
            assertFalse(files.anyMatch(p -> p.getFileName().toString().startsWith(".stream-able-mux-")),
                    "private staging was cleaned up");
        }
    }

    private static Path recordWithAudio(RecordingController recorder, AudioMixer mixer) throws Exception {
        RecordingSettings settings = settings();
        settings.captureGameAudio = true; // opens a program sidecar, not a hardware device
        mixer.start();
        try {
            assertNull(recorder.start(settings, SIZE));
            submit(recorder, 12);
            byte[] silence = new byte[AudioMixer.SAMPLE_RATE / 20 * 4];
            for (int tick = 0; tick < 8; tick++) {
                mixer.submit(AudioBus.Kind.BROWSER, silence, silence.length);
                Thread.sleep(50);
            }
            return recorder.stop();
        } finally {
            recorder.stop();
            mixer.stop();
        }
    }

    private RecordingController recorder() throws Exception {
        return recorder(new AudioMixer(), null);
    }

    private RecordingController recorder(AudioMixer mixer, Path encoder) throws Exception {
        try {
            assumeTrue(FFmpegProcesses.run(List.of("ffprobe", "-version"), 10).exitCode() == 0,
                    "requires ffprobe");
        } catch (IOException e) {
            assumeTrue(false, "requires ffprobe: " + e.getMessage());
        }
        FFmpegManager ffmpeg = new FFmpegManager();
        assumeTrue(ffmpeg.isAvailable(), "requires FFmpeg");
        if (encoder != null) {
            ffmpeg.refresh(encoder.toString());
        }
        FFmpegCapabilityProbe probe = new FFmpegCapabilityProbe(ffmpeg);
        assumeTrue(probe.isUsable(VideoEncoder.X264), "requires FFmpeg with libx264");
        return new RecordingController(ffmpeg, probe, directory, mixer);
    }

    private static RecordingSettings settings() {
        RecordingSettings settings = new RecordingSettings();
        settings.encoder = VideoEncoder.X264.ffmpegName();
        settings.fps = 30;
        settings.captureGameAudio = false;
        settings.captureVoiceChat = false;
        settings.diskSpaceBlockPercent = 100;
        settings.diskSpaceMinFreeMb = 100;
        return settings;
    }

    private static void submit(RecordingController recorder, int frames) {
        PooledFrame frame = PooledFrame.wrap(new byte[SIZE.width() * SIZE.height() * 3]);
        try {
            recorder.submitFrame(frame, frames);
        } finally {
            frame.release();
        }
    }

    private static void assertValidVideo(Path output, String frames) throws Exception {
        assertNotNull(output);
        assertTrue(Files.size(output) > 0);
        FFmpegProcesses.Result probe = FFmpegProcesses.run(List.of(
                "ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0",
                "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", output.toString()), 10);
        assertEquals(0, probe.exitCode(), probe.output());
        assertEquals(frames, probe.output().trim());
    }
}
