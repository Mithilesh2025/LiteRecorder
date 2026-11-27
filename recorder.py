"""FFmpeg screen capture, hardware/software encoding, and A/V muxing engine."""

from __future__ import annotations

from collections import deque
import ctypes
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
import logging
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time

from audio import AudioDevice, DualAudioRecorder
from cleanup import TEMP_PREFIX

logger = logging.getLogger(__name__)

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class RecorderState(str, Enum):
    IDLE = "Idle"
    RECORDING = "Recording"
    FINALIZING = "Finalizing"


@dataclass(frozen=True)
class QualityPreset:
    label: str
    bitrate: str
    maxrate: str
    bufsize: str


QUALITY_PRESETS: dict[str, QualityPreset] = {
    "Low 4Mbps": QualityPreset("Low 4Mbps", "4M", "5M", "8M"),
    "Medium 7Mbps": QualityPreset("Medium 7Mbps", "7M", "8M", "14M"),
    "High 12Mbps": QualityPreset("High 12Mbps", "12M", "14M", "24M"),
}


class CaptureEngine(str, Enum):
    GPU_ZERO_COPY = "GPU Zero-Copy"
    DDA_NVENC = "DDA + NVENC"
    DDA_CPU = "DDA + x264"
    GDI_FALLBACK = "GDI Fallback"


@dataclass(frozen=True)
class FFmpegCapabilities:
    ffmpeg_path: str | None
    has_nvenc: bool
    has_ddagrab: bool
    has_gpu_zero_copy: bool = False
    preferred_engine: CaptureEngine = CaptureEngine.GDI_FALLBACK
    version_line: str = ""

    @property
    def is_available(self) -> bool:
        return self.ffmpeg_path is not None

    @property
    def encoder_label(self) -> str:
        return "h264_nvenc (GPU)" if self.has_nvenc else "libx264 (CPU)"

    @property
    def capture_label(self) -> str:
        return "ddagrab (DXGI)" if self.has_ddagrab else "gdigrab (GDI)"


def find_ffmpeg() -> str | None:
    """Locate ffmpeg executable in PATH or standard Windows WinGet directories."""
    found = shutil.which("ffmpeg")
    if found:
        return found

    local_app_data = os.environ.get("LOCALAPPDATA", "")
    candidates: list[Path] = []
    if local_app_data:
        winget_link = Path(local_app_data) / "Microsoft" / "WinGet" / "Links" / "ffmpeg.exe"
        candidates.append(winget_link)

        packages_dir = Path(local_app_data) / "Microsoft" / "WinGet" / "Packages"
        if packages_dir.is_dir():
            for match in packages_dir.glob("Gyan.FFmpeg*/**/bin/ffmpeg.exe"):
                candidates.append(match)

    program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    candidates.append(Path(program_files) / "ffmpeg" / "bin" / "ffmpeg.exe")
    candidates.append(Path(r"C:\ffmpeg\bin\ffmpeg.exe"))

    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)

    return None


