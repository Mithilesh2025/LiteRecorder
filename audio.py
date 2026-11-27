"""WASAPI loopback and microphone audio capture using PyAudioWPatch."""

from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path
import queue
import threading
import time
import wave

import numpy as np
import pyaudiowpatch as pyaudio

logger = logging.getLogger(__name__)

_SILENCE_CHUNK_SECONDS = 0.5
_GAP_THRESHOLD_SECONDS = 0.05


@dataclass(frozen=True)
class AudioDevice:
    """Represents a selectable WASAPI audio endpoint."""

    index: int
    name: str
    channels: int
    sample_rate: int
    is_loopback: bool
    is_default: bool = False

    @property
    def label(self) -> str:
        prefix = "[Default] " if self.is_default else ""
        return f"{prefix}{self.name}"


def list_wasapi_devices() -> tuple[list[AudioDevice], list[AudioDevice]]:
    """Enumerate Windows WASAPI loopback (system) and microphone input devices."""
    loopbacks: list[AudioDevice] = []
    mics: list[AudioDevice] = []

    p = pyaudio.PyAudio()
    try:
        try:
            wasapi_info = p.get_host_api_info_by_type(pyaudio.paWASAPI)
        except OSError:
            logger.warning("WASAPI host API not available on this system.")
            return loopbacks, mics

        wasapi_idx = wasapi_info["index"]
        default_out_idx = wasapi_info.get("defaultOutputDevice", -1)
        default_in_idx = wasapi_info.get("defaultInputDevice", -1)

        default_out_name = ""
        if default_out_idx >= 0:
            try:
                default_out_name = p.get_device_info_by_index(default_out_idx)["name"]
            except OSError:
                default_out_name = ""

        seen_loopback_indices: set[int] = set()
        try:
            for dev in p.get_loopback_device_info_generator():
                idx = int(dev["index"])
                seen_loopback_indices.add(idx)
                name = str(dev["name"])
                channels = max(1, int(dev.get("maxInputChannels", 2)))
                rate = max(8000, int(dev.get("defaultSampleRate", 48000)))
                is_def = bool(default_out_name and default_out_name in name)
                loopbacks.append(
                    AudioDevice(
                        index=idx,
                        name=name,
                        channels=channels,
                        sample_rate=rate,
                        is_loopback=True,
                        is_default=is_def,
                    )
                )
        except Exception as exc:
            logger.debug("Loopback generator fallback triggered: %s", exc)

        for idx in range(p.get_device_count()):
            try:
                dev = p.get_device_info_by_index(idx)
            except OSError:
                continue

            if dev.get("hostApi") != wasapi_idx:
                continue

            is_lb = bool(dev.get("isLoopbackDevice", False))
            max_in = int(dev.get("maxInputChannels", 0))
            if max_in <= 0:
                continue

            name = str(dev["name"])
            rate = max(8000, int(dev.get("defaultSampleRate", 48000)))

            if is_lb:
                if idx not in seen_loopback_indices:
                    is_def = bool(default_out_name and default_out_name in name)
                    loopbacks.append(
                        AudioDevice(
                            index=idx,
                            name=name,
                            channels=max_in,
                            sample_rate=rate,
                            is_loopback=True,
                            is_default=is_def,
                        )
                    )
            else:
                mics.append(
                    AudioDevice(
                        index=idx,
                        name=name,
                        channels=max_in,
                        sample_rate=rate,
                        is_loopback=False,
                        is_default=(idx == default_in_idx),
                    )
                )
    finally:
        p.terminate()

    loopbacks.sort(key=lambda d: (not d.is_default, d.name.lower()))
    mics.sort(key=lambda d: (not d.is_default, d.name.lower()))
    return loopbacks, mics


