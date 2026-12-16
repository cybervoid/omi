Temporary self-host Android override, not a Flutter or Omi recorder fork.
The native 9.30.0 PCM callback drains on the main Looper and posts a new
reader on *every* iteration. Zero-byte reads poll continuously. Instead,
read once, queue at most one successor, and back off 10 ms on empty reads.
This affects all Android PCM uses of this engine in the opt-in APK.

Run `python3 app/scripts/pcm_fix/build.py /path/to/android.jar /fresh/maven/repo`
with JDK 21. Set OMI_PCM_REPO to that absolute repo path for the build only.
The script pins the original JitPack AAR, POM and sources by SHA-256, tests
the patched Java source against a fake main queue and microphone, then
replaces only the engine classes. No edits to shared caches. The source is
[Canardoux flutter_sound_core 9.30.0](https://github.com/Canardoux/flutter_sound_core/tree/7036dd1db46a1e7ea610eef947a3a2de1ef4f102);
the patch to FlautoRecorderEngine.java is under the same MPL-2.0 license.
Preserve its license header and provide modified source if distributing.

When Omi adopts a corrected dependency, verify idle CPU, uninterrupted
locked and background capture, stop/restart, and ordered PCM on device.
Then revert the override commit (workflow, Gradle block, this directory).
Do not carry the patch over a version change without a new review.