def _run_probe(cmd: list[str], timeout: float = 6.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=_NO_WINDOW,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except Exception as exc:
        return -1, "", str(exc)


def probe_ffmpeg_capabilities(ffmpeg_path: str | None = None) -> FFmpegCapabilities:
    """Detect FFmpeg availability, NVENC hardware encoding, and ddagrab support."""
    exe = ffmpeg_path or find_ffmpeg()
    if not exe:
        return FFmpegCapabilities(
            ffmpeg_path=None,
            has_nvenc=False,
            has_ddagrab=False,
            version_line="FFmpeg not found",
        )

    rc, out, _ = _run_probe([exe, "-version"])
    version_line = out.splitlines()[0].strip() if rc == 0 and out else "FFmpeg detected"

    # Verify h264_nvenc actually initializes on this GPU/driver, not just listed.
    nvenc_rc, _, _ = _run_probe(
        [
            exe,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=256x256:r=30",
            "-frames:v",
            "2",
            "-c:v",
            "h264_nvenc",
            "-preset",
            "p4",
            "-tune",
            "hq",
            "-rc",
            "vbr",
            "-f",
            "null",
            "-",
        ],
        timeout=8.0,
    )
    has_nvenc = nvenc_rc == 0

    # Mode 1 Probe: Pure GPU Zero-Copy (ddagrab D3D11 -> h264_nvenc without hwdownload).
    has_gpu_zero_copy = False
    if has_nvenc:
        zc_rc, _, _ = _run_probe(
            [
                exe,
                "-hide_banner",
                "-loglevel",
                "error",
                "-init_hw_device",
                "d3d11va=dx11",
                "-filter_hw_device",
                "dx11",
                "-filter_complex",
                "ddagrab=0:framerate=30:draw_mouse=1:allow_fallback=1[v]",
                "-map",
                "[v]",
                "-frames:v",
                "2",
                "-c:v",
                "h264_nvenc",
                "-preset",
                "p4",
                "-tune",
                "hq",
                "-rc",
                "vbr",
                "-f",
                "null",
                "-",
            ],
            timeout=8.0,
        )
        has_gpu_zero_copy = zc_rc == 0

    # Mode 2 Probe: DDA + hwdownload (handles dual-GPU laptops cleanly).
    has_ddagrab = has_gpu_zero_copy
    if not has_ddagrab:
        dda_rc, _, _ = _run_probe(
            [
                exe,
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "ddagrab=0:framerate=30:draw_mouse=1:allow_fallback=1",
                "-frames:v",
                "2",
                "-vf",
                "hwdownload,format=bgra",
                "-f",
                "null",
                "-",
            ],
            timeout=8.0,
        )
        has_ddagrab = dda_rc == 0

    if has_gpu_zero_copy:
        preferred_engine = CaptureEngine.GPU_ZERO_COPY
    elif has_ddagrab and has_nvenc:
        preferred_engine = CaptureEngine.DDA_NVENC
    elif has_ddagrab:
        preferred_engine = CaptureEngine.DDA_CPU
    else:
        preferred_engine = CaptureEngine.GDI_FALLBACK

    return FFmpegCapabilities(
        ffmpeg_path=exe,
        has_nvenc=has_nvenc,
        has_ddagrab=has_ddagrab,
        has_gpu_zero_copy=has_gpu_zero_copy,
        preferred_engine=preferred_engine,
        version_line=version_line,
    )


def _drain_stderr(pipe, buffer: deque[str]) -> None:
    """Continuously drain FFmpeg stderr so the OS pipe never blocks."""
    try:
        for raw_line in iter(pipe.readline, b""):
            text = raw_line.decode("utf-8", errors="replace").rstrip()
            if text:
                buffer.append(text)
    except Exception:
        pass
    finally:
        try:
            pipe.close()
        except Exception:
            pass


def list_capturable_windows() -> list[str]:
    """Return visible non-empty top-level window titles on Windows."""
    if os.name != "nt":
        return []
    from ctypes import wintypes

    titles: list[str] = []
    seen: set[str] = set()
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int

    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if title and title != "LiteRecorder" and title not in seen:
            seen.add(title)
            titles.append(title)
        return True

    user32.EnumWindows(enum_proc(callback), 0)
    titles.sort(key=str.lower)
    return titles


class ScreenRecorder:
    """Manages low-overhead FFmpeg video recording, dual audio capture, and final muxing."""

    def __init__(self, capabilities: FFmpegCapabilities | None = None) -> None:
        self.capabilities = capabilities or probe_ffmpeg_capabilities()
        self.state = RecorderState.IDLE

        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._stderr_lines: deque[str] = deque(maxlen=40)
        self._stderr_thread: threading.Thread | None = None

        self._audio = DualAudioRecorder()
        self._start_time = 0.0
        self._temp_video_path: Path | None = None
        self._temp_sys_wav: Path | None = None
        self._temp_mic_wav: Path | None = None
        self._final_output_path: Path | None = None
        self._active_capture_mode = "gdigrab"
        self._active_encoder_mode = "h264_nvenc"
        self._active_engine: CaptureEngine = self.capabilities.preferred_engine
        self._sys_gain = 1.0
        self._mic_gain = 1.0

    @property
    def active_capture_mode(self) -> str:
        return self._active_capture_mode

    @property
    def active_encoder_mode(self) -> str:
        return self._active_encoder_mode

    @property
    def active_engine(self) -> CaptureEngine:
        return self._active_engine

    def refresh_capabilities(self) -> FFmpegCapabilities:
        self.capabilities = probe_ffmpeg_capabilities()
        return self.capabilities

    def set_sys_muted(self, muted: bool) -> None:
        self._audio.set_sys_muted(muted)

    def set_mic_muted(self, muted: bool) -> None:
        self._audio.set_mic_muted(muted)

    def get_audio_levels(self) -> tuple[float, float]:
        """Return normalized (system_peak, mic_peak) levels in [0.0, 1.0]."""
        if self.state != RecorderState.RECORDING:
            return 0.0, 0.0
        return self._audio.get_peak_levels()

    def get_live_stats(self) -> tuple[float, int]:
        """Return (elapsed_seconds, approximate_bytes_written)."""
        if self.state != RecorderState.RECORDING:
            return 0.0, 0

        elapsed = max(0.0, time.perf_counter() - self._start_time)
        total_bytes = self._audio.get_current_bytes()
        if self._temp_video_path is not None and self._temp_video_path.exists():
            try:
                total_bytes += self._temp_video_path.stat().st_size
            except OSError:
                pass
        return elapsed, total_bytes

    def _build_video_cmd(
        self,
        output_path: Path,
        fps: int,
        preset: QualityPreset,
        engine: CaptureEngine,
        use_nvenc: bool,
        draw_mouse: bool = True,
        window_title: str | None = None,
    ) -> list[str]:
        assert self.capabilities.ffmpeg_path is not None
        mouse_flag = "1" if draw_mouse else "0"
        cmd: list[str] = [
            self.capabilities.ffmpeg_path,
            "-y",
            "-hide_banner",
            "-loglevel",
            "warning",
            "-threads",
            "2",
            "-filter_threads",
            "1",
        ]

        if engine == CaptureEngine.GPU_ZERO_COPY and use_nvenc and not window_title:
            # Mode 1: Pure GPU Zero-Copy (ddagrab D3D11 -> h264_nvenc without hwdownload).
            cmd.extend(
                [
                    "-init_hw_device",
                    "d3d11va=dx11",
                    "-filter_hw_device",
                    "dx11",
                    "-filter_complex",
                    f"ddagrab=0:framerate={fps}:draw_mouse={mouse_flag}:allow_fallback=1[vout]",
                    "-map",
                    "[vout]",
                ]
            )
        elif engine in (CaptureEngine.DDA_NVENC, CaptureEngine.DDA_CPU) and not window_title:
            # Mode 2: DDA + hwdownload (supports cross-adapter dual-GPU laptops and x264).
            vf_chain = "hwdownload,format=bgra" if use_nvenc else "hwdownload,format=bgra,format=yuv420p"
            cmd.extend(
                [
                    "-f",
                    "lavfi",
                    "-i",
                    f"ddagrab=0:framerate={fps}:draw_mouse={mouse_flag}:allow_fallback=1",
                    "-vf",
                    vf_chain,
                ]
            )
        else:
            # Mode 3: GDI Fallback (or explicit Window Capture).
            grab_target = f"title={window_title}" if window_title else "desktop"
            cmd.extend(
                [
                    "-f",
                    "gdigrab",
                    "-framerate",
                    str(fps),
                    "-draw_mouse",
                    mouse_flag,
                    "-i",
                    grab_target,
                ]
            )
            if not use_nvenc:
                cmd.extend(["-pix_fmt", "yuv420p"])

        if use_nvenc:
            # -tune hq preserves crisp detail at 7 Mbps; -rc vbr + minimal surface/lookahead buffers.
            cmd.extend(
                [
                    "-c:v",
                    "h264_nvenc",
                    "-preset",
                    "p4",
                    "-tune",
                    "hq",
                    "-rc",
                    "vbr",
                    "-rc-lookahead",
                    "0",
                    "-surfaces",
                    "8",
                    "-bf",
                    "0",
                    "-b_ref_mode",
                    "0",
                    "-no-scenecut",
                    "1",
                    "-b:v",
                    preset.bitrate,
                    "-maxrate",
                    preset.maxrate,
                    "-bufsize",
                    preset.bufsize,
                ]
            )
        else:
            cmd.extend(
                [
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-tune",
                    "zerolatency",
                    "-b:v",
                    preset.bitrate,
                    "-maxrate",
                    preset.maxrate,
                    "-bufsize",
                    preset.bufsize,
                ]
            )

        cmd.extend(["-an", str(output_path)])
        return cmd

    def _spawn_ffmpeg_video(
        self,
        temp_video: Path,
        fps: int,
        preset: QualityPreset,
        engine: CaptureEngine,
        use_nvenc: bool,
        draw_mouse: bool = True,
        window_title: str | None = None,
    ) -> subprocess.Popen:
        cmd = self._build_video_cmd(
            temp_video,
            fps,
            preset,
            engine,
            use_nvenc,
            draw_mouse=draw_mouse,
            window_title=window_title,
        )
        logger.info("Starting FFmpeg (%s): %s", engine.value, " ".join(cmd))
        self._stderr_lines.clear()
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=_NO_WINDOW,
        )
        self._stderr_thread = threading.Thread(
            target=_drain_stderr,
            args=(proc.stderr, self._stderr_lines),
            name="FFmpegStderrDrain",
            daemon=True,
        )
        self._stderr_thread.start()
        return proc

    def _build_engine_chain(
        self, use_nvenc: bool, window_title: str | None
    ) -> list[CaptureEngine]:
        """Return ordered fallback chain: Mode 1 -> Mode 2 -> Mode 3."""
        if window_title:
            return [CaptureEngine.GDI_FALLBACK]

        if not use_nvenc:
            chain: list[CaptureEngine] = []
            if self.capabilities.has_ddagrab:
                chain.append(CaptureEngine.DDA_CPU)
            chain.append(CaptureEngine.GDI_FALLBACK)
            return chain

        chain = []
        if self.capabilities.has_gpu_zero_copy:
            chain.append(CaptureEngine.GPU_ZERO_COPY)
        if self.capabilities.has_ddagrab:
            chain.append(CaptureEngine.DDA_NVENC)
        chain.append(CaptureEngine.GDI_FALLBACK)
        return chain

    def start(
        self,
        output_dir: Path | str,
        fps: int = 60,
        quality_name: str = "Medium 7Mbps",
        sys_device: AudioDevice | None = None,
        mic_device: AudioDevice | None = None,
        sys_muted: bool = False,
        mic_muted: bool = False,
        sys_gain: float = 1.0,
        mic_gain: float = 1.0,
        draw_mouse: bool = True,
        window_title: str | None = None,
        force_cpu_encoder: bool = False,
    ) -> list[str]:
        """Start recording video and audio simultaneously. Returns any non-fatal warnings."""
        with self._lock:
            if self.state != RecorderState.IDLE:
                raise RuntimeError("Recorder is already active.")
            if not self.capabilities.is_available:
                raise RuntimeError("FFmpeg is not installed or could not be found.")

            out_dir = Path(output_dir)
            out_dir.mkdir(parents=True, exist_ok=True)
            if shutil.disk_usage(out_dir).free < 256 * 1024 * 1024:
                raise RuntimeError("Less than 256 MB of free disk space in output folder.")

            stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            self._final_output_path = out_dir / f"Recording_{stamp}.mp4"
            self._temp_video_path = out_dir / f"{TEMP_PREFIX}{stamp}_video.mp4"
            self._temp_sys_wav = out_dir / f"{TEMP_PREFIX}{stamp}_sys.wav"
            self._temp_mic_wav = out_dir / f"{TEMP_PREFIX}{stamp}_mic.wav"
            self._sys_gain = max(0.1, min(3.0, float(sys_gain)))
            self._mic_gain = max(0.1, min(3.0, float(mic_gain)))

            preset = QUALITY_PRESETS.get(quality_name, QUALITY_PRESETS["Medium 7Mbps"])
            use_nvenc = self.capabilities.has_nvenc and not force_cpu_encoder
            engine_chain = self._build_engine_chain(use_nvenc, window_title)

            proc: subprocess.Popen | None = None
            chosen_engine = engine_chain[-1]
            for idx, engine in enumerate(engine_chain):
                proc = self._spawn_ffmpeg_video(
                    self._temp_video_path,
                    fps,
                    preset,
                    engine,
                    use_nvenc,
                    draw_mouse=draw_mouse,
                    window_title=window_title,
                )
                time.sleep(0.35)
                if proc.poll() is None:
                    chosen_engine = engine
                    break
                logger.warning(
                    "Pipeline %s exited early (%s); %s",
                    engine.value,
                    proc.returncode,
                    "trying next fallback." if idx + 1 < len(engine_chain) else "no fallbacks left.",
                )

            if proc is None or proc.poll() is not None:
                err_tail = "\n".join(self._stderr_lines) or (
                    f"Exit code {proc.returncode}" if proc is not None else "Unknown error"
                )
                self._cleanup_temp_files()
                raise RuntimeError(f"FFmpeg failed to start recording:\n{err_tail}")

            self._proc = proc
            self._active_engine = chosen_engine
            self._active_capture_mode = (
                "gdigrab" if chosen_engine == CaptureEngine.GDI_FALLBACK else "ddagrab"
            )
            self._active_encoder_mode = "h264_nvenc" if use_nvenc else "libx264"
            self._start_time = time.perf_counter()

            warnings = self._audio.start(
                start_time=self._start_time,
                sys_device=sys_device,
                mic_device=mic_device,
                sys_wav_path=self._temp_sys_wav,
                mic_wav_path=self._temp_mic_wav,
                sys_muted=sys_muted,
                mic_muted=mic_muted,
            )
            self.state = RecorderState.RECORDING
            return warnings

    def _stop_ffmpeg_cleanly(self) -> None:
        proc = self._proc
        if proc is None:
            return

        if proc.poll() is None:
            try:
                if proc.stdin is not None:
                    proc.stdin.write(b"q\n")
                    proc.stdin.flush()
                    proc.stdin.close()
            except Exception:
                pass

            try:
                proc.wait(timeout=15.0)
            except subprocess.TimeoutExpired:
                logger.warning("FFmpeg did not exit cleanly after 'q'; terminating.")
                proc.terminate()
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)

        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=2.0)
            self._stderr_thread = None
        self._proc = None

    def _mux_recording(
        self,
        video_path: Path,
        sys_wav: Path | None,
        mic_wav: Path | None,
        final_path: Path,
    ) -> None:
        assert self.capabilities.ffmpeg_path is not None

        has_sys = sys_wav is not None and sys_wav.exists() and sys_wav.stat().st_size > 44
        has_mic = mic_wav is not None and mic_wav.exists() and mic_wav.stat().st_size > 44

        if not has_sys and not has_mic:
            shutil.move(str(video_path), str(final_path))
            return

        cmd: list[str] = [
            self.capabilities.ffmpeg_path,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(video_path),
        ]

        if has_sys and has_mic:
            assert sys_wav is not None and mic_wav is not None
            cmd.extend(
                [
                    "-i",
                    str(sys_wav),
                    "-i",
                    str(mic_wav),
                    "-filter_complex",
                    (
                        f"[1:a]aresample=48000,aformat=channel_layouts=stereo,volume={self._sys_gain:.2f}[a1];"
                        f"[2:a]aresample=48000,aformat=channel_layouts=stereo,volume={self._mic_gain:.2f}[a2];"
                        "[a1][a2]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0[aout]"
                    ),
                    "-map",
                    "0:v",
                    "-map",
                    "[aout]",
                ]
            )
        else:
            single_wav = sys_wav if has_sys else mic_wav
            single_gain = self._sys_gain if has_sys else self._mic_gain
            assert single_wav is not None
            cmd.extend(
                [
                    "-i",
                    str(single_wav),
                    "-filter_complex",
                    f"[1:a]aresample=48000,aformat=channel_layouts=stereo,volume={single_gain:.2f}[aout]",
                    "-map",
                    "0:v",
                    "-map",
                    "[aout]",
                ]
            )

        cmd.extend(
            [
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-movflags",
                "+faststart",
                "-shortest",
                str(final_path),
            ]
        )

        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=600,
            creationflags=_NO_WINDOW,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"FFmpeg muxing failed:\n{proc.stderr.strip()}")

    def _cleanup_temp_files(self) -> None:
        for temp_path in (self._temp_video_path, self._temp_sys_wav, self._temp_mic_wav):
            if temp_path is not None and temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError:
                    pass
        self._temp_video_path = None
        self._temp_sys_wav = None
        self._temp_mic_wav = None

    def stop(self) -> Path:
        """Stop recording, finalize the MP4 safely, mux audio, and return final path."""
        with self._lock:
            if self.state != RecorderState.RECORDING:
                raise RuntimeError("No active recording to stop.")
            self.state = RecorderState.FINALIZING

        stop_time = time.perf_counter()
        try:
            sys_wav, mic_wav = self._audio.stop(stop_time)
            self._stop_ffmpeg_cleanly()

            if self._temp_video_path is None or not self._temp_video_path.exists():
                err_tail = "\n".join(self._stderr_lines)
                raise RuntimeError(f"Video file was not created.\n{err_tail}")

            assert self._final_output_path is not None
            self._mux_recording(
                self._temp_video_path,
                sys_wav,
                mic_wav,
                self._final_output_path,
            )
            final_path = self._final_output_path
            self._cleanup_temp_files()
            return final_path
        finally:
            with self._lock:
                self.state = RecorderState.IDLE

    def take_screenshot(
        self,
        output_dir: Path | str,
        draw_mouse: bool = True,
        window_title: str | None = None,
    ) -> Path:
        """Capture an instant single-frame PNG screenshot using zero idle memory."""
        if not self.capabilities.is_available or self.capabilities.ffmpeg_path is None:
            raise RuntimeError("FFmpeg is not installed or could not be found.")

        out_dir = Path(output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        out_path = out_dir / f"Screenshot_{stamp}.png"
        mouse_flag = "1" if draw_mouse else "0"

        if self.capabilities.has_ddagrab and not window_title:
            cmd = [
                self.capabilities.ffmpeg_path,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"ddagrab=framerate=30:draw_mouse={mouse_flag}:allow_fallback=1",
                "-frames:v",
                "1",
                "-vf",
                "hwdownload,format=bgra",
                str(out_path),
            ]
        else:
            target = f"title={window_title}" if window_title else "desktop"
            cmd = [
                self.capabilities.ffmpeg_path,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "gdigrab",
                "-draw_mouse",
                mouse_flag,
                "-i",
                target,
                "-frames:v",
                "1",
                str(out_path),
            ]

        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=_NO_WINDOW,
        )
        if proc.returncode != 0 or not out_path.exists():
            raise RuntimeError(f"Screenshot failed:\n{proc.stderr.strip()}")
        return out_path
