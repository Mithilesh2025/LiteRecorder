# LiteRecorder

A lightweight, low-RAM Windows 11 screen and dual-audio recorder built with Python, CustomTkinter, FFmpeg, and PyAudioWPatch — designed for gaming (e.g., F1 league racing) and general desktop recording.

## Features
- **Zero-Buffer Video Capture:** Streams directly to disk via FFmpeg (`ddagrab` DXGI Desktop Duplication with automatic `gdigrab` fallback).
- **Hardware & Software Encoding:** Uses `h264_nvenc` (`-preset p4`) with automatic fallback to `libx264` (`-preset ultrafast`).
- **Simultaneous System + Mic Audio:** Captures Windows WASAPI loopback (games, Discord, browser) and microphone audio via `pyaudiowpatch` without virtual audio cables, with wall-clock silence padding to prevent A/V drift and live mute toggles.
- **Safe MP4 Finalization:** Stops FFmpeg cleanly via `q` on `stdin` and muxes audio on stop (`-c:v copy -c:a aac -b:a 192k`).
- **Presets & Controls:** `30` / `60` FPS, quality presets (`Low 4Mbps`, `Medium 7Mbps`, `High 12Mbps`), customizable global hotkey (default `F9`), live audio meters, and 7-day auto-cleanup (preserving `KEEP_` files).

## Requirements
- Windows 11 (or Windows 10)
- Python 3.10+
- [FFmpeg](https://ffmpeg.org/) installed in `PATH` (or via WinGet):
  ```powershell
  winget install Gyan.FFmpeg
  ```

## Setup & Run
```powershell
pip install -r requirements.txt
python main.py
```
Or double-click `Launch_LiteRecorder.bat` to start without a console window.

### Install as a Windows 11 Desktop App
Run the installer script to build a standalone `LiteRecorder.exe`, add Start Menu & Desktop shortcuts, and register it in Windows Installed Apps:
```powershell
pip install pyinstaller
.\install_app.ps1
```

## Project Structure
- `main.py` — CustomTkinter dark-mode UI, global hotkey listener, and persistent settings
- `recorder.py` — FFmpeg capability probing, video capture, clean `q` shutdown, and A/V muxing
- `audio.py` — Non-blocking WASAPI loopback and microphone streaming WAV recorder
- `cleanup.py` — 7-day retention cleanup and `KEEP_` file protection helpers
- `requirements.txt` — Python dependencies
