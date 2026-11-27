"""Lightweight Windows 11 Screen & Audio Recorder UI (CustomTkinter)."""

from __future__ import annotations

import ctypes
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import shutil
import threading
import tkinter as tk
from tkinter import filedialog, messagebox

import customtkinter as ctk
from pynput import keyboard

from audio import AudioDevice, list_wasapi_devices
from cleanup import (
    cleanup_old_recordings,
    delete_recording,
    format_size,
    list_recent_recordings,
    toggle_protect_recording,
)
from recorder import (
    QUALITY_PRESETS,
    FFmpegCapabilities,
    RecorderState,
    ScreenRecorder,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

CONFIG_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "LiteScreenRecorder"
CONFIG_PATH = CONFIG_DIR / "settings.json"
DEFAULT_OUTPUT_DIR = Path.home() / "Videos" / "ScreenRecordings"

NONE_DEVICE_LABEL = "None (Disabled)"
HOTKEY_OPTIONS = ["F8", "F9", "F10", "F11", "F12", "Ctrl+Shift+R", "Alt+F9"]

# Modern dark telemetry / gaming palette
COLOR_BG = "#0D1017"
COLOR_CARD = "#161B26"
COLOR_CARD_ALT = "#1E2534"
COLOR_BORDER = "#273043"
COLOR_TEXT_MAIN = "#F3F4F6"
COLOR_TEXT_DIM = "#94A3B8"
COLOR_IDLE = "#334155"
COLOR_RECORDING = "#E11D48"
COLOR_RECORDING_HOVER = "#BE123C"
COLOR_FINALIZING = "#D97706"
COLOR_ACCENT = "#2563EB"
COLOR_ACCENT_HOVER = "#1D4ED8"
COLOR_SUCCESS = "#10B981"
COLOR_PROTECTED = "#F59E0B"


def _normalize_hotkey_to_pynput(hotkey_str: str) -> str:
    """Convert a human-readable hotkey like 'F9' or 'Ctrl+Shift+R' into pynput format."""
    parts = [part.strip().lower() for part in hotkey_str.split("+") if part.strip()]
    mapped: list[str] = []
    modifier_map = {
        "ctrl": "<ctrl>",
        "control": "<ctrl>",
        "shift": "<shift>",
        "alt": "<alt>",
    }
    for part in parts:
        if part in modifier_map:
            mapped.append(modifier_map[part])
        elif part.startswith("f") and part[1:].isdigit():
            mapped.append(f"<{part}>")
        elif len(part) == 1:
            mapped.append(part)
        else:
            mapped.append(f"<{part}>")
    return "+".join(mapped)


def _truncate_path(path: Path, max_len: int = 34) -> str:
    text = str(path)
    if len(text) <= max_len:
        return text
    return "..." + text[-(max_len - 3) :]


def _apply_win11_dark_titlebar(window: tk.Tk) -> None:
    """Apply native Windows 11 dark titlebar & matching caption color (zero overhead)."""
    if os.name != "nt":
        return
    try:
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id()) or window.winfo_id()
        dwmapi = ctypes.windll.dwmapi
        dark_mode = ctypes.c_int(1)
        dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark_mode), ctypes.sizeof(dark_mode))
        # COLORREF is 0x00BBGGRR for #0D1017
        caption_color = ctypes.c_int(0x0017100D)
        dwmapi.DwmSetWindowAttribute(
            hwnd, 35, ctypes.byref(caption_color), ctypes.sizeof(caption_color)
        )
    except Exception:
        pass


def _create_app_icon() -> tk.PhotoImage:
    """Build a crisp 32x32 in-memory app icon without extra disk assets."""
    size = 32
    icon = tk.PhotoImage(width=size, height=size)
    bg_row = "{" + " ".join([COLOR_CARD] * size) + "}"
    icon.put(" ".join([bg_row] * size))
    cx = cy = 15.5
    for y in range(size):
        for x in range(size):
            dist_sq = (x - cx) ** 2 + (y - cy) ** 2
            if dist_sq <= 6.5**2:
                icon.put(COLOR_RECORDING, (x, y))
            elif 9.5**2 <= dist_sq <= 11.2**2:
                icon.put(COLOR_BORDER, (x, y))
    return icon


