# LiteRecorder

A lightweight, low-RAM Windows 11 screen and dual-audio recorder built with Python, CustomTkinter, FFmpeg, and PyAudioWPatch — designed for gaming (e.g., F1 league racing) and general desktop recording.

## Download (Windows 11 / 10)
- **[Download LiteRecorder.exe (Latest Release)](https://github.com/Mithilesh2025/LiteRecorder/releases/latest/download/LiteRecorder.exe)**
- **[View All Releases](https://github.com/Mithilesh2025/LiteRecorder/releases)**

> **Prerequisite:** Install [FFmpeg](https://ffmpeg.org/) once via PowerShell if you don't already have it:
> ```powershell
> winget install Gyan.FFmpeg
> ```

## Features
- **3-Tier Adaptive Capture Pipeline:** Automatically picks **Pure GPU Zero-Copy** (`ddagrab` → `h264_nvenc`), **DDA + NVENC** (`ddagrab` → `hwdownload` → `h264_nvenc`), or **GDI Fallback** (`gdigrab` / Window Capture), with an optional **Low-RAM CPU (`libx264`)** mode (~80 MB RAM).
- **Simultaneous System + Mic Audio:** Captures Windows WASAPI loopback (games, Discord, browser) and microphone audio via `pyaudiowpatch` without virtual audio cables, with wall-clock silence padding to prevent A/V drift, live mute toggles, and per-channel gain boost.
- **Safe MP4 Finalization:** Stops FFmpeg cleanly via `q` on `stdin` and muxes audio on stop (`-c:v copy -c:a aac -b:a 192k`).
- **Studio UI & Clip Library:** `30` / `60` FPS, quality presets (`Low 4Mbps`, `Medium 7Mbps`, `High 12Mbps`), customizable global hotkey (default `F9`), `3s` start delay, instant PNG screenshots, live audio meters, and 7-day auto-cleanup (preserving `KEEP_` files).

## Run or Build From Source
```powershell
pip install -r requirements.txt
python main.py
```
Or install locally as a Windows desktop app (Start Menu + Desktop shortcuts):
```powershell
pip install pyinstaller
.\install_app.ps1
```

## Project Structure
- `main.py` — CustomTkinter Studio UI, global hotkey listener, and persistent settings
- `recorder.py` — FFmpeg capability probing, Mode 1→2→3 capture, clean `q` shutdown, and A/V muxing
- `audio.py` — Non-blocking WASAPI loopback and microphone streaming WAV recorder
- `cleanup.py` — 7-day retention cleanup, rename, delete, and `KEEP_` file protection helpers
- `install_app.ps1` — Local Windows installer (builds `--onedir` app + Start Menu / Desktop shortcuts)
- `requirements.txt` — Python dependencies
