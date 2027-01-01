# Optional toolboxes (placeholders)

Toolboxes are **not built or installed by default**. The base devbox intentionally
contains only the pinned opencode toolchain (Node/opencode, Git, Python 3,
Chromium, and static `podman-remote`). Media, image, video, audio, Android, GUI,
and GPU tools are deferred.

When a future task needs one of these capabilities:

- build it into a separate pinned image/container only on request;
- keep it separate from the base devbox image and from application testboxes;
- label and record ownership with the harness installation identity;
- remove only explicitly owned toolbox resources;
- never mount host binaries, host home, GUI/display sockets, GPU/device nodes,
  or other host productive applications by default;
- get explicit approval for any emulator/KVM, GPU, display, or proprietary GUI
  requirement.

Placeholders in this directory document intended scope only. They are not built
by `recens up`, `recens build`, or the devbox Containerfile.

- [`media/README.md`](media/README.md) — image/audio/video processing.
- [`android/README.md`](android/README.md) — Android app builds and tests.
