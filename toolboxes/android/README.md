# Android toolbox placeholder (not built)

Future on-demand container scope for Android application work:

- pinned JDK, Android command-line tools, platform-tools, build-tools,
  platform SDK, NDK, and Gradle tooling;
- build/unit-test APK workflows inside a separate pinned container.

Not included in the base devbox. Android emulator support is deferred and would
require an explicit `/dev/kvm`/device-passthrough design decision. Build only as
a separate pinned container when needed.
