# YouTube Audio Extractor

[![Release](https://img.shields.io/github/v/release/jeonghyoan/youtube-audio-extractor)](https://github.com/jeonghyoan/youtube-audio-extractor/releases/latest)
[![Downloads](https://img.shields.io/github/downloads/jeonghyoan/youtube-audio-extractor/total)](https://github.com/jeonghyoan/youtube-audio-extractor/releases)
[![License](https://img.shields.io/github/license/jeonghyoan/youtube-audio-extractor)](LICENSE)
![Platform](https://img.shields.io/badge/platform-Windows-0078D6)
![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)

Extract audio from YouTube videos and playlists. Runs locally as a single Windows exe.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshot-dark.png">
  <img src="docs/screenshot-light.png" alt="Screenshot">
</picture>

## Download

Get `YouTubeAudioExtractor.exe` from [Releases](https://github.com/jeonghyoan/youtube-audio-extractor/releases/latest) and run it. The exe is unsigned, so SmartScreen may warn on first launch.

## Features

- M4A, MP3, Opus and WAV output
- Whole playlists or selected videos, 4 downloads in parallel
- Live progress with ETA
- Bundled yt-dlp updates itself on startup

## Build from source

Requires Python 3.10+ and `yt-dlp`, `ffmpeg`, `ffprobe`, `deno` on PATH.

```
python app.py                              # run
pip install pyinstaller pillow && python build.py   # build exe
```

## License

[MIT](LICENSE). The exe bundles FFmpeg (GPLv3), yt-dlp and Deno; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

Respect YouTube's Terms of Service and copyright.
