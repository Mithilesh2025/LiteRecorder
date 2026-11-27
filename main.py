"""LiteRecorder — Lightweight Windows 11 Studio Screen & Audio Recorder."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import shutil
import sys
import threading
import time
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
    rename_recording,
    toggle_protect_recording,
)
from recorder import (
    QUALITY_PRESETS,
    CaptureEngine,
    FFmpegCapabilities,
    RecorderState,
    ScreenRecorder,
    list_capturable_windows,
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
DESKTOP_SOURCE_LABEL = "Entire Desktop (All Displays / Primary)"
HOTKEY_OPTIONS = ["F8", "F9", "F10", "F11", "F12", "Ctrl+Shift+R", "Alt+F9"]

# Studio dark palette
COLOR_SIDEBAR = "#090C12"
COLOR_BG = "#0E121B"
COLOR_CARD = "#151A26"
COLOR_CARD_ALT = "#1C2333"
COLOR_BORDER = "#242D40"
COLOR_TEXT_MAIN = "#F8FAFC"
COLOR_TEXT_DIM = "#94A3B8"
COLOR_IDLE = "#334155"
COLOR_RECORDING = "#E11D48"
COLOR_RECORDING_HOVER = "#BE123C"
COLOR_FINALIZING = "#D97706"
COLOR_ACCENT = "#2563EB"
COLOR_ACCENT_HOVER = "#1D4ED8"
COLOR_SKY = "#38BDF8"
COLOR_SUCCESS = "#10B981"
COLOR_PROTECTED = "#F59E0B"


class _ProcessMemoryCounters(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def _get_process_ram_mb(pid: int | None = None) -> float:
    """Query process WorkingSetSize in MB via kernel32 with zero dependencies."""
    if os.name != "nt":
        return 0.0
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.K32GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_ProcessMemoryCounters),
            wintypes.DWORD,
        ]
        kernel32.K32GetProcessMemoryInfo.restype = wintypes.BOOL

        handle = (
            kernel32.GetCurrentProcess()
            if pid is None
            else kernel32.OpenProcess(0x0400 | 0x0010, False, pid)
        )
        if not handle:
            return 0.0
        try:
            pmc = _ProcessMemoryCounters()
            pmc.cb = ctypes.sizeof(_ProcessMemoryCounters)
            if kernel32.K32GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
                return pmc.WorkingSetSize / (1024 * 1024)
        finally:
            if pid is not None:
                kernel32.CloseHandle(handle)
    except Exception:
        pass
    return 0.0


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


def _truncate_text(text: str, max_len: int = 34) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 3] + "..."


def _truncate_path(path: Path, max_len: int = 32) -> str:
    text = str(path)
    if len(text) <= max_len:
        return text
    return "..." + text[-(max_len - 3) :]


def _apply_win11_dark_titlebar(window: tk.Tk) -> None:
    """Apply native Windows 11 dark titlebar & matching caption color."""
    if os.name != "nt":
        return
    try:
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id()) or window.winfo_id()
        dwmapi = ctypes.windll.dwmapi
        dark_mode = ctypes.c_int(1)
        dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark_mode), ctypes.sizeof(dark_mode))
        caption_color = ctypes.c_int(0x00120C09)  # COLORREF for #090C12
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
    """Studio desktop application window."""

    def __init__(self) -> None:
        super().__init__()
        self.title("LiteRecorder")
        self.geometry("880x570")
        self.minsize(820, 530)
        self.configure(fg_color=COLOR_BG)
        self._app_icon = _create_app_icon()
        self.iconphoto(False, self._app_icon)
        for ico_candidate in (
            Path(sys.executable).parent / "LiteRecorder.ico",
            Path(__file__).resolve().parent / "assets" / "LiteRecorder.ico",
        ):
            if ico_candidate.is_file():
                try:
                    self.iconbitmap(str(ico_candidate))
                    break
                except Exception:
                    pass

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
        self._window_map: dict[str, str | None] = {DESKTOP_SOURCE_LABEL: None}

        self._recorder = ScreenRecorder()
        self._hotkey_listener: keyboard.GlobalHotKeys | None = None
        self._capturing_hotkey = False
        self._closing = False
        self._pulse_on = True
        self._poll_tick = 0
        self._last_bytes = 0
        self._last_byte_time = 0.0
        self._countdown_remaining = 0
        self._countdown_after_id: str | None = None

        self._active_tab = "studio"
        self._nav_buttons: dict[str, ctk.CTkButton] = {}
        self._views: dict[str, ctk.CTkFrame] = {}

        self._build_layout()
        self._load_audio_devices()
        self._refresh_capture_sources()
        self._apply_startup_cleanup()
        self._refresh_clips_views()
        self._update_telemetry_sidebar()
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
                "encoder_mode": self._encoder_mode_var.get(),
                "draw_mouse": bool(self._cursor_var.get()),
                "countdown": bool(self._countdown_var.get()),
                "auto_cleanup": bool(self._cleanup_var.get()),
                "hotkey_enabled": bool(self._hotkey_enabled_var.get()),
                "hotkey": self._hotkey_var.get(),
                "sys_device": self._sys_var.get(),
                "mic_device": self._mic_var.get(),
                "sys_muted": bool(self._sys_muted_var.get()),
                "mic_muted": bool(self._mic_muted_var.get()),
                "sys_gain": round(float(self._sys_gain_var.get()), 2),
                "mic_gain": round(float(self._mic_gain_var.get()), 2),
            }
            CONFIG_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.debug("Could not save settings: %s", exc)

    # ------------------------------------------------------------------ #
    # Layout & Navigation
    # ------------------------------------------------------------------ #
    def _build_layout(self) -> None:
        self.grid_columnconfigure(0, weight=0)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        self._build_sidebar()

        workspace = ctk.CTkFrame(self, fg_color=COLOR_BG, corner_radius=0)
        workspace.grid(row=0, column=1, sticky="nsew")
        workspace.grid_columnconfigure(0, weight=1)
        workspace.grid_rowconfigure(0, weight=1)
        workspace.grid_rowconfigure(1, weight=0)

        self._views["studio"] = self._build_studio_view(workspace)
        self._views["clips"] = self._build_clips_view(workspace)
        self._views["settings"] = self._build_settings_view(workspace)

        self._footer_label = ctk.CTkLabel(
            workspace,
            text="Ready",
            font=ctk.CTkFont(size=11),
            text_color=COLOR_TEXT_DIM,
            anchor="w",
        )
        self._footer_label.grid(row=1, column=0, sticky="ew", padx=18, pady=(0, 8))

        self._switch_tab("studio")

    def _build_sidebar(self) -> None:
        sidebar = ctk.CTkFrame(self, width=192, fg_color=COLOR_SIDEBAR, corner_radius=0)
        sidebar.grid(row=0, column=0, sticky="nsew")
        sidebar.grid_propagate(False)
        sidebar.grid_columnconfigure(0, weight=1)
        sidebar.grid_rowconfigure(5, weight=1)

        # Brand
        brand = ctk.CTkFrame(sidebar, fg_color="transparent")
        brand.grid(row=0, column=0, sticky="ew", padx=16, pady=(18, 20))
        dot = ctk.CTkLabel(
            brand,
            text="●",
            font=ctk.CTkFont(size=16, weight="bold"),
            text_color=COLOR_RECORDING,
        )
        dot.pack(side="left")
        ctk.CTkLabel(
            brand,
            text=" LiteRecorder",
            font=ctk.CTkFont(size=17, weight="bold"),
            text_color=COLOR_TEXT_MAIN,
        ).pack(side="left")

        nav_items = [
            ("studio", "●  Studio"),
            ("clips", "▶  Clip Library"),
            ("settings", "⚙  Settings"),
        ]
        for idx, (key, label) in enumerate(nav_items, start=1):
            btn = ctk.CTkButton(
                sidebar,
                text=label,
                anchor="w",
                height=38,
                corner_radius=8,
                font=ctk.CTkFont(size=13, weight="bold"),
                fg_color="transparent",
                text_color=COLOR_TEXT_DIM,
                hover_color=COLOR_CARD_ALT,
                command=lambda k=key: self._switch_tab(k),
            )
            btn.grid(row=idx, column=0, sticky="ew", padx=12, pady=3)
            self._nav_buttons[key] = btn

        # Bottom Telemetry Panel
        tele = ctk.CTkFrame(
            sidebar,
            fg_color=COLOR_CARD,
            corner_radius=10,
            border_width=1,
            border_color=COLOR_BORDER,
        )
        tele.grid(row=6, column=0, sticky="ew", padx=12, pady=14)
        tele.grid_columnconfigure(0, weight=1)

        self._status_badge = ctk.CTkLabel(
            tele,
            text="● IDLE",
            font=ctk.CTkFont(size=12, weight="bold"),
            fg_color=COLOR_IDLE,
            text_color="#FFFFFF",
            corner_radius=8,
            height=26,
        )
        self._status_badge.grid(row=0, column=0, sticky="ew", padx=10, pady=(10, 8))

        self._side_enc_label = ctk.CTkLabel(
            tele,
            text="Encoder: Checking...",
            font=ctk.CTkFont(size=11),
            text_color=COLOR_TEXT_DIM,
            anchor="w",
        )
        self._side_enc_label.grid(row=1, column=0, sticky="ew", padx=10, pady=1)

        self._side_ram_label = ctk.CTkLabel(
            tele,
            text="RAM: -- MB",
            font=ctk.CTkFont(size=11),
            text_color=COLOR_SKY,
            anchor="w",
        )
        self._side_ram_label.grid(row=2, column=0, sticky="ew", padx=10, pady=1)

        self._side_disk_label = ctk.CTkLabel(
            tele,
            text="Disk: -- free",
            font=ctk.CTkFont(size=11),
            text_color=COLOR_TEXT_DIM,
            anchor="w",
        )
        self._side_disk_label.grid(row=3, column=0, sticky="ew", padx=10, pady=(1, 10))

    def _switch_tab(self, tab_key: str) -> None:
        self._active_tab = tab_key
        for key, frame in self._views.items():
            if key == tab_key:
                frame.grid(row=0, column=0, sticky="nsew", padx=18, pady=(14, 6))
            else:
                frame.grid_forget()

        for key, btn in self._nav_buttons.items():
            if key == tab_key:
                btn.configure(fg_color=COLOR_CARD_ALT, text_color=COLOR_TEXT_MAIN)
            else:
                btn.configure(fg_color="transparent", text_color=COLOR_TEXT_DIM)

    # ------------------------------------------------------------------ #
    # View 1: Studio
    # ------------------------------------------------------------------ #
    def _build_studio_view(self, parent: ctk.CTkFrame) -> ctk.CTkFrame:
        view = ctk.CTkFrame(parent, fg_color="transparent")
        view.grid_columnconfigure(0, weight=1)
        view.grid_rowconfigure(3, weight=1)

        # 1. Hero Recording Deck
        hero = ctk.CTkFrame(
            view,
            fg_color=COLOR_CARD,
            corner_radius=12,
            border_width=1,
            border_color=COLOR_BORDER,
        )
        hero.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        hero.grid_columnconfigure(0, weight=1)

        left = ctk.CTkFrame(hero, fg_color="transparent")
        left.grid(row=0, column=0, sticky="w", padx=16, pady=12)

        timer_line = ctk.CTkFrame(left, fg_color="transparent")
        timer_line.pack(anchor="w")
        self._timer_label = ctk.CTkLabel(
            timer_line,
            text="00:00:00",
            font=ctk.CTkFont(family="Consolas", size=34, weight="bold"),
            text_color=COLOR_TEXT_MAIN,
        )
        self._timer_label.pack(side="left")

        self._size_label = ctk.CTkLabel(
            timer_line,
            text="0 B",
            font=ctk.CTkFont(size=12, weight="bold"),
            fg_color=COLOR_CARD_ALT,
            text_color=COLOR_TEXT_DIM,
            corner_radius=8,
            padx=10,
            pady=3,
        )
        self._size_label.pack(side="left", padx=(12, 6), pady=(4, 0))

        self._rate_label = ctk.CTkLabel(
            timer_line,
            text="0.0 MB/s",
            font=ctk.CTkFont(size=11),
            text_color=COLOR_TEXT_DIM,
        )
        self._rate_label.pack(side="left", pady=(4, 0))

        self._summary_label = ctk.CTkLabel(
            left,
            text="60 FPS  •  Medium 7Mbps  •  F9",
            font=ctk.CTkFont(size=12),
            text_color=COLOR_TEXT_DIM,
        )
        self._summary_label.pack(anchor="w", pady=(2, 0))

        right_btns = ctk.CTkFrame(hero, fg_color="transparent")
        right_btns.grid(row=0, column=1, sticky="e", padx=16, pady=12)

        self._snap_btn = ctk.CTkButton(
            right_btns,
            text="Snap PNG",
            width=84,
            height=46,
            corner_radius=10,
            font=ctk.CTkFont(size=12, weight="bold"),
            fg_color=COLOR_CARD_ALT,
            hover_color="#2A3347",
            command=self._take_screenshot,
        )
        self._snap_btn.pack(side="left", padx=(0, 8))

        self._record_btn = ctk.CTkButton(
            right_btns,
            text="●  Start Recording",
            width=185,
            height=46,
            corner_radius=10,
            font=ctk.CTkFont(size=14, weight="bold"),
            fg_color=COLOR_RECORDING,
            hover_color=COLOR_RECORDING_HOVER,
            command=self.toggle_recording,
        )
        self._record_btn.pack(side="left")

        # 2. Capture Source & Quick Toggles Bar
        source_bar = ctk.CTkFrame(
            view,
            fg_color=COLOR_CARD,
            corner_radius=10,
            border_width=1,
            border_color=COLOR_BORDER,
        )
        source_bar.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        source_bar.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            source_bar,
            text="Source",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=COLOR_TEXT_DIM,
        ).grid(row=0, column=0, sticky="w", padx=(14, 8), pady=10)

        self._source_var = ctk.StringVar(value=DESKTOP_SOURCE_LABEL)
        self._source_menu = ctk.CTkOptionMenu(
            source_bar,
            variable=self._source_var,
            values=[DESKTOP_SOURCE_LABEL],
            fg_color=COLOR_CARD_ALT,
            button_color="#283144",
            height=28,
            command=lambda _: self._update_telemetry_sidebar(),
        )
        self._source_menu.grid(row=0, column=1, sticky="ew", padx=(0, 6), pady=10)

        self._refresh_src_btn = ctk.CTkButton(
            source_bar,
            text="↻",
            width=32,
            height=28,
            font=ctk.CTkFont(size=14, weight="bold"),
            fg_color=COLOR_CARD_ALT,
            hover_color="#2A3347",
            command=self._refresh_capture_sources,
        )
        self._refresh_src_btn.grid(row=0, column=2, padx=(0, 12), pady=10)

        self._cursor_var = ctk.BooleanVar(value=bool(self._settings.get("draw_mouse", True)))
        self._cursor_switch = ctk.CTkSwitch(
            source_bar,
            text="Cursor",
            variable=self._cursor_var,
            width=78,
            font=ctk.CTkFont(size=12),
            command=self._on_setting_changed,
        )
        self._cursor_switch.grid(row=0, column=3, padx=(0, 10), pady=10)

        self._countdown_var = ctk.BooleanVar(value=bool(self._settings.get("countdown", False)))
        self._countdown_switch = ctk.CTkSwitch(
            source_bar,
            text="3s Delay",
            variable=self._countdown_var,
            width=86,
            font=ctk.CTkFont(size=12),
            command=self._on_setting_changed,
        )
        self._countdown_switch.grid(row=0, column=4, padx=(0, 14), pady=10)

        # 3. Dual-Channel Audio Mixer
        mixer = ctk.CTkFrame(view, fg_color="transparent")
        mixer.grid(row=2, column=0, sticky="ew", pady=(0, 10))
        mixer.grid_columnconfigure(0, weight=1, uniform="mix")
        mixer.grid_columnconfigure(1, weight=1, uniform="mix")

        self._build_mixer_channel(mixer, col=0, is_system=True)
        self._build_mixer_channel(mixer, col=1, is_system=False)

        # 4. Recent Clips Quick Strip
        quick_clips = ctk.CTkFrame(
            view,
            fg_color=COLOR_CARD,
            corner_radius=12,
            border_width=1,
            border_color=COLOR_BORDER,
        )
        quick_clips.grid(row=3, column=0, sticky="nsew")
        quick_clips.grid_columnconfigure(0, weight=1)
        quick_clips.grid_rowconfigure(1, weight=1)

        qhdr = ctk.CTkFrame(quick_clips, fg_color="transparent")
        qhdr.grid(row=0, column=0, sticky="ew", padx=14, pady=(8, 4))
        qhdr.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            qhdr,
            text="Latest Recordings",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=COLOR_TEXT_MAIN,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkButton(
            qhdr,
            text="Manage All →",
            width=92,
            height=22,
            font=ctk.CTkFont(size=11),
            fg_color="transparent",
            text_color=COLOR_SKY,
            hover_color=COLOR_CARD_ALT,
            command=lambda: self._switch_tab("clips"),
        ).grid(row=0, column=1, sticky="e")

        self._studio_clips_frame = ctk.CTkScrollableFrame(
            quick_clips, fg_color=COLOR_BG, corner_radius=8
        )
        self._studio_clips_frame.grid(row=1, column=0, sticky="nsew", padx=12, pady=(0, 10))
        self._studio_clips_frame.grid_columnconfigure(0, weight=1)

        return view

    def _build_mixer_channel(self, parent: ctk.CTkFrame, col: int, is_system: bool) -> None:
        pad = (0, 6) if col == 0 else (6, 0)
        card = ctk.CTkFrame(
            parent,
            fg_color=COLOR_CARD,
            corner_radius=12,
            border_width=1,
            border_color=COLOR_BORDER,
        )
        card.grid(row=0, column=col, sticky="nsew", padx=pad)
        card.grid_columnconfigure(0, weight=1)

        hdr = ctk.CTkFrame(card, fg_color="transparent")
        hdr.grid(row=0, column=0, sticky="ew", padx=14, pady=(10, 4))
        hdr.grid_columnconfigure(0, weight=1)

        title = "System Audio (WASAPI)" if is_system else "Microphone"
        ctk.CTkLabel(
            hdr, text=title, font=ctk.CTkFont(size=12, weight="bold"), text_color=COLOR_TEXT_MAIN
        ).grid(row=0, column=0, sticky="w")

        muted_default = bool(self._settings.get("sys_muted" if is_system else "mic_muted", False))
        muted_var = ctk.BooleanVar(value=muted_default)
        mute_switch = ctk.CTkSwitch(
            hdr,
            text="Muted" if muted_default else "Active",
            variable=muted_var,
            width=72,
            font=ctk.CTkFont(size=11),
            progress_color=COLOR_RECORDING,
            command=self._on_sys_mute_toggle if is_system else self._on_mic_mute_toggle,
        )
        mute_switch.grid(row=0, column=1, sticky="e")

        dev_var = ctk.StringVar(value=NONE_DEVICE_LABEL)
        dev_menu = ctk.CTkOptionMenu(
            card,
            variable=dev_var,
            values=[NONE_DEVICE_LABEL],
            fg_color=COLOR_CARD_ALT,
            button_color="#283144",
            height=28,
            command=lambda _: self._save_settings(),
        )
        dev_menu.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 6))

        # Gain Slider Row
        gain_row = ctk.CTkFrame(card, fg_color="transparent")
        gain_row.grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 4))
        gain_row.grid_columnconfigure(1, weight=1)

        default_gain = float(self._settings.get("sys_gain" if is_system else "mic_gain", 1.0))
        gain_var = ctk.DoubleVar(value=default_gain)
        gain_lbl = ctk.CTkLabel(
            gain_row,
            text=f"Gain {int(round(default_gain * 100))}%",
            font=ctk.CTkFont(size=11),
            text_color=COLOR_TEXT_DIM,
            width=66,
            anchor="w",
        )
        gain_lbl.grid(row=0, column=0, sticky="w")

        max_gain = 1.5 if is_system else 2.0
        gain_slider = ctk.CTkSlider(
            gain_row,
            from_=0.5,
            to=max_gain,
            number_of_steps=20 if is_system else 30,
            variable=gain_var,
            height=14,
            command=lambda val, s=is_system: self._on_gain_changed(s, float(val)),
        )
        gain_slider.grid(row=0, column=1, sticky="ew", padx=(6, 0))

        meter = ctk.CTkProgressBar(
            card,
            height=5,
            corner_radius=2,
            fg_color=COLOR_BG,
            progress_color=COLOR_SUCCESS,
        )
        meter.set(0.0)
        meter.grid(row=3, column=0, sticky="ew", padx=14, pady=(4, 10))

        if is_system:
            self._sys_muted_var = muted_var
            self._sys_mute_btn = mute_switch
            self._sys_var = dev_var
            self._sys_menu = dev_menu
            self._sys_gain_var = gain_var
            self._sys_gain_lbl = gain_lbl
            self._sys_meter = meter
        else:
            self._mic_muted_var = muted_var
            self._mic_mute_btn = mute_switch
            self._mic_var = dev_var
            self._mic_menu = dev_menu
            self._mic_gain_var = gain_var
            self._mic_gain_lbl = gain_lbl
            self._mic_meter = meter

    # ------------------------------------------------------------------ #
    # View 2: Clip Library
    # ------------------------------------------------------------------ #
    def _build_clips_view(self, parent: ctk.CTkFrame) -> ctk.CTkFrame:
        view = ctk.CTkFrame(parent, fg_color="transparent")
        view.grid_columnconfigure(0, weight=1)
        view.grid_rowconfigure(1, weight=1)

        toolbar = ctk.CTkFrame(
            view,
            fg_color=COLOR_CARD,
            corner_radius=10,
            border_width=1,
            border_color=COLOR_BORDER,
        )
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        toolbar.grid_columnconfigure(0, weight=1)

        self._search_var = ctk.StringVar()
        self._search_var.trace_add("write", lambda *_: self._refresh_clips_views())
        ctk.CTkEntry(
            toolbar,
            textvariable=self._search_var,
            placeholder_text="Filter recordings by name...",
            height=30,
            fg_color=COLOR_BG,
            border_color=COLOR_BORDER,
        ).grid(row=0, column=0, sticky="ew", padx=(12, 8), pady=10)

        ctk.CTkButton(
            toolbar,
            text="Clean >7d",
            width=84,
            height=30,
            font=ctk.CTkFont(size=12),
            fg_color=COLOR_CARD_ALT,
            hover_color="#2A3347",
            command=self._run_manual_cleanup,
        ).grid(row=0, column=1, padx=(0, 6), pady=10)

        ctk.CTkButton(
            toolbar,
            text="Open Folder",
            width=92,
            height=30,
            font=ctk.CTkFont(size=12),
            fg_color=COLOR_ACCENT,
            hover_color=COLOR_ACCENT_HOVER,
            command=self._open_output_folder,
        ).grid(row=0, column=2, padx=(0, 6), pady=10)

        ctk.CTkButton(
            toolbar,
            text="↻",
            width=34,
            height=30,
            font=ctk.CTkFont(size=14, weight="bold"),
            fg_color=COLOR_CARD_ALT,
            hover_color="#2A3347",
            command=self._refresh_clips_views,
        ).grid(row=0, column=3, padx=(0, 12), pady=10)

        self._clips_scroll = ctk.CTkScrollableFrame(
            view,
            fg_color=COLOR_CARD,
            corner_radius=12,
            border_width=1,
            border_color=COLOR_BORDER,
        )
        self._clips_scroll.grid(row=1, column=0, sticky="nsew")
        self._clips_scroll.grid_columnconfigure(0, weight=1)
        return view

    # ------------------------------------------------------------------ #
    # View 3: Settings
    # ------------------------------------------------------------------ #
    def _build_settings_view(self, parent: ctk.CTkFrame) -> ctk.CTkFrame:
        view = ctk.CTkFrame(parent, fg_color="transparent")
        view.grid_columnconfigure(0, weight=1)

        # Video & Encoding Card
        vid_card = ctk.CTkFrame(
            view,
            fg_color=COLOR_CARD,
            corner_radius=12,
            border_width=1,
            border_color=COLOR_BORDER,
        )
        vid_card.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        vid_card.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            vid_card, text="Video & Encoder", font=ctk.CTkFont(size=14, weight="bold")
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=16, pady=(12, 8))

        ctk.CTkLabel(vid_card, text="Frame Rate", text_color=COLOR_TEXT_DIM).grid(
            row=1, column=0, sticky="w", padx=16, pady=6
        )
        fps_default = str(self._settings.get("fps", "60"))
        if fps_default not in ("30", "60"):
            fps_default = "60"
        self._fps_var = ctk.StringVar(value=fps_default)
        self._fps_seg = ctk.CTkSegmentedButton(
            vid_card,
            values=["30", "60"],
            variable=self._fps_var,
            width=160,
            command=lambda _: self._on_setting_changed(),
        )
        self._fps_seg.grid(row=1, column=1, sticky="w", padx=16, pady=6)

        ctk.CTkLabel(vid_card, text="Quality / Bitrate", text_color=COLOR_TEXT_DIM).grid(
            row=2, column=0, sticky="w", padx=16, pady=6
        )
        q_default = self._settings.get("quality", "Medium 7Mbps")
        if q_default not in QUALITY_PRESETS:
            q_default = "Medium 7Mbps"
        self._quality_var = ctk.StringVar(value=q_default)
        self._quality_menu = ctk.CTkOptionMenu(
            vid_card,
            variable=self._quality_var,
            values=list(QUALITY_PRESETS.keys()),
            width=220,
            fg_color=COLOR_CARD_ALT,
            button_color="#283144",
            command=lambda _: self._on_setting_changed(),
        )
        self._quality_menu.grid(row=2, column=1, sticky="w", padx=16, pady=6)

        ctk.CTkLabel(vid_card, text="Encoder Mode", text_color=COLOR_TEXT_DIM).grid(
            row=3, column=0, sticky="w", padx=16, pady=(6, 14)
        )
        enc_options = ["Auto (NVENC GPU)", "Low-RAM CPU (x264 ~80MB)"]
        enc_default = self._settings.get("encoder_mode", enc_options[0])
        if enc_default not in enc_options:
            enc_default = enc_options[0]
        self._encoder_mode_var = ctk.StringVar(value=enc_default)
        self._encoder_mode_menu = ctk.CTkOptionMenu(
            vid_card,
            variable=self._encoder_mode_var,
            values=enc_options,
            width=220,
            fg_color=COLOR_CARD_ALT,
            button_color="#283144",
            command=lambda _: self._on_setting_changed(),
        )
        self._encoder_mode_menu.grid(row=3, column=1, sticky="w", padx=16, pady=(6, 14))

        # Storage, Hotkey & Retention Card
        gen_card = ctk.CTkFrame(
            view,
            fg_color=COLOR_CARD,
            corner_radius=12,
            border_width=1,
            border_color=COLOR_BORDER,
        )
        gen_card.grid(row=1, column=0, sticky="ew")
        gen_card.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            gen_card, text="Storage, Hotkeys & Retention", font=ctk.CTkFont(size=14, weight="bold")
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=16, pady=(12, 8))

        ctk.CTkLabel(gen_card, text="Output Folder", text_color=COLOR_TEXT_DIM).grid(
            row=1, column=0, sticky="w", padx=16, pady=6
        )
        f_row = ctk.CTkFrame(gen_card, fg_color="transparent")
        f_row.grid(row=1, column=1, sticky="ew", padx=16, pady=6)
        f_row.grid_columnconfigure(0, weight=1)

        self._folder_label = ctk.CTkLabel(
            f_row,
            text=_truncate_path(self._output_dir, 36),
            font=ctk.CTkFont(size=12),
            text_color=COLOR_TEXT_MAIN,
            anchor="w",
        )
        self._folder_label.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self._browse_btn = ctk.CTkButton(
            f_row,
            text="Browse...",
            width=82,
            height=28,
            fg_color=COLOR_CARD_ALT,
            hover_color="#2A3347",
            command=self._choose_output_folder,
        )
        self._browse_btn.grid(row=0, column=1, padx=(0, 6))
        ctk.CTkButton(
            f_row,
            text="Open",
            width=66,
            height=28,
            fg_color=COLOR_ACCENT,
            hover_color=COLOR_ACCENT_HOVER,
            command=self._open_output_folder,
        ).grid(row=0, column=2)

        ctk.CTkLabel(gen_card, text="Start / Stop Hotkey", text_color=COLOR_TEXT_DIM).grid(
            row=2, column=0, sticky="w", padx=16, pady=6
        )
        hk_row = ctk.CTkFrame(gen_card, fg_color="transparent")
        hk_row.grid(row=2, column=1, sticky="w", padx=16, pady=6)

        self._hotkey_enabled_var = ctk.BooleanVar(
            value=bool(self._settings.get("hotkey_enabled", True))
        )
        ctk.CTkSwitch(
            hk_row,
            text="Enabled",
            variable=self._hotkey_enabled_var,
            width=88,
            command=self._on_hotkey_changed,
        ).pack(side="left")

        hk_default = self._settings.get("hotkey", "F9")
        hk_values = list(HOTKEY_OPTIONS)
        if hk_default not in hk_values:
            hk_values.insert(0, hk_default)
        self._hotkey_var = ctk.StringVar(value=hk_default)
        self._hotkey_menu = ctk.CTkOptionMenu(
            hk_row,
            variable=self._hotkey_var,
            values=hk_values,
            width=130,
            fg_color=COLOR_CARD_ALT,
            button_color="#283144",
            command=lambda _: self._on_hotkey_changed(),
        )
        self._hotkey_menu.pack(side="left", padx=(8, 6))

        self._bind_hotkey_btn = ctk.CTkButton(
            hk_row,
            text="Set Key...",
            width=80,
            height=28,
            fg_color=COLOR_CARD_ALT,
            hover_color="#2A3347",
            command=self._begin_hotkey_capture,
        )
        self._bind_hotkey_btn.pack(side="left")

        self._cleanup_var = ctk.BooleanVar(
            value=bool(self._settings.get("auto_cleanup", True))
        )
        ctk.CTkSwitch(
            gen_card,
            text="Auto-delete recordings older than 7 days on startup (preserves KEEP_ files)",
            variable=self._cleanup_var,
            font=ctk.CTkFont(size=12),
            command=self._save_settings,
        ).grid(row=3, column=0, columnspan=2, sticky="w", padx=16, pady=(8, 10))

        ctk.CTkButton(
            gen_card,
            text="Refresh Audio Devices",
            width=160,
            height=28,
            fg_color=COLOR_CARD_ALT,
            hover_color="#2A3347",
            command=self._load_audio_devices,
        ).grid(row=4, column=0, columnspan=2, sticky="w", padx=16, pady=(0, 14))

        return view

    # ------------------------------------------------------------------ #
    # Devices, Sources, & Telemetry
    # ------------------------------------------------------------------ #
    def _refresh_capture_sources(self) -> None:
        titles = list_capturable_windows()
        self._window_map = {DESKTOP_SOURCE_LABEL: None}
        labels = [DESKTOP_SOURCE_LABEL]
        for title in titles[:25]:
            label = f"Window: {_truncate_text(title, 44)}"
            if label in self._window_map:
                continue
            self._window_map[label] = title
            labels.append(label)
        self._source_menu.configure(values=labels)
        if self._source_var.get() not in self._window_map:
            self._source_var.set(DESKTOP_SOURCE_LABEL)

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
        self._sys_var.set(saved_sys if saved_sys in self._sys_map else (sys_labels[0] if loopbacks else NONE_DEVICE_LABEL))

        self._mic_menu.configure(values=mic_labels)
        saved_mic = self._settings.get("mic_device", "")
        self._mic_var.set(saved_mic if saved_mic in self._mic_map else (mic_labels[0] if mics else NONE_DEVICE_LABEL))

    def _update_telemetry_sidebar(self) -> None:
        caps: FFmpegCapabilities = self._recorder.capabilities
        if not caps.is_available:
            self._side_enc_label.configure(text="FFmpeg Missing!", text_color="#FCA5A5")
            self._record_btn.configure(state="disabled")
            self._snap_btn.configure(state="disabled")
        else:
            force_cpu = self._encoder_mode_var.get().startswith("Low-RAM")
            win_title = self._window_map.get(self._source_var.get()) if hasattr(self, "_source_var") else None

            if self._recorder.state == RecorderState.RECORDING:
                engine = self._recorder.active_engine
            elif win_title:
                engine = CaptureEngine.GDI_FALLBACK
            elif force_cpu or not caps.has_nvenc:
                engine = CaptureEngine.DDA_CPU if caps.has_ddagrab else CaptureEngine.GDI_FALLBACK
            else:
                engine = caps.preferred_engine

            color = (
                COLOR_SUCCESS
                if engine in (CaptureEngine.GPU_ZERO_COPY, CaptureEngine.DDA_NVENC)
                else COLOR_TEXT_DIM
            )
            self._side_enc_label.configure(text=f"Engine: {engine.value}", text_color=color)
            if self._recorder.state == RecorderState.IDLE:
                self._record_btn.configure(state="normal")
                self._snap_btn.configure(state="normal")

        try:
            free_bytes = shutil.disk_usage(self._output_dir).free
            self._side_disk_label.configure(text=f"Disk: {format_size(free_bytes)} free")
        except OSError:
            self._side_disk_label.configure(text="Disk: --")

        self._refresh_ram_label()
        self._refresh_summary_line()

    def _refresh_ram_label(self) -> None:
        ui_mb = _get_process_ram_mb()
        ff_proc = getattr(self._recorder, "_proc", None)
        if ff_proc is not None and ff_proc.poll() is None:
            ff_mb = _get_process_ram_mb(ff_proc.pid)
            self._side_ram_label.configure(text=f"RAM: UI {ui_mb:.0f} + FF {ff_mb:.0f} MB")
        else:
            self._side_ram_label.configure(text=f"RAM: {ui_mb:.0f} MB (Idle)")

    def _refresh_summary_line(self) -> None:
        hk = self._hotkey_var.get() if self._hotkey_enabled_var.get() else "Hotkey Off"
        est_map = {
            "Low 4Mbps": "~1.4 GB / 45m",
            "Medium 7Mbps": "~2.4 GB / 45m",
            "High 12Mbps": "~4.1 GB / 45m",
        }
        est = est_map.get(self._quality_var.get(), "")
        force_cpu = self._encoder_mode_var.get().startswith("Low-RAM")
        enc_tag = "x264 Low-RAM" if force_cpu else "NVENC"
        self._summary_label.configure(
            text=f"{self._fps_var.get()} FPS  •  {self._quality_var.get()} ({est})  •  {enc_tag}  •  {hk}"
        )

    def _on_setting_changed(self) -> None:
        self._update_telemetry_sidebar()
        self._save_settings()

    # ------------------------------------------------------------------ #
    # Recording & Screenshot Controls
    # ------------------------------------------------------------------ #
    def toggle_recording(self) -> None:
        if self._countdown_after_id is not None:
            self._cancel_countdown()
            return

        if self._recorder.state == RecorderState.IDLE:
            if self._countdown_var.get():
                self._start_countdown(3)
            else:
                self._start_recording()
        elif self._recorder.state == RecorderState.RECORDING:
            self._stop_recording()

    def _start_countdown(self, seconds: int) -> None:
        self._countdown_remaining = seconds
        self._set_controls_enabled(False)
        self._tick_countdown()

    def _tick_countdown(self) -> None:
        if self._countdown_remaining <= 0:
            self._countdown_after_id = None
            self._start_recording()
            return
        self._record_btn.configure(
            text=f"Cancel ({self._countdown_remaining}s)",
            fg_color=COLOR_FINALIZING,
            hover_color="#B45309",
        )
        self._footer_label.configure(
            text=f"Starting in {self._countdown_remaining}s... switch to your game window."
        )
        self._countdown_remaining -= 1
        self._countdown_after_id = self.after(1000, self._tick_countdown)

    def _cancel_countdown(self) -> None:
        if self._countdown_after_id is not None:
            self.after_cancel(self._countdown_after_id)
            self._countdown_after_id = None
        self._countdown_remaining = 0
        self._set_controls_enabled(True)
        self._record_btn.configure(
            text="●  Start Recording",
            fg_color=COLOR_RECORDING,
            hover_color=COLOR_RECORDING_HOVER,
        )
        self._footer_label.configure(text="Recording cancelled.")

    def _set_controls_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        for widget in (
            self._sys_menu,
            self._mic_menu,
            self._source_menu,
            self._refresh_src_btn,
            self._fps_seg,
            self._quality_menu,
            self._encoder_mode_menu,
            self._browse_btn,
            self._cursor_switch,
            self._countdown_switch,
            self._snap_btn,
        ):
            widget.configure(state=state)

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
            self._update_telemetry_sidebar()
            if not caps.is_available:
                messagebox.showerror(
                    "FFmpeg Not Found",
                    "FFmpeg was not found in PATH.\n\nInstall it via:\nwinget install Gyan.FFmpeg",
                )
                return

        sys_dev = self._sys_map.get(self._sys_var.get())
        mic_dev = self._mic_map.get(self._mic_var.get())
        win_title = self._window_map.get(self._source_var.get())
        force_cpu = self._encoder_mode_var.get().startswith("Low-RAM")

        self._save_settings()
        self._set_controls_enabled(False)

        try:
            warnings = self._recorder.start(
                output_dir=self._output_dir,
                fps=int(self._fps_var.get()),
                quality_name=self._quality_var.get(),
                sys_device=sys_dev,
                mic_device=mic_dev,
                sys_muted=bool(self._sys_muted_var.get()),
                mic_muted=bool(self._mic_muted_var.get()),
                sys_gain=float(self._sys_gain_var.get()),
                mic_gain=float(self._mic_gain_var.get()),
                draw_mouse=bool(self._cursor_var.get()),
                window_title=win_title,
                force_cpu_encoder=force_cpu,
            )
        except Exception as exc:
            self._set_controls_enabled(True)
            self._record_btn.configure(
                text="●  Start Recording",
                fg_color=COLOR_RECORDING,
                hover_color=COLOR_RECORDING_HOVER,
            )
            messagebox.showerror("Recording Error", str(exc))
            return

        self._last_bytes = 0
        self._last_byte_time = time.perf_counter()
        self._update_status_badge(RecorderState.RECORDING)
        self._update_telemetry_sidebar()
        self._record_btn.configure(
            text="■  Stop Recording",
            fg_color="#334155",
            hover_color="#475569",
        )
        mode_info = (
            f"Recording • Engine: {self._recorder.active_engine.value} ({self._recorder.active_encoder_mode})"
        )
        if warnings:
            mode_info = f"{mode_info} | Warning: {'; '.join(warnings)}"
        self._footer_label.configure(text=mode_info)

    def _stop_recording(self) -> None:
        self._update_status_badge(RecorderState.FINALIZING)
        self._record_btn.configure(state="disabled", text="Finalizing...")
        self._footer_label.configure(text="Stopping FFmpeg cleanly via 'q' and muxing audio...")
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
        self._rate_label.configure(text="0.0 MB/s")

        if error is not None:
            self._footer_label.configure(text="Finalization failed.")
            messagebox.showerror("Finalization Error", str(error))
        elif final_path is not None:
            size_text = format_size(final_path.stat().st_size) if final_path.exists() else ""
            self._footer_label.configure(text=f"Saved: {final_path.name} ({size_text})")
            self._update_telemetry_sidebar()
            self._refresh_clips_views()

        if self._closing:
            self._shutdown_and_destroy()

    def _take_screenshot(self) -> None:
        win_title = self._window_map.get(self._source_var.get())
        draw_mouse = bool(self._cursor_var.get())
        self._snap_btn.configure(state="disabled")

        def worker() -> None:
            try:
                shot = self._recorder.take_screenshot(
                    self._output_dir, draw_mouse=draw_mouse, window_title=win_title
                )
                self.after(
                    0,
                    lambda p=shot: (
                        self._snap_btn.configure(state="normal"),
                        self._footer_label.configure(text=f"Screenshot saved: {p.name}"),
                    ),
                )
            except Exception as exc:
                self.after(
                    0,
                    lambda e=exc: (
                        self._snap_btn.configure(state="normal"),
                        messagebox.showerror("Screenshot Error", str(e)),
                    ),
                )

        threading.Thread(target=worker, daemon=True).start()

    def _poll_live_stats(self) -> None:
        self._poll_tick += 1
        if self._recorder.state == RecorderState.RECORDING:
            elapsed, byte_count = self._recorder.get_live_stats()
            total_sec = int(elapsed)
            hrs, rem = divmod(total_sec, 3600)
            mins, secs = divmod(rem, 60)
            self._timer_label.configure(text=f"{hrs:02d}:{mins:02d}:{secs:02d}")
            self._size_label.configure(text=format_size(byte_count))

            now = time.perf_counter()
            dt = max(0.1, now - self._last_byte_time)
            mb_per_sec = max(0.0, (byte_count - self._last_bytes) / (1024 * 1024) / dt)
            self._rate_label.configure(text=f"{mb_per_sec:.1f} MB/s")
            self._last_bytes = byte_count
            self._last_byte_time = now

            sys_lvl, mic_lvl = self._recorder.get_audio_levels()
            self._sys_meter.set(sys_lvl)
            self._mic_meter.set(mic_lvl)

            self._pulse_on = not self._pulse_on
            self._status_badge.configure(text="● REC" if self._pulse_on else "○ REC")
        elif self._recorder.state == RecorderState.IDLE:
            if self._timer_label.cget("text") != "00:00:00":
                self._timer_label.configure(text="00:00:00")
                self._size_label.configure(text="0 B")
                self._rate_label.configure(text="0.0 MB/s")
                self._sys_meter.set(0.0)
                self._mic_meter.set(0.0)

        if self._poll_tick % 5 == 0:
            self._refresh_ram_label()

        self.after(400, self._poll_live_stats)

    # ------------------------------------------------------------------ #
    # Audio, Folder, Cleanup, & Clip Library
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

    def _on_gain_changed(self, is_system: bool, value: float) -> None:
        pct = int(round(value * 100))
        if is_system:
            self._sys_gain_lbl.configure(text=f"Gain {pct}%")
        else:
            self._mic_gain_lbl.configure(text=f"Gain {pct}%")
        self._save_settings()

    def _choose_output_folder(self) -> None:
        chosen = filedialog.askdirectory(initialdir=str(self._output_dir))
        if chosen:
            self._output_dir = Path(chosen)
            self._output_dir.mkdir(parents=True, exist_ok=True)
            self._folder_label.configure(text=_truncate_path(self._output_dir, 36))
            self._update_telemetry_sidebar()
            self._save_settings()
            self._refresh_clips_views()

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

    def _run_manual_cleanup(self) -> None:
        deleted = cleanup_old_recordings(self._output_dir, max_age_days=7)
        self._footer_label.configure(
            text=f"Cleanup complete: removed {len(deleted)} file(s) older than 7 days."
        )
        self._update_telemetry_sidebar()
        self._refresh_clips_views()

    def _refresh_clips_views(self) -> None:
        all_items = list_recent_recordings(self._output_dir, limit=40)
        self._populate_clip_list(self._studio_clips_frame, all_items[:4], compact=True)

        query = self._search_var.get().strip().lower() if hasattr(self, "_search_var") else ""
        filtered = [i for i in all_items if query in i["name"].lower()] if query else all_items
        self._populate_clip_list(self._clips_scroll, filtered, compact=False)

    def _populate_clip_list(
        self, container: ctk.CTkScrollableFrame, items: list[dict], compact: bool
    ) -> None:
        for child in container.winfo_children():
            child.destroy()

        if not items:
            msg = (
                "No recordings yet. Press F9 or Start Recording."
                if compact
                else "No matching recordings found."
            )
            ctk.CTkLabel(
                container,
                text=msg,
                font=ctk.CTkFont(size=12),
                text_color=COLOR_TEXT_DIM,
            ).grid(row=0, column=0, pady=18)
            return

        for idx, item in enumerate(items):
            row = ctk.CTkFrame(container, fg_color=COLOR_CARD_ALT, corner_radius=8)
            row.grid(row=idx, column=0, sticky="ew", padx=4, pady=3)
            row.grid_columnconfigure(0, weight=1)

            ts_str = datetime.fromtimestamp(item["mtime"]).strftime("%b %d, %H:%M")
            ctk.CTkLabel(
                row,
                text=f"{item['name']}   •   {format_size(item['size_bytes'])}   •   {ts_str}",
                font=ctk.CTkFont(size=12),
                text_color=COLOR_TEXT_MAIN,
                anchor="w",
            ).grid(row=0, column=0, sticky="ew", padx=10, pady=5)

            is_prot = item["protected"]
            col = 1
            ctk.CTkButton(
                row,
                text="★ Kept" if is_prot else "☆ Keep",
                width=68,
                height=24,
                font=ctk.CTkFont(size=11, weight="bold" if is_prot else "normal"),
                fg_color=COLOR_PROTECTED if is_prot else "#283144",
                text_color="#111318" if is_prot else "#FFFFFF",
                hover_color="#D97706" if is_prot else "#334155",
                command=lambda p=item["path"]: self._toggle_keep_recording(p),
            ).grid(row=0, column=col, padx=(4, 4), pady=4)
            col += 1

            if not compact:
                ctk.CTkButton(
                    row,
                    text="Rename",
                    width=62,
                    height=24,
                    font=ctk.CTkFont(size=11),
                    fg_color="#283144",
                    hover_color="#334155",
                    command=lambda p=item["path"]: self._rename_recording_prompt(p),
                ).grid(row=0, column=col, padx=(0, 4), pady=4)
                col += 1

            ctk.CTkButton(
                row,
                text="▶ Open",
                width=60,
                height=24,
                font=ctk.CTkFont(size=11),
                fg_color=COLOR_ACCENT,
                hover_color=COLOR_ACCENT_HOVER,
                command=lambda p=item["path"]: os.startfile(str(p)),
            ).grid(row=0, column=col, padx=(0, 4 if not compact else 8), pady=4)
            col += 1

            if not compact:
                ctk.CTkButton(
                    row,
                    text="✕",
                    width=26,
                    height=24,
                    font=ctk.CTkFont(size=11, weight="bold"),
                    fg_color="#283144",
                    hover_color=COLOR_RECORDING,
                    command=lambda p=item["path"], prot=is_prot: self._delete_recording(p, prot),
                ).grid(row=0, column=col, padx=(0, 8), pady=4)

    def _rename_recording_prompt(self, file_path: Path) -> None:
        dialog = ctk.CTkInputDialog(
            text=f"New name for '{file_path.name}' (without extension):",
            title="Rename Recording",
        )
        new_stem = dialog.get_input()
        if not new_stem:
            return
        try:
            renamed = rename_recording(file_path, new_stem)
            self._footer_label.configure(text=f"Renamed to: {renamed.name}")
            self._refresh_clips_views()
        except Exception as exc:
            messagebox.showerror("Rename Error", str(exc))

    def _delete_recording(self, file_path: Path, is_protected_file: bool) -> None:
        prompt = f"Delete '{file_path.name}' permanently?"
        if is_protected_file:
            prompt = f"'{file_path.name}' is marked KEEP.\nAre you sure you want to delete it?"
        if not messagebox.askyesno("Confirm Delete", prompt):
            return
        try:
            delete_recording(file_path)
            self._footer_label.configure(text=f"Deleted: {file_path.name}")
            self._update_telemetry_sidebar()
            self._refresh_clips_views()
        except Exception as exc:
            messagebox.showerror("Delete Error", str(exc))

    def _toggle_keep_recording(self, file_path: Path) -> None:
        try:
            new_path = toggle_protect_recording(file_path)
            self._footer_label.configure(text=f"Updated protection: {new_path.name}")
            self._refresh_clips_views()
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
        self._bind_hotkey_btn.configure(text="Press key...")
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
        self._bind_hotkey_btn.configure(text="Set Key...")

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
        if self._countdown_after_id is not None:
            self._cancel_countdown()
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
