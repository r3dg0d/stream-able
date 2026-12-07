# Standalone native browser and recorder shutdown QA

An offline fixture can check whether the pinned MCEF custom offscreen
browser closes while a real Stream-able recording is stopping. It is not
the Fabric in-game acceptance test and does not require launching
Minecraft or accepting its EULA.

The Project Renaissance workstation fixture is
`evidence/stream-able-mcef-osr-recorder-overlap/run-native.sh`, relative to
the project root. Use the cached, checksum-verified native archive,
cached Java dependencies, FFmpeg, and a disposable private Xvfb session.
The runner verifies isolated network, IPC and PID namespaces, private
home/config/runtime, and no hardware capture or render devices before any
test process. It reads the existing native archive; it does not install or
fetch dependencies.

The fixture should paint a known inline marker in the actual MCEF
`CustomCefBrowserOsr`, hold FFmpeg in the recorder's Stop drain, observe
CEF's browser-close callback and application termination, then release
Stop. A good recorder result decodes all 160 frames and its generated
program AAC track. A successful decode does not clear native startup
errors or prove full in-game integration.

The tested pinned JCEF 146.0.10/Chromium 146.0.7680.179 standalone browser
met those milestones, but JVM diagnostics still reported
`StackOverflowError` during AWT/JNI startup. Treat that as open, not a
clean MCEF release pass. The Minecraft wrapper's texture upload and
shutdown hooks, browser audio capture, and real gameplay are untested
by this fixture.

## Startup diagnosis

A separate JVM integrity-check run stopped in JCEF's native AWT message
loop with an invalid JNI reference. The normal JVM also recorded the
startup stack overflow, although its paint, close and recorder milestones
completed. This narrows the remaining issue to a native startup boundary;
it does not prove that the two reports have the same cause. No
Stream-able lifecycle edit was justified from that evidence.

A cached older Java 25 patch did not reach CEF startup because its
process-local Nix library closure mismatched glibc. It is not a clean
runtime comparison. Keep the gate open and compare a coherent cached
runtime/native-library closure before changing the product or making a
release claim.
