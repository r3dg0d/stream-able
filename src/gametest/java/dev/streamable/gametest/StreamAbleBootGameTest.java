package dev.streamable.gametest;

import com.mojang.blaze3d.platform.InputConstants;
import dev.streamable.StreamAble;
import dev.streamable.StreamAbleClient;
import dev.streamable.audio.AudioBus;
import dev.streamable.audio.AudioMixer;
import dev.streamable.compositor.GraphicsBackend;
import dev.streamable.config.VideoSettings;
import dev.streamable.ffmpeg.FFmpegProcesses;
import dev.streamable.ffmpeg.VideoEncoder;
import dev.streamable.recording.RecordingController;

import dev.streamable.ui.SourceEditorScreen;
import dev.streamable.ui.studio.StudioScreen;
import dev.streamable.util.ClientGui;
import dev.streamable.video.ScalingMode;
import net.fabricmc.fabric.api.client.gametest.v1.FabricClientGameTest;
import net.fabricmc.fabric.api.client.gametest.v1.context.ClientGameTestContext;
import net.fabricmc.fabric.api.client.gametest.v1.context.TestSingleplayerContext;
import net.minecraft.client.KeyMapping;

import java.io.IOException;
import java.nio.file.Path;
import java.util.List;
import java.util.Locale;
import java.util.regex.Pattern;

/**
 * Boots the mod inside a real client on whichever Minecraft version is being built.
 *
 * <p>Everything here fails only at runtime, never at compile time: the render mixin's
 * target, the mod's shaders and pipeline, key numbering and mouse handling. Each check
 * therefore exercises one of the things that broke when porting to 26.3.</p>
 */
public final class StreamAbleBootGameTest implements FabricClientGameTest {

    @Override
    public void runTest(ClientGameTestContext context) {
        try (TestSingleplayerContext world = context.worldBuilder().create()) {
            context.waitTicks(60);

            // 1. The client booted with every mixin applied (a failed mixin aborts startup, since
            //    defaultRequire is 1) and the render hook is actually firing.
            long frames = context.computeOnClient(mc -> StreamAbleClient.get().framesSeen());
            check(frames > 0, "the GameRenderer mixin never ran (frames seen: " + frames + ")");

            // 2. The backend guard agrees with what the client is really using.
            boolean openGl = context.computeOnClient(mc -> GraphicsBackend.openGlAvailable());
            String problem = context.computeOnClient(mc -> GraphicsBackend.unsupportedReason());
            if (openGl) {
                check(problem == null, "OpenGL is available but Stream-able reports: " + problem);
            } else {
                check(problem != null, "not on OpenGL but no reason was reported to the player");
            }
            System.out.println("[streamable-gametest] backend: " + (openGl ? "OpenGL" : "not OpenGL (Vulkan)")
                    + ", frames seen: " + frames);

            // 3. Key numbering: the Studio key binding, pressed through the game's own input path.
            KeyMapping openStudio = mapping("key.streamable.open_studio");
            context.getInput().pressKey(openStudio);
            context.waitForScreen(StudioScreen.class);
            context.waitTicks(20); // let the rounded-rect pipeline and shaders draw a few frames
            context.takeScreenshot("streamable-studio");

            // 4. The Studio closes with Escape (SDL scancode on 26.3, GLFW code before).
            context.getInput().pressKey(InputConstants.KEY_ESCAPE);
            context.waitFor(mc -> !(ClientGui.screen() instanceof StudioScreen));

            // 5. A second screen with its own pipeline use: the canvas editor.
            KeyMapping editor = mapping("key.streamable.toggle_source_editor");
            context.getInput().pressKey(editor);
            context.waitForScreen(SourceEditorScreen.class);
            context.waitTicks(10);
            context.takeScreenshot("streamable-source-editor");
            context.getInput().pressKey(InputConstants.KEY_ESCAPE); // the editor's documented way out
            context.waitFor(mc -> !(ClientGui.screen() instanceof SourceEditorScreen));

            // Still alive and still rendering after all of that.
            long after = context.computeOnClient(mc -> StreamAbleClient.get().framesSeen());
            check(after > frames, "rendering stopped after opening the screens");

            String recording = System.getenv("STREAMABLE_RECORDING_GAMETEST");
            if ("1".equals(recording) || "long".equals(recording)) {
                check(openGl, "recording acceptance requires the OpenGL backend");
                recordWorld(context, "long".equals(recording));
            }
        }
    }

    private static final List<Integer> TIMING_CUES_SECONDS = List.of(2, 10, 22, 36);
    private static final int LONG_RECORDING_SECONDS = 40;

