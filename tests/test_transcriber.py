from dataclasses import dataclass

from app.speech.transcriber import WhisperTranscriber


@dataclass
class _Segment:
    text: str


class _FakeModel:
    def __init__(self, device: str) -> None:
        self.device = device

    def transcribe(self, path: str, vad_filter: bool):
        if self.device != "cpu":
            raise RuntimeError("Library cublas64_12.dll is not found or cannot be loaded")
        return [_Segment(" I confirm quote 2. ")], None


def test_falls_back_to_cpu_when_cuda_runtime_is_missing(monkeypatch) -> None:
    transcriber = WhisperTranscriber("small", "auto")
    monkeypatch.setattr(transcriber, "_load", lambda: _FakeModel(transcriber._device))

    assert transcriber.transcribe(b"audio", "audio/ogg") == "I confirm quote 2."
    assert transcriber._device == "cpu"