class AudioStreamRecorder:
    """Streams a single WASAPI audio input or loopback device straight to a WAV file.

    Uses a non-blocking PortAudio callback plus a background writer thread with
    wall-clock silence padding so WASAPI loopback silence never blocks or causes A/V drift.
    """

    def __init__(
        self,
        pa_instance: pyaudio.PyAudio,
        device: AudioDevice,
        output_wav: Path,
        muted: bool = False,
        frames_per_buffer: int = 1024,
    ) -> None:
        self._pa = pa_instance
        self.device = device
        self.output_wav = Path(output_wav)
        self._frames_per_buffer = frames_per_buffer

        self._muted_event = threading.Event()
        if muted:
            self._muted_event.set()

        self._stop_event = threading.Event()
        self._queue: queue.Queue[tuple[float, int, bytes] | None] = queue.Queue(maxsize=200)
        self._stream = None
        self._writer_thread: threading.Thread | None = None
        self._wav_file: wave.Wave_write | None = None

        self._use_float32 = False
        self._start_time = 0.0
        self._stop_time = 0.0
        self._frames_written = 0
        self._bytes_written = 0
        self._peak_level = 0.0
        self._error: Exception | None = None

    @property
    def bytes_written(self) -> int:
        return self._bytes_written

    @property
    def peak_level(self) -> float:
        return 0.0 if self._muted_event.is_set() else self._peak_level

    @property
    def error(self) -> Exception | None:
        return self._error

    def set_muted(self, muted: bool) -> None:
        if muted:
            self._muted_event.set()
        else:
            self._muted_event.delete()

    def start(self, start_time: float) -> None:
        self._start_time = start_time
        self._frames_written = 0
        self._bytes_written = 0
        self._stop_event.clear()

        self.output_wav.parent.mkdir(parents=True, exist_ok=True)
        self._wav_file = wave.open(str(self.output_wav), "wb")
        self._wav_file.setnchannels(self.device.channels)
        self._wav_file.setsampwidth(2)  # 16-bit PCM
        self._wav_file.setframerate(self.device.sample_rate)

        try:
            self._stream = self._open_stream(pyaudio.paInt16)
            self._use_float32 = False
        except OSError:
            self._stream = self._open_stream(pyaudio.paFloat32)
            self._use_float32 = True

        self._writer_thread = threading.Thread(
            target=self._writer_loop,
            name=f"AudioWriter-{self.device.index}",
            daemon=True,
        )
        self._writer_thread.start()
        self._stream.start_stream()

    def _open_stream(self, sample_format: int):
        return self._pa.open(
            format=sample_format,
            channels=self.device.channels,
            rate=self.device.sample_rate,
            input=True,
            input_device_index=self.device.index,
            frames_per_buffer=self._frames_per_buffer,
            stream_callback=self._audio_callback,
        )

    def _audio_callback(self, in_data, frame_count, time_info, status_flags):
        if not self._stop_event.is_set() and in_data:
            try:
                self._queue.put_nowait((time.perf_counter(), frame_count, in_data))
            except queue.Full:
                # Hard-cap memory if disk I/O stalls briefly.
                pass
        return (None, pyaudio.paContinue)

    def _write_silence_frames(self, frame_count: int) -> None:
        if frame_count <= 0 or self._wav_file is None:
            return
        max_chunk = max(1, int(self.device.sample_rate * _SILENCE_CHUNK_SECONDS))
        bytes_per_frame = self.device.channels * 2
        remaining = frame_count
        chunk_buf = b"\x00" * (min(remaining, max_chunk) * bytes_per_frame)

        while remaining > 0:
            take = min(remaining, max_chunk)
            data = chunk_buf if len(chunk_buf) == take * bytes_per_frame else b"\x00" * (take * bytes_per_frame)
            self._wav_file.writeframesraw(data)
            self._frames_written += take
            self._bytes_written += len(data)
            remaining -= take

    def _to_int16_pcm(self, raw_bytes: bytes) -> bytes:
        if not self._use_float32:
            return raw_bytes
        samples = np.frombuffer(raw_bytes, dtype=np.float32)
        pcm16 = (np.clip(samples, -1.0, 1.0) * 32767.0).astype(np.int16)
        return pcm16.tobytes()

    def _writer_loop(self) -> None:
        gap_threshold = int(self.device.sample_rate * _GAP_THRESHOLD_SECONDS)
        try:
            while not self._stop_event.is_set() or not self._queue.empty():
                try:
                    item = self._queue.get(timeout=0.2)
                except queue.Empty:
                    if not self._stop_event.is_set() and self._wav_file is not None:
                        # Keep disk timeline moving during prolonged WASAPI silence.
                        now = time.perf_counter()
                        target = int((now - self._start_time - 0.25) * self.device.sample_rate)
                        if target - self._frames_written > gap_threshold:
                            self._write_silence_frames(target - self._frames_written)
                    continue

                if item is None:
                    break

                chunk_time, frame_count, raw_bytes = item
                chunk_start_frames = (
                    round((chunk_time - self._start_time) * self.device.sample_rate)
                    - frame_count
                )
                if chunk_start_frames - self._frames_written > gap_threshold:
                    self._write_silence_frames(chunk_start_frames - self._frames_written)

                if self._muted_event.is_set():
                    self._peak_level = 0.0
                    self._write_silence_frames(frame_count)
                elif self._wav_file is not None:
                    pcm_bytes = self._to_int16_pcm(raw_bytes)
                    # Zero-copy strided peak estimate for UI meter.
                    samples = np.frombuffer(pcm_bytes, dtype=np.int16)[::8]
                    if samples.size > 0:
                        self._peak_level = min(1.0, float(np.max(np.abs(samples))) / 32768.0)
                    self._wav_file.writeframesraw(pcm_bytes)
                    self._frames_written += frame_count
                    self._bytes_written += len(pcm_bytes)

            if self._stop_time > self._start_time:
                expected_total = round((self._stop_time - self._start_time) * self.device.sample_rate)
                if expected_total > self._frames_written:
                    self._write_silence_frames(expected_total - self._frames_written)
        except Exception as exc:
            self._error = exc
            logger.exception("Audio writer error for %s", self.device.name)
        finally:
            if self._wav_file is not None:
                try:
                    self._wav_file.close()
                except Exception:
                    pass
                self._wav_file = None

    def stop(self, stop_time: float) -> Path | None:
        self._stop_time = stop_time
        self._stop_event.set()

        if self._stream is not None:
            try:
                if self._stream.is_active():
                    self._stream.stop_stream()
            except Exception:
                pass
            try:
                self._stream.close()
            except Exception:
                pass
            self._stream = None

        self._peak_level = 0.0
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._writer_thread is not None:
            self._writer_thread.join(timeout=5.0)
            self._writer_thread = None

        return self.output_wav if self.output_wav.exists() else None


