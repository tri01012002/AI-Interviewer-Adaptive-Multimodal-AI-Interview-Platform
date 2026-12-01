"""Text-to-speech service adapter placeholder for the voice pipeline."""

from __future__ import annotations


class TTSService:
    """Unconfigured legacy adapter; the WebSocket provider path is authoritative."""

    async def synthesize(self, text: str) -> bytes:
        if not text.strip():
            return b""
        from voice.real_providers import TTSProviderError

        raise TTSProviderError("TTS_UNAVAILABLE", "Text-to-speech is not configured.")