    private static void recordWorld(ClientGameTestContext context, boolean longRun) {
        context.computeOnClient(mc -> {
            StreamAbleClient client = StreamAbleClient.get();
            var config = client.config();
            config.recording.outputDirectory = "recording-acceptance";
            config.recording.encoder = VideoEncoder.X264.ffmpegName();
            config.recording.fps = 30;
            // Enable the program WAV track; mute all real buses and only
            // feed an owned, synthetic tone into the unused browser bus.
            config.recording.captureGameAudio = true;
            config.recording.separateAudioTracks = false;
            for (AudioBus bus : client.audioMixer().buses()) {
                bus.setMuted(bus.kind() != AudioBus.Kind.BROWSER);
            }
            config.recording.captureMicrophone = false;
            config.recording.captureVoiceChat = false;
            config.recording.diskSpaceBlockPercent = 100;
            config.recording.diskSpaceMinFreeMb = 100;
            config.video.recording.matchCanvas = false;
            config.video.recording.width = 320;
            config.video.recording.height = longRun ? 240 : 180;
            if (longRun) {
                // Letterbox the game so the timing marker sits on a stable
                // black strip, outside both gameplay and the player's HUD.
                config.video.canvasWidth = 640;
                config.video.canvasHeight = 360;
                config.video.canvasInitialised = true;
                config.video.recording.mode = ScalingMode.FIT;
                config.video.watermark.corner = VideoSettings.Watermark.Corner.TOP_LEFT;
                config.video.watermark.text = "SYNC SYNC SYNC";
                config.video.watermark.sizePercent = 6;
                config.video.watermark.opacity = 1;
                config.video.watermark.enabled = false;
                config.video.watermark.onRecording = true;
            }
            check(client.ffmpeg().isAvailable(), "recording acceptance requires FFmpeg");
            return true;
        });

        KeyMapping record = mapping("key.streamable.toggle_recording");
        context.getInput().pressKey(record);
        byte[] tone = syntheticTone();
        if (longRun) {
            int elapsedTicks = 0;
            for (int seconds : TIMING_CUES_SECONDS) {
                int cueTick = seconds * 20;
                context.waitTicks(cueTick - elapsedTicks);
                pulse(context, tone, true, 8);
                elapsedTicks = cueTick + 8;
            }
            context.waitTicks(LONG_RECORDING_SECONDS * 20 - elapsedTicks);
        } else {
            context.waitTicks(12);
            pulse(context, tone, false, 68);
        }
        context.computeOnClient(mc -> {
            RecordingController controller = StreamAbleClient.get().recording();
            check(controller.isRecording(), "F9 did not start recording: " + controller.lastError());
            check(controller.framesSubmitted() > 0, "no frames reached the recording encoder");
            return true;
        });

        context.getInput().pressKey(record);
        context.waitTicks(10);
        Path output = context.computeOnClient(mc -> {
            RecordingController controller = StreamAbleClient.get().recording();
            check(controller.state() == RecordingController.State.IDLE,
                    "F9 did not stop recording: " + controller.state());
            return controller.lastOutputFile();
        });
        check(output != null, "recording did not produce an output");
        try {
            FFmpegProcesses.Result probe = FFmpegProcesses.run(List.of("ffprobe", "-v", "error",
                    "-count_frames", "-select_streams", "v:0", "-show_entries",
                    "stream=codec_name,width,height,nb_read_frames", "-of", "csv=p=0", output.toString()), 15);
            check(probe.exitCode() == 0, "ffprobe could not read recording: " + probe.output());
            String[] fields = probe.output().trim().split(",");
            check(fields.length == 4 && fields[0].equals("h264") && fields[1].equals("320")
                    && fields[2].equals(longRun ? "240" : "180")
                    && Integer.parseInt(fields[3]) >= (longRun ? 1140 : 1),
                    "unexpected recording format: " + probe.output());
            FFmpegProcesses.Result audio = FFmpegProcesses.run(List.of("ffprobe", "-v", "error",
                    "-count_frames", "-select_streams", "a:0", "-show_entries",
                    "stream=codec_name,sample_rate,channels,nb_read_frames", "-of", "csv=p=0", output.toString()), 15);
            String[] fieldsAudio = audio.output().trim().split(",");
            check(audio.exitCode() == 0 && fieldsAudio.length == 4 && fieldsAudio[0].equals("aac")
                            && fieldsAudio[1].equals("48000") && fieldsAudio[2].equals("2")
                            && Integer.parseInt(fieldsAudio[3]) > 0,
                    "recording did not mux decodable AAC: " + audio.output());
            FFmpegProcesses.Result toneLevel = FFmpegProcesses.run(List.of("ffmpeg", "-nostdin",
                    "-i", output.toString(), "-vn", "-af", "bandpass=f=1000:t=h:w=80,volumedetect",
                    "-f", "null", "-"), 15);
            var peak = Pattern.compile("max_volume: (-?[0-9.]+) dB")
                    .matcher(toneLevel.output());
            check(toneLevel.exitCode() == 0 && peak.find() && Double.parseDouble(peak.group(1)) > -25,
                    "1 kHz program tone not present in decoded output: " + toneLevel.output());
            System.out.println("[streamable-gametest] recorded " + output + ": " + probe.output().trim()
                    + "; " + audio.output().trim() + "; tone peak " + peak.group(1) + " dBFS");
            if (longRun) {
                verifyGameplayCues(output);
            }
        } catch (IOException | InterruptedException e) {
            if (e instanceof InterruptedException) {
                Thread.currentThread().interrupt();
            }
            throw new AssertionError("recording acceptance requires ffprobe", e);
        }
    }