class ScreenRecorderApp(ctk.CTk):
    """Main desktop application window."""

    def __init__(self) -> None:
        super().__init__()
        self.title("LiteRecorder")
        self.geometry("760x620")
        self.minsize(720, 580)
        self.configure(fg_color=COLOR_BG)
        self._app_icon = _create_app_icon()
        self.iconphoto(False, self._app_icon)
        self._pulse_on = True

        self._settings = self._load_settings()
        self._output_dir = Path(self._settings.get("output_dir", str(DEFAULT_OUTPUT_DIR)))
        try:
            self._output_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            self._output_dir = Path(__file__).resolve().parent / "Recordings"
            self._output_dir.mkdir(parents=True, exist_ok=True)

        self._loopback_devices: list[AudioDevice] = []
        self._mic_devices: list[AudioDevice] = []
        self._sys_map: dict[str, AudioDevice | None] = {}
        self._mic_map: dict[str, AudioDevice | None] = {}

        self._recorder = ScreenRecorder()
        self._hotkey_listener: keyboard.GlobalHotKeys | None = None
        self._capturing_hotkey = False
        self._closing = False

        self._build_ui()
        self._load_audio_devices()
        self._apply_startup_cleanup()
        self._refresh_recent_recordings()
        self._update_capability_banner()
        self._restart_hotkey_listener()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(50, lambda: _apply_win11_dark_titlebar(self))
        self.after(400, self._poll_live_stats)

    # ------------------------------------------------------------------ #
    # Settings persistence
    # ------------------------------------------------------------------ #
    def _load_settings(self) -> dict:
        if CONFIG_PATH.is_file():
            try:
                return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {}

    def _save_settings(self) -> None:
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            data = {
                "output_dir": str(self._output_dir),
                "fps": self._fps_var.get(),
                "quality": self._quality_var.get(),
                "auto_cleanup": bool(self._cleanup_var.get()),
                "hotkey_enabled": bool(self._hotkey_enabled_var.get()),
                "hotkey": self._hotkey_var.get(),
                "sys_device": self._sys_var.get(),
                "mic_device": self._mic_var.get(),
                "sys_muted": bool(self._sys_muted_var.get()),
                "mic_muted": bool(self._mic_muted_var.get()),
            }
            CONFIG_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.debug("Could not save settings: %s", exc)

    # ------------------------------------------------------------------ #
    # UI Construction
    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(3, weight=1)

        # 1. Top Header Bar
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=18, pady=(14, 6))
        header.grid_columnconfigure(0, weight=1)

        brand_row = ctk.CTkFrame(header, fg_color="transparent")
        brand_row.grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            brand_row,
            text="LiteRecorder",
            font=ctk.CTkFont(size=22, weight="bold"),
            text_color=COLOR_TEXT_MAIN,
        ).pack(side="left")

        self._cap_pill = ctk.CTkLabel(
            brand_row,
            text="Probing FFmpeg...",
            font=ctk.CTkFont(size=11, weight="bold"),
            fg_color=COLOR_CARD_ALT,
            text_color=COLOR_TEXT_DIM,
            corner_radius=10,
            padx=10,
            pady=3,
        )
        self._cap_pill.pack(side="left", padx=(12, 0))

        self._status_badge = ctk.CTkLabel(
            header,
            text="● IDLE",
            font=ctk.CTkFont(size=12, weight="bold"),
            fg_color=COLOR_IDLE,
            text_color="#FFFFFF",
            corner_radius=14,
            padx=14,
            pady=5,
        )
        self._status_badge.grid(row=0, column=1, sticky="e")

        # 2. Hero Recording Control Bar
        hero = ctk.CTkFrame(
            self,
            fg_color=COLOR_CARD,
            corner_radius=12,
            border_width=1,
            border_color=COLOR_BORDER,
        )
        hero.grid(row=1, column=0, sticky="ew", padx=18, pady=6)
        hero.grid_columnconfigure(0, weight=1)

        left_metrics = ctk.CTkFrame(hero, fg_color="transparent")
        left_metrics.grid(row=0, column=0, sticky="w", padx=18, pady=12)

        timer_row = ctk.CTkFrame(left_metrics, fg_color="transparent")
        timer_row.pack(anchor="w")
        self._timer_label = ctk.CTkLabel(
            timer_row,
            text="00:00:00",
            font=ctk.CTkFont(family="Consolas", size=34, weight="bold"),
            text_color=COLOR_TEXT_MAIN,
        )
        self._timer_label.pack(side="left")

        self._size_label = ctk.CTkLabel(
            timer_row,
            text="0 B",
            font=ctk.CTkFont(size=13, weight="bold"),
            fg_color=COLOR_CARD_ALT,
            text_color=COLOR_TEXT_DIM,
            corner_radius=8,
            padx=10,
            pady=3,
        )
        self._size_label.pack(side="left", padx=(14, 0), pady=(4, 0))

        self._summary_label = ctk.CTkLabel(
            left_metrics,
            text="Ready • 60 FPS • Medium 7Mbps",
            font=ctk.CTkFont(size=12),
            text_color=COLOR_TEXT_DIM,
        )
        self._summary_label.pack(anchor="w", pady=(2, 0))

        self._record_btn = ctk.CTkButton(
            hero,
            text="●  Start Recording",
            width=210,
            height=50,
            corner_radius=10,
            font=ctk.CTkFont(size=15, weight="bold"),
            fg_color=COLOR_RECORDING,
            hover_color=COLOR_RECORDING_HOVER,
            command=self.toggle_recording,
        )
        self._record_btn.grid(row=0, column=1, sticky="e", padx=18, pady=12)

        # 3. Two-Column Configuration Grid (Audio | Capture Settings)
        mid_grid = ctk.CTkFrame(self, fg_color="transparent")
        mid_grid.grid(row=2, column=0, sticky="ew", padx=18, pady=4)
        mid_grid.grid_columnconfigure(0, weight=1, uniform="col")
        mid_grid.grid_columnconfigure(1, weight=1, uniform="col")

        self._build_audio_card(mid_grid)
        self._build_settings_card(mid_grid)

        # 4. Recent Recordings Panel
        recent_card = ctk.CTkFrame(
            self,
            fg_color=COLOR_CARD,
            corner_radius=12,
            border_width=1,
            border_color=COLOR_BORDER,
        )
        recent_card.grid(row=3, column=0, sticky="nsew", padx=18, pady=(6, 10))
        recent_card.grid_columnconfigure(0, weight=1)
        recent_card.grid_rowconfigure(1, weight=1)

        rec_hdr = ctk.CTkFrame(recent_card, fg_color="transparent")
        rec_hdr.grid(row=0, column=0, sticky="ew", padx=14, pady=(10, 4))
        rec_hdr.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            rec_hdr,
            text="Recent Recordings",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=COLOR_TEXT_MAIN,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            rec_hdr,
            text="Star to protect from 7-day auto-cleanup",
            font=ctk.CTkFont(size=11),
            text_color=COLOR_TEXT_DIM,
        ).grid(row=0, column=1, sticky="e", padx=(0, 10))
        ctk.CTkButton(
            rec_hdr,
            text="Refresh",
            width=70,
            height=24,
            font=ctk.CTkFont(size=11),
            fg_color=COLOR_CARD_ALT,
            hover_color="#2A3347",
            command=self._refresh_recent_recordings,
        ).grid(row=0, column=2, sticky="e")

        self._recent_scroll = ctk.CTkScrollableFrame(
            recent_card, fg_color=COLOR_BG, corner_radius=8
        )
        self._recent_scroll.grid(row=1, column=0, sticky="nsew", padx=14, pady=(2, 12))
        self._recent_scroll.grid_columnconfigure(0, weight=1)

        # 5. Footer Status Line
        self._footer_label = ctk.CTkLabel(
            self,
            text="Ready",
            font=ctk.CTkFont(size=11),
            text_color=COLOR_TEXT_DIM,
            anchor="w",
        )
        self._footer_label.grid(row=4, column=0, sticky="ew", padx=20, pady=(0, 8))

    def _build_audio_card(self, parent: ctk.CTkFrame) -> None:
        audio_card = ctk.CTkFrame(
            parent,
            fg_color=COLOR_CARD,
            corner_radius=12,
            border_width=1,
            border_color=COLOR_BORDER,
        )
        audio_card.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        audio_card.grid_columnconfigure(0, weight=1)

        hdr = ctk.CTkFrame(audio_card, fg_color="transparent")
        hdr.grid(row=0, column=0, sticky="ew", padx=14, pady=(10, 6))
        hdr.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            hdr,
            text="Audio Mix (WASAPI)",
            font=ctk.CTkFont(size=13, weight="bold"),
        ).grid(row=0, column=0, sticky="w")
        self._refresh_audio_btn = ctk.CTkButton(
            hdr,
            text="Refresh",
            width=68,
            height=24,
            font=ctk.CTkFont(size=11),
            fg_color=COLOR_CARD_ALT,
            hover_color="#2A3347",
            command=self._load_audio_devices,
        )
        self._refresh_audio_btn.grid(row=0, column=1, sticky="e")

        # System Audio Block
        sys_hdr = ctk.CTkFrame(audio_card, fg_color="transparent")
        sys_hdr.grid(row=1, column=0, sticky="ew", padx=14, pady=(2, 2))
        sys_hdr.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            sys_hdr, text="System Audio (Loopback)", font=ctk.CTkFont(size=12), text_color=COLOR_TEXT_DIM
        ).grid(row=0, column=0, sticky="w")

        self._sys_muted_var = ctk.BooleanVar(value=bool(self._settings.get("sys_muted", False)))
        self._sys_mute_btn = ctk.CTkSwitch(
            sys_hdr,
            text="Muted" if self._sys_muted_var.get() else "Active",
            variable=self._sys_muted_var,
            width=74,
            font=ctk.CTkFont(size=11),
            progress_color=COLOR_RECORDING,
            command=self._on_sys_mute_toggle,
        )
        self._sys_mute_btn.grid(row=0, column=1, sticky="e")

        self._sys_var = ctk.StringVar(value=NONE_DEVICE_LABEL)
        self._sys_menu = ctk.CTkOptionMenu(
            audio_card,
            variable=self._sys_var,
            values=[NONE_DEVICE_LABEL],
            fg_color=COLOR_CARD_ALT,
            button_color="#283144",
            height=30,
            command=lambda _: self._save_settings(),
        )
        self._sys_menu.grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 4))

        self._sys_meter = ctk.CTkProgressBar(
            audio_card,
            height=4,
            corner_radius=2,
            fg_color=COLOR_BG,
            progress_color=COLOR_SUCCESS,
        )
        self._sys_meter.set(0.0)
        self._sys_meter.grid(row=3, column=0, sticky="ew", padx=14, pady=(0, 10))

        # Microphone Block
        mic_hdr = ctk.CTkFrame(audio_card, fg_color="transparent")
        mic_hdr.grid(row=4, column=0, sticky="ew", padx=14, pady=(2, 2))
        mic_hdr.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            mic_hdr, text="Microphone", font=ctk.CTkFont(size=12), text_color=COLOR_TEXT_DIM
        ).grid(row=0, column=0, sticky="w")

        self._mic_muted_var = ctk.BooleanVar(value=bool(self._settings.get("mic_muted", False)))
        self._mic_mute_btn = ctk.CTkSwitch(
            mic_hdr,
            text="Muted" if self._mic_muted_var.get() else "Active",
            variable=self._mic_muted_var,
            width=74,
            font=ctk.CTkFont(size=11),
            progress_color=COLOR_RECORDING,
            command=self._on_mic_mute_toggle,
        )
        self._mic_mute_btn.grid(row=0, column=1, sticky="e")

        self._mic_var = ctk.StringVar(value=NONE_DEVICE_LABEL)
        self._mic_menu = ctk.CTkOptionMenu(
            audio_card,
            variable=self._mic_var,
            values=[NONE_DEVICE_LABEL],
            fg_color=COLOR_CARD_ALT,
            button_color="#283144",
            height=30,
            command=lambda _: self._save_settings(),
        )
        self._mic_menu.grid(row=5, column=0, sticky="ew", padx=14, pady=(0, 4))

        self._mic_meter = ctk.CTkProgressBar(
            audio_card,
            height=4,
            corner_radius=2,
            fg_color=COLOR_BG,
            progress_color=COLOR_SUCCESS,
        )
        self._mic_meter.set(0.0)
        self._mic_meter.grid(row=6, column=0, sticky="ew", padx=14, pady=(0, 12))

    def _build_settings_card(self, parent: ctk.CTkFrame) -> None:
        settings_card = ctk.CTkFrame(
            parent,
            fg_color=COLOR_CARD,
            corner_radius=12,
            border_width=1,
            border_color=COLOR_BORDER,
        )
        settings_card.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
        settings_card.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            settings_card,
            text="Video & Output",
            font=ctk.CTkFont(size=13, weight="bold"),
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=14, pady=(10, 6))

        # FPS + Quality
        ctk.CTkLabel(settings_card, text="FPS", font=ctk.CTkFont(size=12), text_color=COLOR_TEXT_DIM).grid(
            row=1, column=0, sticky="w", padx=(14, 8), pady=4
        )
        fps_default = str(self._settings.get("fps", "60"))
        if fps_default not in ("30", "60"):
            fps_default = "60"
        self._fps_var = ctk.StringVar(value=fps_default)
        self._fps_seg = ctk.CTkSegmentedButton(
            settings_card,
            values=["30", "60"],
            variable=self._fps_var,
            height=28,
            command=lambda _: self._on_capture_setting_changed(),
        )
        self._fps_seg.grid(row=1, column=1, sticky="ew", padx=(0, 14), pady=4)

        ctk.CTkLabel(settings_card, text="Bitrate", font=ctk.CTkFont(size=12), text_color=COLOR_TEXT_DIM).grid(
            row=2, column=0, sticky="w", padx=(14, 8), pady=4
        )
        quality_default = self._settings.get("quality", "Medium 7Mbps")
        if quality_default not in QUALITY_PRESETS:
            quality_default = "Medium 7Mbps"
        self._quality_var = ctk.StringVar(value=quality_default)
        self._quality_menu = ctk.CTkOptionMenu(
            settings_card,
            variable=self._quality_var,
            values=list(QUALITY_PRESETS.keys()),
            height=28,
            fg_color=COLOR_CARD_ALT,
            button_color="#283144",
            command=lambda _: self._on_capture_setting_changed(),
        )
        self._quality_menu.grid(row=2, column=1, sticky="ew", padx=(0, 14), pady=4)

        # Hotkey
        ctk.CTkLabel(settings_card, text="Hotkey", font=ctk.CTkFont(size=12), text_color=COLOR_TEXT_DIM).grid(
            row=3, column=0, sticky="w", padx=(14, 8), pady=4
        )
        hk_row = ctk.CTkFrame(settings_card, fg_color="transparent")
        hk_row.grid(row=3, column=1, sticky="ew", padx=(0, 14), pady=4)
        hk_row.grid_columnconfigure(1, weight=1)

        self._hotkey_enabled_var = ctk.BooleanVar(
            value=bool(self._settings.get("hotkey_enabled", True))
        )
        self._hotkey_switch = ctk.CTkSwitch(
            hk_row,
            text="",
            variable=self._hotkey_enabled_var,
            width=42,
            command=self._on_hotkey_changed,
        )
        self._hotkey_switch.grid(row=0, column=0, sticky="w")

        hk_default = self._settings.get("hotkey", "F9")
        hotkey_values = list(HOTKEY_OPTIONS)
        if hk_default not in hotkey_values:
            hotkey_values.insert(0, hk_default)
        self._hotkey_var = ctk.StringVar(value=hk_default)
        self._hotkey_menu = ctk.CTkOptionMenu(
            hk_row,
            variable=self._hotkey_var,
            values=hotkey_values,
            height=28,
            fg_color=COLOR_CARD_ALT,
            button_color="#283144",
            command=lambda _: self._on_hotkey_changed(),
        )
        self._hotkey_menu.grid(row=0, column=1, sticky="ew", padx=(4, 6))

        self._bind_hotkey_btn = ctk.CTkButton(
            hk_row,
            text="Set",
            width=48,
            height=28,
            fg_color=COLOR_CARD_ALT,
            hover_color="#2A3347",
            command=self._begin_hotkey_capture,
        )
        self._bind_hotkey_btn.grid(row=0, column=2, sticky="e")

        # Output Folder
        ctk.CTkLabel(settings_card, text="Folder", font=ctk.CTkFont(size=12), text_color=COLOR_TEXT_DIM).grid(
            row=4, column=0, sticky="w", padx=(14, 8), pady=4
        )
        folder_row = ctk.CTkFrame(settings_card, fg_color="transparent")
        folder_row.grid(row=4, column=1, sticky="ew", padx=(0, 14), pady=4)
        folder_row.grid_columnconfigure(0, weight=1)

        self._folder_label = ctk.CTkLabel(
            folder_row,
            text=_truncate_path(self._output_dir, 24),
            font=ctk.CTkFont(size=11),
            text_color=COLOR_TEXT_DIM,
            anchor="w",
        )
        self._folder_label.grid(row=0, column=0, sticky="ew", padx=(0, 4))

        self._browse_btn = ctk.CTkButton(
            folder_row,
            text="Browse",
            width=58,
            height=26,
            font=ctk.CTkFont(size=11),
            fg_color=COLOR_CARD_ALT,
            hover_color="#2A3347",
            command=self._choose_output_folder,
        )
        self._browse_btn.grid(row=0, column=1, padx=(0, 4))

        ctk.CTkButton(
            folder_row,
            text="Open",
            width=50,
            height=26,
            font=ctk.CTkFont(size=11),
            fg_color=COLOR_ACCENT,
            hover_color=COLOR_ACCENT_HOVER,
            command=self._open_output_folder,
        ).grid(row=0, column=2)

        # Auto-Cleanup Switch
        self._cleanup_var = ctk.BooleanVar(
            value=bool(self._settings.get("auto_cleanup", True))
        )
        self._cleanup_switch = ctk.CTkSwitch(
            settings_card,
            text="Auto-clean >7 days (keeps KEEP_ files)",
            variable=self._cleanup_var,
            font=ctk.CTkFont(size=11),
            command=self._save_settings,
        )
        self._cleanup_switch.grid(
            row=5, column=0, columnspan=2, sticky="w", padx=14, pady=(6, 12)
        )

    # ------------------------------------------------------------------ #
    # Capabilities & Audio Devices
    # ------------------------------------------------------------------ #
    def _update_capability_banner(self) -> None:
        caps: FFmpegCapabilities = self._recorder.capabilities
        if not caps.is_available:
            self._cap_pill.configure(
                text="FFmpeg Missing — winget install Gyan.FFmpeg",
                fg_color="#450A0A",
                text_color="#FCA5A5",
            )
            self._record_btn.configure(state="disabled")
            return

        self._cap_pill.configure(
            text=f"{caps.encoder_label}  •  {caps.capture_label}",
            fg_color=COLOR_CARD_ALT,
            text_color=COLOR_SUCCESS if caps.has_nvenc else COLOR_TEXT_DIM,
        )
        if self._recorder.state == RecorderState.IDLE:
            self._record_btn.configure(state="normal")
        self._refresh_summary_line()

    def _refresh_summary_line(self) -> None:
        hk = self._hotkey_var.get() if self._hotkey_enabled_var.get() else "Hotkey Off"
        est_map = {
            "Low 4Mbps": "~1.4 GB / 45m",
            "Medium 7Mbps": "~2.4 GB / 45m",
            "High 12Mbps": "~4.1 GB / 45m",
        }
        est = est_map.get(self._quality_var.get(), "")
        free_str = ""
        try:
            free_bytes = shutil.disk_usage(self._output_dir).free
            free_str = f"  •  {format_size(free_bytes)} free"
        except OSError:
            pass
        self._summary_label.configure(
            text=f"{self._fps_var.get()} FPS  •  {self._quality_var.get()} ({est})  •  {hk}{free_str}"
        )

    def _on_capture_setting_changed(self) -> None:
        self._refresh_summary_line()
        self._save_settings()

    def _load_audio_devices(self) -> None:
        loopbacks, mics = list_wasapi_devices()
        self._loopback_devices = loopbacks
        self._mic_devices = mics

        self._sys_map = {NONE_DEVICE_LABEL: None}
        sys_labels: list[str] = []
        for dev in loopbacks:
            label = dev.label
            if label in self._sys_map:
                label = f"{label} (#{dev.index})"
            self._sys_map[label] = dev
            sys_labels.append(label)
        sys_labels.append(NONE_DEVICE_LABEL)

        self._mic_map = {NONE_DEVICE_LABEL: None}
        mic_labels: list[str] = []
        for dev in mics:
            label = dev.label
            if label in self._mic_map:
                label = f"{label} (#{dev.index})"
            self._mic_map[label] = dev
            mic_labels.append(label)
        mic_labels.append(NONE_DEVICE_LABEL)

        self._sys_menu.configure(values=sys_labels)
        saved_sys = self._settings.get("sys_device", "")
        if saved_sys in self._sys_map:
            self._sys_var.set(saved_sys)
        elif loopbacks:
            self._sys_var.set(sys_labels[0])
        else:
            self._sys_var.set(NONE_DEVICE_LABEL)

        self._mic_menu.configure(values=mic_labels)
        saved_mic = self._settings.get("mic_device", "")
        if saved_mic in self._mic_map:
            self._mic_var.set(saved_mic)
        elif mics:
            self._mic_var.set(mic_labels[0])
        else:
            self._mic_var.set(NONE_DEVICE_LABEL)

    # ------------------------------------------------------------------ #
    # Recording Controls
    # ------------------------------------------------------------------ #
    def toggle_recording(self) -> None:
        if self._recorder.state == RecorderState.IDLE:
            self._start_recording()
        elif self._recorder.state == RecorderState.RECORDING:
            self._stop_recording()

    def _set_controls_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        self._sys_menu.configure(state=state)
        self._mic_menu.configure(state=state)
        self._refresh_audio_btn.configure(state=state)
        self._fps_seg.configure(state=state)
        self._quality_menu.configure(state=state)
        self._browse_btn.configure(state=state)

    def _update_status_badge(self, state: RecorderState) -> None:
        if state == RecorderState.IDLE:
            self._status_badge.configure(text="● IDLE", fg_color=COLOR_IDLE)
        elif state == RecorderState.RECORDING:
            self._status_badge.configure(text="● REC", fg_color=COLOR_RECORDING)
        else:
            self._status_badge.configure(text="● FINALIZING", fg_color=COLOR_FINALIZING)

    def _start_recording(self) -> None:
        if not self._recorder.capabilities.is_available:
            caps = self._recorder.refresh_capabilities()
            self._update_capability_banner()
            if not caps.is_available:
                messagebox.showerror(
                    "FFmpeg Not Found",
                    "FFmpeg was not found in PATH.\n\nInstall it via:\nwinget install Gyan.FFmpeg",
                )
                return

        sys_dev = self._sys_map.get(self._sys_var.get())
        mic_dev = self._mic_map.get(self._mic_var.get())
        fps = int(self._fps_var.get())
        quality = self._quality_var.get()

        self._save_settings()
        self._set_controls_enabled(False)

        try:
            warnings = self._recorder.start(
                output_dir=self._output_dir,
                fps=fps,
                quality_name=quality,
                sys_device=sys_dev,
                mic_device=mic_dev,
                sys_muted=bool(self._sys_muted_var.get()),
                mic_muted=bool(self._mic_muted_var.get()),
            )
        except Exception as exc:
            self._set_controls_enabled(True)
            messagebox.showerror("Recording Error", str(exc))
            return

        self._update_status_badge(RecorderState.RECORDING)
        self._record_btn.configure(
            text="■  Stop Recording",
            fg_color="#334155",
            hover_color="#475569",
        )
        mode_info = (
            f"Recording via {self._recorder.active_capture_mode} + "
            f"{'h264_nvenc' if self._recorder.capabilities.has_nvenc else 'libx264'}"
        )
        if warnings:
            mode_info = f"{mode_info} | Warning: {'; '.join(warnings)}"
        self._footer_label.configure(text=mode_info)

    def _stop_recording(self) -> None:
        self._update_status_badge(RecorderState.FINALIZING)
        self._record_btn.configure(state="disabled", text="Finalizing...")
        self._footer_label.configure(text="Stopping FFmpeg cleanly and muxing audio...")

        threading.Thread(target=self._stop_worker, daemon=True).start()

    def _stop_worker(self) -> None:
        try:
            final_path = self._recorder.stop()
            self.after(0, lambda p=final_path: self._on_recording_finished(p, None))
        except Exception as exc:
            self.after(0, lambda e=exc: self._on_recording_finished(None, e))

    def _on_recording_finished(self, final_path: Path | None, error: Exception | None) -> None:
        self._update_status_badge(RecorderState.IDLE)
        self._set_controls_enabled(True)
        self._record_btn.configure(
            state="normal",
            text="●  Start Recording",
            fg_color=COLOR_RECORDING,
            hover_color=COLOR_RECORDING_HOVER,
        )

        self._sys_meter.set(0.0)
        self._mic_meter.set(0.0)
        if error is not None:
            self._footer_label.configure(text="Finalization failed.")
            messagebox.showerror("Finalization Error", str(error))
        elif final_path is not None:
            size_text = format_size(final_path.stat().st_size) if final_path.exists() else ""
            self._footer_label.configure(text=f"Saved: {final_path.name} ({size_text})")
            self._refresh_summary_line()
            self._refresh_recent_recordings()

        if self._closing:
            self._shutdown_and_destroy()

    def _poll_live_stats(self) -> None:
        if self._recorder.state == RecorderState.RECORDING:
            elapsed, byte_count = self._recorder.get_live_stats()
            total_sec = int(elapsed)
            hrs, rem = divmod(total_sec, 3600)
            mins, secs = divmod(rem, 60)
            self._timer_label.configure(text=f"{hrs:02d}:{mins:02d}:{secs:02d}")
            self._size_label.configure(text=format_size(byte_count))

            sys_lvl, mic_lvl = self._recorder.get_audio_levels()
            self._sys_meter.set(sys_lvl)
            self._mic_meter.set(mic_lvl)

            self._pulse_on = not self._pulse_on
            self._status_badge.configure(text="● REC" if self._pulse_on else "○ REC")
        elif self._recorder.state == RecorderState.IDLE:
            if self._timer_label.cget("text") != "00:00:00":
                self._timer_label.configure(text="00:00:00")
                self._size_label.configure(text="0 B")
                self._sys_meter.set(0.0)
                self._mic_meter.set(0.0)

        self.after(400, self._poll_live_stats)

    # ------------------------------------------------------------------ #
    # Mute, Folder, Cleanup, Recent Recordings
    # ------------------------------------------------------------------ #
    def _on_sys_mute_toggle(self) -> None:
        muted = bool(self._sys_muted_var.get())
        self._sys_mute_btn.configure(text="Muted" if muted else "Active")
        self._recorder.set_sys_muted(muted)
        self._save_settings()

    def _on_mic_mute_toggle(self) -> None:
        muted = bool(self._mic_muted_var.get())
        self._mic_mute_btn.configure(text="Muted" if muted else "Active")
        self._recorder.set_mic_muted(muted)
        self._save_settings()

    def _choose_output_folder(self) -> None:
        chosen = filedialog.askdirectory(initialdir=str(self._output_dir))
        if chosen:
            self._output_dir = Path(chosen)
            self._output_dir.mkdir(parents=True, exist_ok=True)
            self._folder_label.configure(text=_truncate_path(self._output_dir, 24))
            self._refresh_summary_line()
            self._save_settings()
            self._refresh_recent_recordings()

    def _open_output_folder(self) -> None:
        self._output_dir.mkdir(parents=True, exist_ok=True)
        os.startfile(str(self._output_dir))

    def _apply_startup_cleanup(self) -> None:
        if not self._cleanup_var.get():
            return
        deleted = cleanup_old_recordings(self._output_dir, max_age_days=7)
        if deleted:
            self._footer_label.configure(
                text=f"Auto-cleanup removed {len(deleted)} recording(s) older than 7 days."
            )

    def _refresh_recent_recordings(self) -> None:
        for child in self._recent_scroll.winfo_children():
            child.destroy()

        items = list_recent_recordings(self._output_dir, limit=12)
        if not items:
            ctk.CTkLabel(
                self._recent_scroll,
                text="No recordings in output folder yet. Press F9 or Start Recording to begin.",
                font=ctk.CTkFont(size=12),
                text_color=COLOR_TEXT_DIM,
            ).grid(row=0, column=0, pady=24)
            return

        for idx, item in enumerate(items):
            row = ctk.CTkFrame(self._recent_scroll, fg_color=COLOR_CARD_ALT, corner_radius=8)
            row.grid(row=idx, column=0, sticky="ew", padx=4, pady=3)
            row.grid_columnconfigure(0, weight=1)

            ts_str = datetime.fromtimestamp(item["mtime"]).strftime("%b %d, %H:%M")
            ctk.CTkLabel(
                row,
                text=f"{item['name']}   •   {format_size(item['size_bytes'])}   •   {ts_str}",
                font=ctk.CTkFont(size=12),
                text_color=COLOR_TEXT_MAIN,
                anchor="w",
            ).grid(row=0, column=0, sticky="ew", padx=10, pady=6)

            is_prot = item["protected"]
            ctk.CTkButton(
                row,
                text="★ Kept" if is_prot else "☆ Keep",
                width=72,
                height=24,
                font=ctk.CTkFont(size=11, weight="bold" if is_prot else "normal"),
                fg_color=COLOR_PROTECTED if is_prot else "#283144",
                text_color="#111318" if is_prot else "#FFFFFF",
                hover_color="#D97706" if is_prot else "#334155",
                command=lambda p=item["path"]: self._toggle_keep_recording(p),
            ).grid(row=0, column=1, padx=(4, 4), pady=5)

            ctk.CTkButton(
                row,
                text="▶ Open",
                width=64,
                height=24,
                font=ctk.CTkFont(size=11),
                fg_color=COLOR_ACCENT,
                hover_color=COLOR_ACCENT_HOVER,
                command=lambda p=item["path"]: os.startfile(str(p)),
            ).grid(row=0, column=2, padx=(0, 4), pady=5)

            ctk.CTkButton(
                row,
                text="✕",
                width=28,
                height=24,
                font=ctk.CTkFont(size=11, weight="bold"),
                fg_color="#283144",
                hover_color=COLOR_RECORDING,
                command=lambda p=item["path"], prot=is_prot: self._delete_recording(p, prot),
            ).grid(row=0, column=3, padx=(0, 8), pady=5)

    def _delete_recording(self, file_path: Path, is_protected_file: bool) -> None:
        prompt = f"Delete '{file_path.name}' permanently?"
        if is_protected_file:
            prompt = f"'{file_path.name}' is marked KEEP.\nAre you sure you want to delete it permanently?"
        if not messagebox.askyesno("Confirm Delete", prompt):
            return
        try:
            delete_recording(file_path)
            self._footer_label.configure(text=f"Deleted: {file_path.name}")
            self._refresh_summary_line()
            self._refresh_recent_recordings()
        except Exception as exc:
            messagebox.showerror("Delete Error", str(exc))

    def _toggle_keep_recording(self, file_path: Path) -> None:
        try:
            new_path = toggle_protect_recording(file_path)
            self._footer_label.configure(text=f"Updated protection: {new_path.name}")
            self._refresh_recent_recordings()
        except Exception as exc:
            messagebox.showerror("Rename Error", str(exc))

    # ------------------------------------------------------------------ #
    # Global Hotkey Management
    # ------------------------------------------------------------------ #
    def _on_hotkey_changed(self) -> None:
        self._refresh_summary_line()
        self._save_settings()
        self._restart_hotkey_listener()

    def _begin_hotkey_capture(self) -> None:
        if self._capturing_hotkey:
            return
        self._capturing_hotkey = True
        self._bind_hotkey_btn.configure(text="...")
        self._footer_label.configure(text="Press any key (e.g., F8, F9, Pause) to bind hotkey...")
        self.bind("<KeyPress>", self._on_capture_keypress)

    def _on_capture_keypress(self, event: tk.Event) -> None:
        if not self._capturing_hotkey:
            return
        keysym = event.keysym
        if keysym in ("Control_L", "Control_R", "Shift_L", "Shift_R", "Alt_L", "Alt_R"):
            return

        self.unbind("<KeyPress>")
        self._capturing_hotkey = False
        self._bind_hotkey_btn.configure(text="Set")

        formatted = keysym.upper() if len(keysym) == 1 or keysym.startswith("F") else keysym
        current_values = list(self._hotkey_menu.cget("values"))
        if formatted not in current_values:
            current_values.insert(0, formatted)
            self._hotkey_menu.configure(values=current_values)

        self._hotkey_var.set(formatted)
        self._hotkey_enabled_var.set(True)
        self._on_hotkey_changed()

    def _stop_hotkey_listener(self) -> None:
        if self._hotkey_listener is not None:
            try:
                self._hotkey_listener.stop()
            except Exception:
                pass
            self._hotkey_listener = None

    def _restart_hotkey_listener(self) -> None:
        self._stop_hotkey_listener()
        if not self._hotkey_enabled_var.get():
            self._footer_label.configure(text="Global hotkey disabled.")
            return

        hotkey_text = self._hotkey_var.get()
        pynput_combo = _normalize_hotkey_to_pynput(hotkey_text)

        def on_activate() -> None:
            self.after(0, self.toggle_recording)

        try:
            listener = keyboard.GlobalHotKeys({pynput_combo: on_activate})
            listener.daemon = True
            listener.start()
            self._hotkey_listener = listener
            self._footer_label.configure(text=f"Global hotkey active: {hotkey_text}")
        except Exception as exc:
            logger.warning("Failed to register hotkey %s: %s", hotkey_text, exc)
            self._footer_label.configure(text=f"Could not bind hotkey '{hotkey_text}': {exc}")

    # ------------------------------------------------------------------ #
    # Clean Window Shutdown
    # ------------------------------------------------------------------ #
    def _on_close(self) -> None:
        if self._recorder.state == RecorderState.RECORDING:
            self._closing = True
            self._stop_recording()
            return
        if self._recorder.state == RecorderState.FINALIZING:
            self._closing = True
            return
        self._shutdown_and_destroy()

    def _shutdown_and_destroy(self) -> None:
        self._stop_hotkey_listener()
        self._save_settings()
        self.destroy()


def main() -> None:
    app = ScreenRecorderApp()
    app.mainloop()


if __name__ == "__main__":
    main()
