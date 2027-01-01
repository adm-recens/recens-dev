# Media/asset toolbox placeholder (not built)

Future on-demand container scope for image, audio, and video work:

- FFmpeg for conversion, thumbnails, contact sheets, and transcoding;
- ImageMagick for image conversion/composition;
- libwebp/webp tools, exiftool, and image optimizers;
- optional headless Blender/GIMP only if a task explicitly requires them.

Not included in the base devbox. No DaVinci Resolve or GUI/GPU/display
passthrough in the default design. Build only as a separate pinned container
when needed.