    private static void pulse(ClientGameTestContext context, byte[] tone, boolean markVideo, int ticks) {
        for (int tick = 0; tick < ticks; tick++) {
            context.computeOnClient(mc -> {
                StreamAbleClient runtime = StreamAbleClient.get();
                if (markVideo) {
                    runtime.config().video.watermark.enabled = true;
                }
                runtime.audioMixer().submit(AudioBus.Kind.BROWSER, tone, tone.length);
                return true;
            });
            context.waitTicks(1);
        }
        if (markVideo) {
            context.computeOnClient(mc -> {
                StreamAbleClient.get().config().video.watermark.enabled = false;
                return true;
            });
        }
    }

    private static void verifyGameplayCues(Path output) throws IOException, InterruptedException {
        FFmpegProcesses.Result decoded = FFmpegProcesses.run(List.of("ffmpeg", "-nostdin", "-xerror",
                "-i", output.toString(), "-vf", "crop=150:26:0:0,blackdetect=d=0.3:pic_th=0.98:pix_th=0.15",
                "-af", "silencedetect=n=-35dB:d=0.3", "-f", "null", "-"), 20);
        check(decoded.exitCode() == 0, "could not decode gameplay markers: " + decoded.output());
        List<Double> flashes = eventTimes(decoded.output(), "black_end:");
        List<Double> tones = eventTimes(decoded.output(), "silence_end:");
        check(flashes.size() == TIMING_CUES_SECONDS.size() && flashes.size() == tones.size(),
                "missing or extra A/V cue: " + decoded.output());
        double firstOffset = 0;
        double lastOffset = 0;
        for (int i = 0; i < TIMING_CUES_SECONDS.size(); i++) {
            double video = flashes.get(i);
            double tone = tones.get(i);
            double offset = tone - video;
            double expected = TIMING_CUES_SECONDS.get(i);
            check(Math.abs(video - expected) <= 1.0, "unexpected gameplay cue timestamp: " + video);
            check(Math.abs(offset) <= 0.20, "gameplay A/V cue mismatch: " + offset + " seconds");
            if (i == 0) {
                firstOffset = offset;
            }
            lastOffset = offset;
            System.out.printf(Locale.ROOT,
                    "[streamable-gametest] cue expected=%.0fs video=%.6fs audio=%.6fs offset=%+.1fms%n",
                    expected, video, tone, offset * 1000);
        }
        double drift = lastOffset - firstOffset;
        check(Math.abs(drift) <= 0.15, "first-to-last gameplay cue drift: " + drift + " seconds");
        System.out.printf(Locale.ROOT, "[streamable-gametest] first-to-last A/V drift=%+.1fms%n", drift * 1000);
    }

    private static List<Double> eventTimes(String output, String marker) {
        return Pattern.compile(Pattern.quote(marker) + "\\s*([0-9.]+)")
                .matcher(output).results().map(m -> Double.parseDouble(m.group(1)))
                // FFmpeg also closes the terminal black/silent interval at EOF.
                .filter(t -> t < LONG_RECORDING_SECONDS - 1).toList();
    }

    /** One game tick of 1 kHz stereo PCM (exactly 50 cycles, no boundary click). */
    private static byte[] syntheticTone() {
        int frames = AudioMixer.SAMPLE_RATE / 20;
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

    private static KeyMapping mapping(String name) {
        for (KeyMapping m : StreamAble.keyMappings()) {
            if (m.getName().equals(name)) {
                return m;
            }
        }
        throw new AssertionError("no key mapping named " + name);
    }

    private static void check(boolean ok, String message) {
        if (!ok) {
            throw new AssertionError(message);
        }
    }
}
