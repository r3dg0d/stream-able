package dev.streamable.recording;

import dev.streamable.audio.AudioBus;
import dev.streamable.audio.AudioMixer;
import dev.streamable.config.RecordingSettings;
import dev.streamable.ffmpeg.FFmpegCapabilityProbe;
import dev.streamable.ffmpeg.FFmpegManager;
import dev.streamable.ffmpeg.FFmpegProcesses;
import dev.streamable.ffmpeg.VideoEncoder;
import dev.streamable.pipeline.FrameBufferPool;
import dev.streamable.video.Resolution;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.Timeout;
import org.junit.jupiter.api.condition.EnabledIfEnvironmentVariable;
import org.junit.jupiter.api.io.TempDir;

import java.lang.management.ManagementFactory;
import com.sun.management.OperatingSystemMXBean;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Arrays;
import java.util.List;
import java.util.Locale;
import java.util.concurrent.TimeUnit;
import java.util.regex.Pattern;

import static org.junit.jupiter.api.Assertions.*;
import static org.junit.jupiter.api.Assumptions.assumeTrue;

/** Opt-in CPU recorder acceptance with synthetic moving RGB and generated PCM. */
@EnabledIfEnvironmentVariable(named = "STREAMABLE_HD_RECORDER", matches = "1")
@Timeout(100)
class RecordingHdPerformanceTest {
    private static final boolean DUAL_1080 = "1080p30-dual".equals(System.getenv("STREAMABLE_HD_PROFILE"));
    private static final Resolution SIZE = DUAL_1080 ? new Resolution(1920, 1080) : new Resolution(1280, 720);
    private static final int FPS = 30;
    private static final int SECONDS = 25;
    private static final int PCM_HZ = 100;
    private static final int[] CUES = {2, 8, 14, 23};
    @TempDir Path directory;