class DualAudioRecorder:
    """Coordinates simultaneous WASAPI loopback and microphone recording."""

    def __init__(self) -> None:
        self._pa: pyaudio.PyAudio | None = None
        self._sys_recorder: AudioStreamRecorder | None = None
        self._mic_recorder: AudioStreamRecorder | None = None

    def start(
        self,
        start_time: float,
        sys_device: AudioDevice | None,
        mic_device: AudioDevice | None,
        sys_wav_path: Path,
        mic_wav_path: Path,
        sys_muted: bool = False,
        mic_muted: bool = False,
    ) -> list[str]:
        """Start selected audio streams and return any non-fatal warnings."""
        warnings: list[str] = []
        self._pa = pyaudio.PyAudio()

        if sys_device is not None:
            rec = AudioStreamRecorder(
                self._pa, sys_device, sys_wav_path, muted=sys_muted
            )
            try:
                rec.start(start_time)
                self._sys_recorder = rec
            except Exception as exc:
                warnings.append(f"System audio failed ({sys_device.name}): {exc}")
                logger.warning("Failed to start system audio: %s", exc)

        if mic_device is not None:
            rec = AudioStreamRecorder(
                self._pa, mic_device, mic_wav_path, muted=mic_muted
            )
            try:
                rec.start(start_time)
                self._mic_recorder = rec
            except Exception as exc:
                warnings.append(f"Microphone failed ({mic_device.name}): {exc}")
                logger.warning("Failed to start microphone: %s", exc)

        return warnings

    def set_sys_muted(self, muted: bool) -> None:
        if self._sys_recorder is not None:
            self._sys_recorder.set_muted(muted)

    def set_mic_muted(self, muted: bool) -> None:
        if self._mic_recorder is not None:
            self._mic_recorder.set_muted(muted)

    def get_current_bytes(self) -> int:
        total = 0
        if self._sys_recorder is not None:
            total += self._sys_recorder.bytes_written
        if self._mic_recorder is not None:
            total += self._mic_recorder.bytes_written
        return total

    def get_peak_levels(self) -> tuple[float, float]:
        sys_peak = self._sys_recorder.peak_level if self._sys_recorder is not None else 0.0
        mic_peak = self._mic_recorder.peak_level if self._mic_recorder is not None else 0.0
        return sys_peak, mic_peak

    def stop(self, stop_time: float) -> tuple[Path | None, Path | None]:
        sys_path: Path | None = None
        mic_path: Path | None = None

        if self._sys_recorder is not None:
            sys_path = self._sys_recorder.stop(stop_time)
            self._sys_recorder = None

        if self._mic_recorder is not None:
            mic_path = self._mic_recorder.stop(stop_time)
            self._mic_recorder = None

        if self._pa is not None:
            try:
                self._pa.terminate()
            except Exception:
                pass
            self._pa = None

        return sys_path, mic_path
