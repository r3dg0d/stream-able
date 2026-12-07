package dev.streamable.recording;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

import java.nio.file.Files;
import java.nio.file.Path;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;

import static org.junit.jupiter.api.Assertions.*;

class RecordingFilesTest {
    private static final String STAMP = "20261202-180000";

    @TempDir Path directory;

    @Test
    void reservesDifferentNamesForConcurrentStartsInTheSameSecond() throws Exception {
        try (var pool = Executors.newFixedThreadPool(2)) {
            var first = pool.submit(() -> RecordingFiles.reserve(directory, STAMP, "mp4"));
            var second = pool.submit(() -> RecordingFiles.reserve(directory, STAMP, "mp4"));
            RecordingFiles a = first.get(5, TimeUnit.SECONDS);
            RecordingFiles b = second.get(5, TimeUnit.SECONDS);

            assertNotEquals(a.video(), b.video());
            assertNotEquals(a.output(), b.output());
            assertNotEquals(a.programAudio(), b.programAudio());
            assertNotEquals(a.microphoneAudio(), b.microphoneAudio());
            assertTrue(Files.isRegularFile(a.video()));
            assertTrue(Files.isRegularFile(b.video()));
        }
    }

    @Test
    void keepsExistingFinishedVideoAndRecoveredAudioSidecars() throws Exception {
        Path output = Files.writeString(directory.resolve("stream-able-" + STAMP + ".mp4"), "original");
        Path audio = Files.writeString(directory.resolve("stream-able-" + STAMP + "-2-audio.wav"), "audio");
        Path mic = Files.writeString(directory.resolve("stream-able-" + STAMP + "-3-mic.wav"), "mic");

        RecordingFiles fresh = RecordingFiles.reserve(directory, STAMP, "mp4");

        assertEquals("stream-able-" + STAMP + "-4", fresh.stem());
        assertEquals("original", Files.readString(output));
        assertEquals("audio", Files.readString(audio));
        assertEquals("mic", Files.readString(mic));
        assertFalse(Files.exists(directory.resolve("stream-able-" + STAMP + "-video.mp4")));
    }

    @Test
    void keepsAnExistingRecoveryDescriptorAcrossReservations() throws Exception {
        var first = RecordingFiles.reserve(directory, STAMP, "mkv");
        Path descriptor = first.publishRecoveryDescriptor("mkv", true);
        assertEquals(first.descriptor(), descriptor);
        assertEquals("{\"version\":1,\"video_extension\":\"mkv\",\"microphone\":true}\n",
                Files.readString(descriptor));
        Files.delete(first.video());

        var second = RecordingFiles.reserve(directory, STAMP, "mkv");
        assertNotEquals(first.stem(), second.stem());
        assertThrows(java.nio.file.FileAlreadyExistsException.class,
                () -> first.publishRecoveryDescriptor("mkv", false));
        assertTrue(Files.readString(first.descriptor()).contains("\"microphone\":true"));
    }

    @Test
    void failedStartupCleanupKeepsAnyVideoAlreadyWritten() throws Exception {
        RecordingFiles empty = RecordingFiles.reserve(directory, STAMP, "mp4");
        RecordingFiles partial = RecordingFiles.reserve(directory, STAMP, "mp4");
        Files.writeString(partial.video(), "recoverable data");

        empty.discardEmptyVideo();
        partial.discardEmptyVideo();

        assertFalse(Files.exists(empty.video()));
        assertEquals("recoverable data", Files.readString(partial.video()));
    }
}
