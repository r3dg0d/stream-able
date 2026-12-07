package dev.streamable.recording;

import java.io.IOException;
import java.nio.file.FileAlreadyExistsException;
import java.nio.file.Files;
import java.nio.file.LinkOption;
import java.nio.file.Path;

/** Allocates one stem for both the video and its audio sidecars. */
record RecordingFiles(String stem, Path video, Path output, Path programAudio, Path microphoneAudio, Path descriptor) {
    static RecordingFiles reserve(Path directory, String timestamp, String extension) throws IOException {
        for (int attempt = 1; ; attempt++) {
            String stem = "stream-able-" + timestamp + (attempt == 1 ? "" : "-" + attempt);
            RecordingFiles files = new RecordingFiles(stem, directory.resolve(stem + "-video." + extension),
                    directory.resolve(stem + "." + extension), directory.resolve(stem + "-audio.wav"),
                    directory.resolve(stem + "-mic.wav"), directory.resolve(stem + ".recovery.json"));
            try {
                // The FFmpeg output starts at this owned placeholder. Reserving it
                // atomically prevents two encoders from selecting the same stem.
                Files.createFile(files.video());
            } catch (FileAlreadyExistsException e) {
                continue;
            }
            // An earlier successful mux can have removed the video-only file.
            // Check the other names after acquiring the reservation, including
            // dangling symlinks, so neither mux nor WAV can overwrite an old file.
            if (exists(files.output()) || exists(files.programAudio()) || exists(files.microphoneAudio())
                    || exists(files.descriptor())) {
                Files.delete(files.video());
                continue;
            }
            return files;
        }
    }

    Path publishRecoveryDescriptor(String extension, boolean microphone) throws IOException {
        Path staging = Files.createTempFile(descriptor.getParent(), ".stream-able-session-", ".tmp");
        try {
            // Only the fixed enum extension and a boolean enter this JSON. The
            // descriptor's own basename determines all sibling filenames.
            Files.writeString(staging, "{\"version\":1,\"video_extension\":\"" + extension
                    + "\",\"microphone\":" + microphone + "}\n");
            Files.createLink(descriptor, staging);
            return descriptor;
        } finally {
            try {
                Files.deleteIfExists(staging);
            } catch (IOException | RuntimeException ignored) {
                // Never hide a retained descriptor or the original failure.
            }
        }
    }

    private static boolean exists(Path path) {
        return Files.exists(path, LinkOption.NOFOLLOW_LINKS);
    }

    void discardEmptyVideo() throws IOException {
        if (Files.exists(video) && Files.size(video) == 0) {
            Files.deleteIfExists(video);
        }
    }
}
