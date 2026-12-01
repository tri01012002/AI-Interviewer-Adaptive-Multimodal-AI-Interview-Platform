"""Speech-to-text service adapter placeholder for the voice pipeline."""

from __future__ import annotations


class STTService:
    """Unconfigured legacy adapter; the WebSocket provider path is authoritative."""

    async def transcribe(self, audio_bytes: bytes) -> str:
        if not audio_bytes:
            from voice.real_providers import STTProviderError

            raise STTProviderError("INVALID_AUDIO", "Audio is empty.")
        from voice.real_providers import STTProviderError

        raise STTProviderError("STT_UNAVAILABLE", "Speech-to-text is not configured.")