    @Test
    void pacedSoftwareProfileKeepsCuesAndCapturesAllFrames() throws Exception {
        FFmpegManager ffmpeg = new FFmpegManager();
        assumeTrue(ffmpeg.isAvailable(), "requires FFmpeg");
        FFmpegCapabilityProbe probe = new FFmpegCapabilityProbe(ffmpeg);
        assumeTrue(probe.isUsable(VideoEncoder.X264), "requires FFmpeg libx264");
        assumeTrue(FFmpegProcesses.run(List.of("ffprobe", "-version"), 10).exitCode() == 0, "requires ffprobe");
        var mixer = new AudioMixer();
        var recorder = new RecordingController(ffmpeg, probe, directory, mixer);
        var settings = new RecordingSettings();
        settings.encoder = VideoEncoder.X264.ffmpegName();
        settings.fps = FPS;
        settings.captureGameAudio = true; // Only WAV sink; the mixer gets synthetic PCM.
        settings.captureVoiceChat = false;
        // The controller attaches a bus sink only; no microphone service is instantiated.
        settings.captureMicrophone = DUAL_1080;
        settings.separateAudioTracks = DUAL_1080;
        settings.diskSpaceBlockPercent = 100;
        settings.diskSpaceMinFreeMb = 100;
        var pool = new FrameBufferPool(SIZE.width() * SIZE.height() * 3, 24);
        byte[] tone = tone(1_000);
        byte[] microphoneTone = tone(2_000);
        byte[][] patterns = DUAL_1080 ? cachedScenes() : null;
        byte[] quiet = new byte[tone.length];
        var os = ManagementFactory.getPlatformMXBean(OperatingSystemMXBean.class);
        var metrics = new StringBuilder(
                "frame,elapsed_ms,deadline_late_ms,fill_submit_ms,queue_depth,java_cpu_ms,encoder_cpu_ms,java_rss_kib,encoder_rss_kib\n");
        mixer.start();
        try {
            assertNull(recorder.start(settings, SIZE));
            var encoder = ProcessHandle.of(recorder.process().pid()).orElseThrow();
            int queueCapacity = recorder.process().queueCapacity();
            long start = System.nanoTime();
            long javaCpuStart = cpu(os);
            int audioBlock = 0;
            int videoFrame = 0;
            while (videoFrame < SECONDS * FPS || audioBlock < SECONDS * PCM_HZ) {
                long nextAudio = audioBlock < SECONDS * PCM_HZ ? start + audioBlock * 10_000_000L : Long.MAX_VALUE;
                long nextVideo = videoFrame < SECONDS * FPS
                        ? start + videoFrame * 1_000_000_000L / FPS : Long.MAX_VALUE;
                if (nextAudio <= nextVideo) {
                    sleepUntil(nextAudio);
                    mixer.submit(AudioBus.Kind.BROWSER, cue(audioBlock, PCM_HZ) ? tone : quiet, tone.length);
                    if (DUAL_1080) {
                        mixer.submit(AudioBus.Kind.MICROPHONE,
                                cue(audioBlock, PCM_HZ) ? microphoneTone : quiet, microphoneTone.length);
                    }
                    audioBlock++;
                } else {
                    sleepUntil(nextVideo);
                    long begin = System.nanoTime();
                    var frame = pool.acquire(begin);
                    assertNotNull(frame, "RGB fixture exhausted the frame pool");
                    try {
                        boolean flash = cue(videoFrame, FPS);
                        if (patterns != null && !flash) {
                            System.arraycopy(patterns[videoFrame % patterns.length], 0, frame.data(), 0, frame.data().length);
                        } else {
                            fill(frame.data(), videoFrame, flash);
                        }
                        recorder.submitFrame(frame, 1);
                    } finally {
                        frame.release();
                    }
                    long end = System.nanoTime();
                    String sampled = "";
                    if (videoFrame % FPS == 0 || videoFrame == SECONDS * FPS - 1) {
                        sampled = String.format(Locale.ROOT, "%.3f,%.3f,%d,%d",
                                (cpu(os) - javaCpuStart) / 1e6,
                                encoder.info().totalCpuDuration().map(d -> d.toNanos() / 1e6).orElse(-1.0),
                                linuxRss(ProcessHandle.current().pid()), linuxRss(encoder.pid()));
                    } else {
                        sampled = ",,,";
                    }
                    metrics.append(String.format(Locale.ROOT, "%d,%.3f,%.3f,%.3f,%d,%s%n",
                            videoFrame, (begin - start) / 1e6, (begin - nextVideo) / 1e6,
                            (end - begin) / 1e6, recorder.process().queueDepth(), sampled));
                    videoFrame++;
                }
            }
            sleepUntil(start + SECONDS * 1_000_000_000L);
            assertEquals(SECONDS * FPS, recorder.framesSubmitted());
            long congestion = recorder.process().outputCongestionEvents();
            long beforeStop = System.nanoTime();
            Path clip = recorder.stop();
            long stopMs = TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - beforeStop);
            assertNotNull(clip, recorder.lastError());
            if (recorder.lastError() != null) assertTrue(recorder.lastError().isBlank(), recorder.lastError());
            System.out.printf(Locale.ROOT, "capture_wall_ms=%d stop_wall_ms=%d queue_capacity=%d overflow_events=%d%n",
                    TimeUnit.NANOSECONDS.toMillis(beforeStop - start), stopMs, queueCapacity, congestion);
            String location = System.getenv("STREAMABLE_AV_TIMING_EVIDENCE");
            if (location != null && !location.isBlank()) {
                Path evidence = Path.of(location);
                Files.createDirectories(evidence);
                Files.copy(clip, evidence.resolve("synthetic-av-timing.mp4"));
                Files.writeString(evidence.resolve("submit-metrics.csv"), metrics);
            }
            var count = FFmpegProcesses.run(List.of("ffprobe", "-v", "error", "-count_frames",
                    "-select_streams", "v:0", "-show_entries", "stream=nb_read_frames",
                    "-of", "csv=p=0", clip.toString()), 20);
            assertEquals(0, count.exitCode(), count.output());
            assertEquals(Integer.toString(SECONDS * FPS), count.output().trim(), "decoded video frames");
            checkCues(clip, 0);
            if (DUAL_1080) checkCues(clip, 1);
        } finally {
            recorder.stop();
            mixer.stop();
        }
    }

    private static void checkCues(Path clip, int track) throws Exception {
        var decoded = FFmpegProcesses.run(List.of("ffmpeg", "-nostdin", "-xerror",
                "-i", clip.toString(), "-map", "0:v:0", "-map", "0:a:" + track,
                "-vf", "blackdetect=d=0.3:pix_th=0.8",
                "-af", "silencedetect=n=-35dB:d=0.3", "-f", "null", "-"), 30);
        assertEquals(0, decoded.exitCode(), decoded.output());
        var flashes = events(decoded.output(), "black_end:");
        var tones = events(decoded.output(), "silence_end:");
        assertEquals(CUES.length, flashes.size(), decoded.output());
        assertEquals(CUES.length, tones.size(), decoded.output());
        double first = tones.getFirst() - flashes.getFirst();
        for (int i = 0; i < CUES.length; i++) {
            assertEquals(CUES[i], flashes.get(i), 0.5 / FPS, "flash not at expected decoded frame");
            double offset = tones.get(i) - flashes.get(i);
            assertEquals(0, offset, 0.12, "cue offset exceeds 120 ms");
            System.out.printf(Locale.ROOT, "audio_track=%d cue_s=%d audio_minus_video_ms=%+.3f%n", track, CUES[i], offset * 1000);
        }
        assertEquals(first, tones.getLast() - flashes.getLast(), 0.08, "cue drift exceeds 80 ms");
    }

    private static List<Double> events(String report, String token) {
        return Pattern.compile(Pattern.quote(token) + "\\s*([0-9.]+)").matcher(report).results()
                .map(m -> Double.parseDouble(m.group(1))).filter(t -> t < SECONDS - 0.5).toList();
    }

    private static long cpu(OperatingSystemMXBean os) {
        if (os == null) return 0;
        return Math.max(0, os.getProcessCpuTime());
    }

    private static long linuxRss(long pid) {
        try (var status = Files.lines(Path.of("/proc", Long.toString(pid), "status"))) {
            return status.filter(line -> line.startsWith("VmRSS:")).findFirst()
                    .map(line -> Long.parseLong(line.trim().split("\\s+")[1])).orElse(-1L);
        } catch (java.io.IOException ignored) {
            return -1;
        }
    }

    private static boolean cue(int unit, int hz) {
        for (int second : CUES) {
            if (unit >= second * hz && unit < second * hz + hz / 5) return true;
        }
        return false;
    }

    private static byte[] tone(int hz) {
        byte[] block = new byte[480 * 4];
        for (int i = 0; i < 480; i++) {
            short value = (short) Math.round(7000 * Math.sin(2 * Math.PI * hz * i / 48000));
            for (int channel = 0; channel < 2; channel++) {
                block[i * 4 + channel * 2] = (byte) value;
                block[i * 4 + channel * 2 + 1] = (byte) (value >> 8);
            }
        }
        return block;
    }

    private static byte[][] cachedScenes() {
        // Ordered distinct textured RGB frames; creation is deliberately excluded
        // from the timed producer and the cycle is synthetic, not gameplay.
        byte[][] frames = new byte[12][SIZE.width() * SIZE.height() * 3];
        for (int i = 0; i < frames.length; i++) fill(frames[i], i, false);
        return frames;
    }

    private static void fill(byte[] rgb, int frame, boolean flash) {
        if (flash) {
            Arrays.fill(rgb, (byte) 255);
            return;
        }
        int pixel = 0;
        for (int y = 0; y < SIZE.height(); y++) {
            for (int x = 0; x < SIZE.width(); x++) {
                int tiles = ((x + frame * 3) / 19 * 37) ^ ((y + frame) / 17 * 59);
                int grain = (x * 131 + y * 113 + tiles * 11) ^ (x * y + frame * 7);
                rgb[pixel++] = (byte) (24 + ((tiles + (grain & 31)) & 127));
                rgb[pixel++] = (byte) (24 + ((tiles * 3 + (grain & 19)) & 127));
                rgb[pixel++] = (byte) (24 + ((tiles * 7 + (grain & 23)) & 127));
            }
        }
    }

    private static void sleepUntil(long deadline) throws InterruptedException {
        long remaining = deadline - System.nanoTime();
        if (remaining > 0) TimeUnit.NANOSECONDS.sleep(remaining);
    }
}
