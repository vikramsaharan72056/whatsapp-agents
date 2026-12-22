"""Voice-note transcription.

``WhisperTranscriber`` runs faster-whisper locally (GPU when available). It is
an optional dependency (``uv sync --extra speech``): without it the app still
handles text, and answers voice notes with a request to type instead.
"""

from __future__ import annotations

import logging
import tempfile
import threading
from pathlib import Path
from typing import Any, Protocol

from app.common.errors import PermanentError

logger = logging.getLogger(__name__)


class Transcriber(Protocol):
    def transcribe(self, audio: bytes, mime_type: str | None) -> str: ...


class UnavailableTranscriber:
    def transcribe(self, audio: bytes, mime_type: str | None) -> str:
        raise PermanentError("speech", "speech-to-text is not installed")


class WhisperTranscriber:
    def __init__(self, model_size: str, device: str) -> None:
        self._model_size = model_size
        self._device = device
        self._model: Any = None
        self._lock = threading.Lock()

    def _load(self) -> Any:
        # Loaded on first use: the model takes seconds to load and most
        # messages are text.
        with self._lock:
            if self._model is None:
                from faster_whisper import WhisperModel

                compute_type = "int8" if self._device == "cpu" else "default"
                self._model = WhisperModel(
                    self._model_size, device=self._device, compute_type=compute_type
                )
            return self._model

    def _fall_back_to_cpu(self) -> None:
        with self._lock:
            self._device = "cpu"
            self._model = None
        logger.warning("speech-to-text: CUDA libraries unavailable, using CPU")

    def transcribe(self, audio: bytes, mime_type: str | None) -> str:
        suffix = ".ogg" if not mime_type or "ogg" in mime_type else ".audio"
        # faster-whisper decodes from a path (via PyAV), so the bytes go to a
        # temporary file that is removed straight after.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / f"voice{suffix}"
            path.write_bytes(audio)
            try:
                text = self._run(path)
            except RuntimeError as exc:
                # A GPU is detected but its CUDA runtime (cuBLAS/cuDNN) is not
                # installed: only visible on the first inference. Use the CPU.
                if self._device == "cpu" or not _is_cuda_runtime_error(exc):
                    raise
                self._fall_back_to_cpu()
                text = self._run(path)
        if not text:
            raise PermanentError("speech", "no speech recognised")
        return text

    def _run(self, path: Path) -> str:
        segments, _info = self._load().transcribe(str(path), vad_filter=True)
        return " ".join(str(segment.text).strip() for segment in segments).strip()


def _is_cuda_runtime_error(exc: RuntimeError) -> bool:
    message = str(exc).lower()
    return any(marker in message for marker in ("cublas", "cudnn", "cuda"))


def build_transcriber(model_size: str, device: str) -> Transcriber:
    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        logger.warning("speech-to-text disabled: faster-whisper not installed")
        return UnavailableTranscriber()
    return WhisperTranscriber(model_size, device)
