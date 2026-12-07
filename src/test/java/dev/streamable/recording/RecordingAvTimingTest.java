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

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Arrays;
import java.util.List;
import java.util.Locale;
import java.util.concurrent.TimeUnit;
import java.util.regex.Pattern;

import static org.junit.jupiter.api.Assertions.*;
import static org.junit.jupiter.api.Assumptions.assumeTrue;

/** Real-time capture through the mixer, controller, FFmpeg writer and final mux. */
@EnabledIfEnvironmentVariable(named = "STREAMABLE_AV_TIMING", matches = "1")
@Timeout(70)
class RecordingAvTimingTest {
    private static final Resolution SIZE = new Resolution(160, 96);
    private static final int FPS = 20;
    private static final int SECONDS = 24;
    private static final int TICKS_PER_SECOND = 100;
    private static final int TICKS_PER_FRAME = TICKS_PER_SECOND / FPS;
    private static final int CUE_TICKS = 20; // 200 ms; edges align with both clocks
    private static final List<Integer> CUES = List.of(1, 7, 15, 22);
    private static final double MAX_CUE_ERROR = 0.12;
    private static final double MAX_DRIFT = 0.08;

    @TempDir Path directory;

    @Test
    void authenticRecordingKeepsEarlyAndLateToneFlashCuesTogether() throws Exception {
        FFmpegManager ffmpeg = new FFmpegManager();
        assumeTrue(ffmpeg.isAvailable(), "requires FFmpeg");
        try {
            assumeTrue(FFmpegProcesses.run(List.of("ffprobe", "-version"), 10).exitCode() == 0,
                    "requires ffprobe");
        } catch (IOException missing) {
            assumeTrue(false, "requires ffprobe: " + missing);
        }
        FFmpegCapabilityProbe probe = new FFmpegCapabilityProbe(ffmpeg);
        assumeTrue(probe.isUsable(VideoEncoder.X264), "requires FFmpeg with libx264");

        AudioMixer mixer = new AudioMixer();
        RecordingController recorder = new RecordingController(ffmpeg, probe, directory, mixer);
        RecordingSettings settings = new RecordingSettings();
        settings.encoder = VideoEncoder.X264.ffmpegName();
        settings.fps = FPS;
        settings.captureGameAudio = true; // enables the WAV; no capture device is instantiated
        settings.captureVoiceChat = false;
        settings.captureMicrophone = false;
        settings.diskSpaceBlockPercent = 100;
        settings.diskSpaceMinFreeMb = 100;

        FrameBufferPool pool = new FrameBufferPool(SIZE.width() * SIZE.height() * 3, 24);
        byte[] tone = toneBlock();
        byte[] silence = new byte[tone.length];
        mixer.start();
        try {
            assertNull(recorder.start(settings, SIZE));
            long start = System.nanoTime();
            for (int tick = 0; tick < SECONDS * TICKS_PER_SECOND; tick++) {
                // Absolute deadlines avoid accumulating scheduler jitter in the fixture.
                sleepUntil(start + tick * 10_000_000L);
                boolean cue = isCue(tick);
                mixer.submit(AudioBus.Kind.BROWSER, cue ? tone : silence, tone.length);
                if (tick % TICKS_PER_FRAME == 0) {
                    var frame = pool.acquire(System.nanoTime());
                    assertNotNull(frame, "RGB fixture could not keep up");
                    try {
                        Arrays.fill(frame.data(), (byte) (cue ? 255 : 0));
                        recorder.submitFrame(frame, 1);
                    } finally {
                        frame.release();
                    }
                }
            }
            sleepUntil(start + SECONDS * 1_000_000_000L);
            Path clip = recorder.stop();
            assertNotNull(clip);
            verifyCues(clip);
        } finally {
            recorder.stop();
            mixer.stop();
        }
    }

    private static boolean isCue(int tick) {
        return CUES.stream().anyMatch(second -> tick >= second * TICKS_PER_SECOND
                && tick < second * TICKS_PER_SECOND + CUE_TICKS);
    }

    /** 10 ms with ten complete 1 kHz periods, stereo PCM s16le. */
    private static byte[] toneBlock() {
        int frames = AudioMixer.SAMPLE_RATE / TICKS_PER_SECOND;
        byte[] pcm = new byte[frames * AudioMixer.CHANNELS * AudioMixer.BYTES_PER_SAMPLE];
        for (int frame = 0; frame < frames; frame++) {
            short sample = (short) Math.round(7000 * Math.sin(2 * Math.PI * 1000 * frame / AudioMixer.SAMPLE_RATE));
            for (int channel = 0; channel < AudioMixer.CHANNELS; channel++) {
                int index = (frame * AudioMixer.CHANNELS + channel) * AudioMixer.BYTES_PER_SAMPLE;
                pcm[index] = (byte) sample;
                pcm[index + 1] = (byte) (sample >> 8);
            }
        }
        return pcm;
    }

    private static void verifyCues(Path clip) throws Exception {
        FFmpegProcesses.Result decoded = FFmpegProcesses.run(List.of(
                "ffmpeg", "-nostdin", "-xerror", "-i", clip.toString(),
                "-vf", "blackdetect=d=0.3:pix_th=0.1", "-af", "silencedetect=n=-35dB:d=0.3",
                "-f", "null", "-"), 20);
        assertEquals(0, decoded.exitCode(), decoded.output());
        List<Double> flashes = eventTimes(decoded.output(), "black_end:");
        List<Double> tones = eventTimes(decoded.output(), "silence_end:");
        assertEquals(CUES.size(), flashes.size(), decoded.output());
        assertEquals(CUES.size(), tones.size(), decoded.output());

        var report = new StringBuilder("cue_seconds,video_flash_s,audio_tone_s,audio_minus_video_s\n");
        for (int i = 0; i < CUES.size(); i++) {
            double expected = CUES.get(i);
            assertEquals(expected, flashes.get(i), 0.5 / FPS, "wrong decoded video cue");
            double offset = tones.get(i) - flashes.get(i);
            assertEquals(0.0, offset, MAX_CUE_ERROR, "A/V cue exceeds sync tolerance at " + expected);
            report.append(String.format(Locale.ROOT, "%.0f,%.6f,%.6f,%+.6f%n",
                    expected, flashes.get(i), tones.get(i), offset));
        }
        double drift = (tones.getLast() - flashes.getLast()) - (tones.getFirst() - flashes.getFirst());
        assertEquals(0.0, drift, MAX_DRIFT, "start-to-end drift exceeded tolerance");
        System.out.print(report);
        String evidencePath = System.getenv("STREAMABLE_AV_TIMING_EVIDENCE");
        if (evidencePath != null && !evidencePath.isBlank()) {
            Path evidence = Path.of(evidencePath);
            Files.createDirectories(evidence);
            Files.copy(clip, evidence.resolve("synthetic-av-timing.mp4"));
            Files.writeString(evidence.resolve("cue-timing.csv"), report);
        }
    }

    private static List<Double> eventTimes(String output, String marker) {
        // Both filters also report a trailing interval ending at EOF. Ignore
        // that bookkeeping event; the last real cue occurs at 22 seconds.
        return Pattern.compile(Pattern.quote(marker) + "\\s*([0-9.]+)")
                .matcher(output).results().map(m -> Double.parseDouble(m.group(1)))
                .filter(t -> t < SECONDS - 0.5).toList();
    }

    private static void sleepUntil(long deadline) throws InterruptedException {
        long remaining = deadline - System.nanoTime();
        if (remaining > 0) {
            TimeUnit.NANOSECONDS.sleep(remaining);
        }
    }
}
