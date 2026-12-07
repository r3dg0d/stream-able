# Optional local browser recording QA fixture

This fixture is off by default. It changes neither the mod nor the Fabric
game test and does not start a browser, game, device, account or service.
It can be used unchanged with the 26.2 v1.4.2 control and a candidate.

Generate a fresh standalone page in the disposable test environment:

```sh
python3 scripts/browser-recording-qa.py make-page ./browser-qa.html
```

The page uses only inline CSS/JavaScript and an embedded nonempty WAV.
Its 96×64 four-color marker starts in the page's top-left corner. A
**Play offline QA tones** click uses the browser's own AudioContext for
997 Hz, then a distinct HTML Audio element with 1511 Hz PCM, separated by a
pause. It requires an actual browser click; generating the page is not a
playback or recording test.

Only after establishing an authorized, private offline game test:

1. In Studio **Sources**, add a normal browser source and use the absolute
   `file:` URI to the generated page. Use a source viewport large enough
   for the marker and button. Position its unscaled 96×64 marker at a
   known integer pixel location in the recorded output. Prefer matching
   canvas/recording sizes, 100% browser zoom and no transform or crop.
2. Select the browser source's **Recording & stream only** audio mode; do
   not start streaming. Mute game, microphone and voice-chat inputs;
   leave the Browser Sources bus in the recorder program mix. Do not
   substitute direct PCM mixer injection for a browser-origin test.
3. Start an ordinary recording, enter **Interact** in the F7 source
   editor, click the fixture once, wait for **Both QA tones played**, then
   Stop. Record logs showing the source/page/tap path as well as the
   resulting short clip. Repeat the identical harness on each revision.
4. Run the independent checker on that clip (defaults assume origin and
   first audio track; provide output-pixel coordinates when different):

   ```sh
   python3 scripts/browser-recording-qa.py check ./short-recording.mp4 --x 0 --y 0
   ```

The checker reads one local MP4/MKV up to 90 seconds, requires the
four distinct colors in the expected crop, and detects separated
997 Hz and 1511 Hz episodes in decoded PCM. It does not overwrite input
or verify browser provenance, exact sync, shutdown, absence of all other
audio, or complete game correctness. For a release A/B, a checked clip
must be tied to the actual in-game browser path and an independently
authorized environment. An FFmpeg-generated positive reference verifies
only the checker, not MCEF or Minecraft behavior.

Offline synthetic controls: `python3 scripts/test_browser_recording_qa.py -v`
with FFmpeg/ffprobe and libx264, in a private isolated test environment.
