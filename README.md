# youtube-audio-extractor

A small local web app for extracting audio from YouTube videos and playlists. Windows, single exe, runs entirely on your machine.

## Features

- M4A, MP3, Opus, WAV output (M4A/Opus are saved without re-encoding)
- Playlists: download all or pick specific videos
- 4 parallel downloads, skips files that already exist
- Progress, ETA and speed while downloading
- Retries transient errors (e.g. HTTP 403)
- Updates the bundled yt-dlp on startup

## Usage

Download `YouTubeAudioExtractor.exe` from [Releases](../../releases) and run it. It opens `http://127.0.0.1:8765` in your browser.

Files are saved to `Downloads\YouTube Audio` by default; this can be changed in the app. Settings and the bundled tools live in `%LOCALAPPDATA%\YTAudio`.

The exe is unsigned, so SmartScreen may warn on first launch (More info → Run anyway).

## Running from source

Requires Python 3.10+ and `yt-dlp`, `ffmpeg`, `ffprobe` and `deno` on PATH. No Python dependencies.

```
python app.py
```

## Building

```
pip install pyinstaller pillow
python build.py
```

Bundles the tools found on PATH into `dist\YouTubeAudioExtractor.exe`.

## Notes

The server only listens on localhost. You are responsible for complying with YouTube's Terms of Service and copyright law.

## License

MIT. The exe bundles FFmpeg (GPLv3), yt-dlp (Unlicense) and Deno (MIT); see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
