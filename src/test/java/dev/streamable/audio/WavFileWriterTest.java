package dev.streamable.audio;

import java.io.IOException;
import java.io.RandomAccessFile;
import java.nio.file.Path;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;

class WavFileWriterTest {
    @TempDir Path directory;

    @Test
    void encodesUnsignedLengthsForMultiHourPcm() throws IOException {
        long payload = 0xffff_ffffL - 39;
        try (var file = new RandomAccessFile(directory.resolve("long.wav").toFile(), "rw")) {
            file.setLength(44 + payload);
            WavFileWriter.patchLengths(file, payload);
            file.seek(4);
            assertEquals(payload + 36, Integer.toUnsignedLong(Integer.reverseBytes(file.readInt())));
            file.seek(40);
            assertEquals(payload, Integer.toUnsignedLong(Integer.reverseBytes(file.readInt())));
        }
    }

    @Test
    void leavesOverflowedLengthsUnfinalizedForRecovery() throws IOException {
        long payload = 0xffff_ffffL - 35;
        try (var file = new RandomAccessFile(directory.resolve("overflow.wav").toFile(), "rw")) {
            file.setLength(44 + payload);
            assertThrows(IOException.class, () -> WavFileWriter.patchLengths(file, payload));
            file.seek(4);
            assertEquals(0, file.readInt());
            file.seek(40);
            assertEquals(0, file.readInt());
        }
    }
}
