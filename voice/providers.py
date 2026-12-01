"""Provider-neutral voice interfaces and deterministic test providers."""
from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol

from voice.contracts import AudioFormat, STTEvent


class VADProvider(Protocol):
    async def detect(self, audio: bytes, audio_format: AudioFormat) -> bool: ...

class STTProvider(Protocol):
    async def start_session(self, utterance_id: str, audio_format: AudioFormat) -> None: ...
    async def send_audio(self, utterance_id: str, audio: bytes) -> AsyncIterator[STTEvent]: ...
    async def end_utterance(self, utterance_id: str) -> AsyncIterator[STTEvent]: ...
    # Optional: release provider-side audio for an utterance. Must be safe to
    # call repeatedly and for unknown ids. Callers use getattr() to detect it.
    async def cancel_utterance(self, utterance_id: str) -> None: ...
    async def close(self) -> None: ...

class TTSProvider(Protocol):
    async def stream(self, text: str) -> AsyncIterator[bytes]: ...
    async def close(self) -> None: ...

def get_provider(provider_name: str, provider_type: str, **kwargs) -> VADProvider | STTProvider | TTSProvider:
    """Factory function for provider selection."""
    if provider_type == "vad":
        if provider_name == "fake":
            return FakeVADProvider()
        raise ValueError(f"Unknown VAD provider: {provider_name}")
    if provider_type == "stt":
        return _get_stt_provider(provider_name, **kwargs)
    if provider_type == "tts":
        return _get_tts_provider(provider_name, **kwargs)
    raise ValueError(f"Unknown provider type: {provider_type}")


def _get_stt_provider(provider_name: str, **kwargs) -> STTProvider:
    if provider_name == "fake":
        return FakeSTTProvider()
    if provider_name == "none":
        return UnavailableSTTProvider()
    if provider_name == "assemblylabs":
        from voice.real_providers import AssemblyAISTTProvider

        return AssemblyAISTTProvider(**kwargs)
    raise ValueError(f"Unknown STT provider: {provider_name}")


def _get_tts_provider(provider_name: str, **kwargs) -> TTSProvider:
    if provider_name == "fake":
        return FakeTTSProvider()
    if provider_name == "none":
        return UnavailableTTSProvider()
    if provider_name == "elevenlabs":
        from voice.real_providers import ElevenLabsTTSProvider

        return ElevenLabsTTSProvider(**kwargs)
    raise ValueError(f"Unknown TTS provider: {provider_name}")


class UnavailableSTTProvider:
    provider_name = "unavailable"
    model = "none"

    @staticmethod
    def _error():
        from voice.real_providers import STTProviderError

        return STTProviderError("STT_UNAVAILABLE", "Speech-to-text is not configured.")

    async def start_session(self, utterance_id: str, audio_format: AudioFormat) -> None:
        raise self._error()

    async def send_audio(self, utterance_id: str, audio: bytes) -> AsyncIterator[STTEvent]:
        if False:
            yield STTEvent(utterance_id=utterance_id, text="")
        raise self._error()

    async def end_utterance(self, utterance_id: str) -> AsyncIterator[STTEvent]:
        if False:
            yield STTEvent(utterance_id=utterance_id, text="")
        raise self._error()

    async def cancel_utterance(self, utterance_id: str) -> None:
        return None

    async def close(self) -> None:
        return None


class UnavailableTTSProvider:
    provider_name = "unavailable"
    model = "none"

    async def stream(self, text: str) -> AsyncIterator[bytes]:
        from voice.real_providers import TTSProviderError

        raise TTSProviderError("TTS_UNAVAILABLE", "Text-to-speech is not configured.")
        if False:
            yield b""

    async def close(self) -> None:
        return None

class FakeVADProvider:
    async def detect(self, audio: bytes, audio_format: AudioFormat) -> bool:
        return bool(audio)

class FakeSTTProvider:
    provider_name = "fake"
    model = "deterministic-fake"

    def __init__(
        self,
        final_text: str = "I used Python in production.",
        *,
        segments=None,
        confidence: float | None = None,
    ) -> None:
        self.final_text = final_text
        self.segments = segments or []
        self.confidence = confidence
        self.started: list[str] = []
        self.audio: dict[str, bytearray] = {}

    async def start_session(self, utterance_id: str, audio_format: AudioFormat) -> None:
        self.started.append(utterance_id)
        self.audio[utterance_id] = bytearray()

    async def send_audio(self, utterance_id: str, audio: bytes) -> AsyncIterator[STTEvent]:
        self.audio.setdefault(utterance_id, bytearray()).extend(audio)
        yield STTEvent(utterance_id=utterance_id, text="I used Python", is_final=False)

    async def end_utterance(self, utterance_id: str) -> AsyncIterator[STTEvent]:
        # The utterance's audio is consumed by finalization; never keep it.
        self.audio.pop(utterance_id, None)
        yield STTEvent(
            utterance_id=utterance_id,
            text=self.final_text,
            is_final=True,
            confidence=self.confidence,
            segments=self.segments,
        )

    async def cancel_utterance(self, utterance_id: str) -> None:
        self.audio.pop(utterance_id, None)

    async def close(self) -> None:
        self.audio.clear()

class FakeTTSProvider:
    provider_name = "fake"
    model = "deterministic-fake"

    def __init__(self, chunk_size: int = 8) -> None:
        self.chunk_size = chunk_size

    async def stream(self, text: str) -> AsyncIterator[bytes]:
        encoded = text.encode("utf-8")
        for index in range(0, len(encoded), self.chunk_size):
            yield encoded[index:index + self.chunk_size]

    async def close(self) -> None:
        return None
