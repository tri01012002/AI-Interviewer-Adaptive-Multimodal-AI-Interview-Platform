"""Offline websocket tests: responsiveness, disconnect during processing,
cancel resets binary utterance, clean normal disconnect. Fake providers only."""
from __future__ import annotations

import base64
import json
import logging
import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import app
from apps.api.middleware.rate_limit import endpoint_rate_limiter
from apps.api.websocket import interview as ws_module
from config import settings
from infrastructure.rate_limiter import InMemoryFixedWindowCounter
from services.database import (
    InterviewCriterionAssessmentRecord,
    InterviewTurnRecord,
    SessionLocal,
)
from tests.unit.tenant_test_utils import (
    create_candidate_through_invitation,
    create_tenant,
    start_interview,
)
from voice.contracts import TranscriptSegment
from voice.providers import FakeSTTProvider, FakeTTSProvider, FakeVADProvider

SAFETY_SECONDS = 10.0


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings, "VOICE_ENABLED", True)
    monkeypatch.setattr(settings, "STT_PROVIDER", "fake")
    monkeypatch.setattr(settings, "TTS_PROVIDER", "fake")
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def voice_target(client: TestClient):
    tenant = create_tenant(client)
    _candidate, headers, profile, _invitation = create_candidate_through_invitation(client, tenant)
    start = start_interview(client, tenant, profile["candidate_id"])
    token = headers["Authorization"].removeprefix("Bearer ")
    return f"/ws/interview/{start['interview_id']}/voice?token={token}", tenant.organization_id


def connect(client: TestClient, url: str, organization_id: str):
    websocket = client.websocket_connect(url)
    socket = websocket.__enter__()
    socket.send_json({"type": "authorize", "organization_id": organization_id})
    assert socket.receive_json()["type"] == "session.ready"
    return websocket, socket


def send_utterance(socket, utterance_id: str) -> None:
    socket.send_json({"type": "audio.start", "utterance_id": utterance_id})
    socket.send_json({
        "type": "audio.chunk",
        "utterance_id": utterance_id,
        "audio_format": "pcm_s16le/16000/1",
        "audio_base64": base64.b64encode(b"\x00\x00").decode("ascii"),
    })
    assert socket.receive_json()["type"] == "transcript.partial"


class BlockingSubmit:
    """Wraps the real submit_answer; blocks on a threading.Event first."""

    def __init__(self, original) -> None:
        self.original = original
        self.entered = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.results: list[dict] = []
        timer = threading.Timer(SAFETY_SECONDS, self.release.set)
        timer.daemon = True
        timer.start()

    def __call__(self, *args, **kwargs):
        self.entered.set()
        try:
            self.release.wait()
            result = self.original(*args, **kwargs)
            self.results.append(result)
            return result
        finally:
            self.finished.set()


def receive_until(socket, final_type: str) -> list[dict]:
    events = []
    while True:
        event = socket.receive_json()
        events.append(event)
        if event["type"] == final_type or event["type"] == "error":
            return events


def test_socket_stays_responsive_while_answer_blocked(client, voice_target, monkeypatch):
    url, organization_id = voice_target
    blocker = BlockingSubmit(ws_module.interview_service.submit_answer)
    monkeypatch.setattr(ws_module.interview_service, "submit_answer", blocker)

    first_cm, first = connect(client, url, organization_id)
    second_cm, second = connect(client, url, organization_id)
    try:
        send_utterance(first, "ws-utt-1")
        first.send_json({"type": "audio.end", "utterance_id": "ws-utt-1"})
        assert first.receive_json()["type"] == "transcript.final"
        assert blocker.entered.wait(5)

        # Same socket: control events are still answered.
        first.send_json({"type": "session.start"})
        assert first.receive_json()["type"] == "session.ready"
        first.send_json({"type": "audio.end", "utterance_id": "ws-utt-2"})
        busy = first.receive_json()
        assert busy["code"] == "VOICE_TURN_IN_PROGRESS" and busy["retryable"] is True

        # Another socket: full round trip while the first answer is blocked.
        second.send_json({"type": "session.start"})
        assert second.receive_json()["type"] == "session.ready"
        assert not blocker.release.is_set()

        blocker.release.set()
        events = receive_until(first, "tts.completed")
        types = [event["type"] for event in events]
        assert types[:2] == ["interview.question", "tts.started"]
        assert types[-1] == "tts.completed"
        assert "tts.audio" in types
    finally:
        blocker.release.set()
        first_cm.__exit__(None, None, None)
        second_cm.__exit__(None, None, None)


def test_disconnect_during_answer_processing_completes_turn_quietly(client, voice_target, monkeypatch, caplog):
    url, organization_id = voice_target
    original_submit = ws_module.interview_service.submit_answer
    blocker = BlockingSubmit(original_submit)
    monkeypatch.setattr(ws_module.interview_service, "submit_answer", blocker)
    caplog.set_level(logging.WARNING)

    websocket_cm, socket = connect(client, url, organization_id)
    send_utterance(socket, "ws-disc-1")
    socket.send_json({"type": "audio.end", "utterance_id": "ws-disc-1"})
    assert socket.receive_json()["type"] == "transcript.final"
    assert blocker.entered.wait(5)
    websocket_cm.__exit__(None, None, None)  # client disconnects mid-processing

    blocker.release.set()
    assert blocker.finished.wait(5)
    assert blocker.results, "the submitted DB turn must complete"
    committed_question = blocker.results[0]["current_question"]

    # Retrying the same utterance on a new socket is idempotent (DB turn_id).
    monkeypatch.setattr(ws_module.interview_service, "submit_answer", original_submit)
    retry_cm, retry = connect(client, url, organization_id)
    try:
        send_utterance(retry, "ws-disc-1")
        retry.send_json({"type": "audio.end", "utterance_id": "ws-disc-1"})
        events = receive_until(retry, "tts.completed")
        question = next(event for event in events if event["type"] == "interview.question")
        assert question["question"] == committed_question
        assert events[-1]["type"] == "tts.completed"
    finally:
        retry_cm.__exit__(None, None, None)

    noisy = [r for r in caplog.records if r.levelno >= logging.ERROR and r.name.startswith(("apps.api.websocket", "voice", "root"))]
    assert noisy == []


def test_voice_answer_rate_limit_rejects_later_transcription(client, voice_target, monkeypatch):
    url, organization_id = voice_target
    monkeypatch.setattr(settings, "VOICE_RATE_LIMIT", 1)
    endpoint_rate_limiter.set_backend(InMemoryFixedWindowCounter())

    websocket_cm, socket = connect(client, url, organization_id)
    try:
        send_utterance(socket, "ws-rate-1")
        socket.send_json({"type": "audio.end", "utterance_id": "ws-rate-1"})
        first_answer = receive_until(socket, "tts.completed")
        assert first_answer[-1]["type"] == "tts.completed"

        send_utterance(socket, "ws-rate-2")
        socket.send_json({"type": "audio.end", "utterance_id": "ws-rate-2"})
        limited = socket.receive_json()
        assert limited["type"] == "error"
        assert limited["code"] == "VOICE_RATE_LIMITED"
        assert limited["retryable"] is True
    finally:
        try:
            websocket_cm.__exit__(None, None, None)
        finally:
            endpoint_rate_limiter.set_backend(None)


def test_voice_answer_fails_closed_when_rate_limit_backend_is_unavailable(
    client, voice_target, monkeypatch
):
    class BrokenBackend:
        def hit(self, key, limit, window_seconds):
            raise ConnectionError("synthetic backend outage")

    url, organization_id = voice_target
    monkeypatch.setattr(settings, "RATE_LIMIT_FAIL_OPEN", False)
    endpoint_rate_limiter.set_backend(BrokenBackend())

    websocket_cm, socket = connect(client, url, organization_id)
    try:
        send_utterance(socket, "ws-rate-outage")
        socket.send_json({"type": "audio.end", "utterance_id": "ws-rate-outage"})
        unavailable = socket.receive_json()
        assert unavailable["type"] == "error"
        assert unavailable["code"] == "VOICE_BUSY"
        assert unavailable["retryable"] is True
    finally:
        try:
            websocket_cm.__exit__(None, None, None)
        finally:
            endpoint_rate_limiter.set_backend(None)


def test_cancel_resets_binary_utterance(client, voice_target):
    url, organization_id = voice_target
    websocket_cm, socket = connect(client, url, organization_id)
    try:
        socket.send_json({"type": "audio.start", "utterance_id": "ws-cancel-1"})
        socket.send_bytes(b"\x00\x01" * 10)
        assert socket.receive_json()["type"] == "transcript.partial"
        socket.send_json({"type": "utterance.cancel", "utterance_id": "ws-cancel-1"})
        socket.send_bytes(b"\x00\x01" * 10)
        error = socket.receive_json()
        assert error["code"] == "VOICE_PROTOCOL_ERROR"
        # JSON chunks for the cancelled utterance are rejected as well.
        socket.send_json({
            "type": "audio.chunk",
            "utterance_id": "ws-cancel-1",
            "audio_base64": base64.b64encode(b"late").decode("ascii"),
        })
        assert socket.receive_json()["code"] == "VOICE_PROTOCOL_ERROR"
        # Restarting works and a later utterance completes normally.
        send_utterance(socket, "ws-cancel-2")
        socket.send_json({"type": "audio.end", "utterance_id": "ws-cancel-2"})
        events = receive_until(socket, "tts.completed")
        assert events[0]["type"] == "transcript.final"
        assert events[-1]["type"] == "tts.completed"
    finally:
        websocket_cm.__exit__(None, None, None)


def test_normal_disconnect_is_not_logged_as_error(client, voice_target, caplog):
    url, organization_id = voice_target
    caplog.set_level(logging.DEBUG)
    websocket_cm, socket = connect(client, url, organization_id)
    socket.send_json({"type": "session.start"})
    assert socket.receive_json()["type"] == "session.ready"
    websocket_cm.__exit__(None, None, None)
    # Let the server side observe the disconnect message.
    with client.websocket_connect(url) as probe:
        probe.send_json({"type": "authorize", "organization_id": organization_id})
        assert probe.receive_json()["type"] == "session.ready"
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not any("Voice session error" in r.getMessage() for r in caplog.records)


def test_voice_transcript_segments_persist_with_the_evaluated_turn(
    client, voice_target, monkeypatch
):
    url, organization_id = voice_target
    answer = "I used Python to process messages with a bounded queue."
    segments = [
        TranscriptSegment(text="Python", start_ms=120, end_ms=440, confidence=0.94),
        TranscriptSegment(text="bounded", start_ms=2100, end_ms=2470, confidence=0.91),
    ]
    monkeypatch.setattr(
        ws_module,
        "create_providers",
        lambda: (
            FakeVADProvider(),
            FakeSTTProvider(final_text=answer, segments=segments, confidence=0.89),
            FakeTTSProvider(),
        ),
    )
    websocket_cm, socket = connect(client, url, organization_id)
    try:
        send_utterance(socket, "voice-evidence-1")
        socket.send_json({"type": "audio.end", "utterance_id": "voice-evidence-1"})
        events = receive_until(socket, "tts.completed")
        transcript = next(event for event in events if event["type"] == "transcript.final")
        assert transcript["text"] == answer
        assert transcript["provider"] == "fake"
        assert transcript["model"] == "deterministic-fake"
        assert transcript["confidence"] == 0.89
        assert transcript["segments"][0]["start_ms"] == 120

        with SessionLocal() as session:
            turn = session.execute(
                select(InterviewTurnRecord).where(
                    InterviewTurnRecord.interview_id == url.split("/")[3].split("?")[0],
                    InterviewTurnRecord.turn_id == "voice-evidence-1",
                )
            ).scalar_one()
            criterion_assessments = session.execute(
                select(InterviewCriterionAssessmentRecord).where(
                    InterviewCriterionAssessmentRecord.interview_id == turn.interview_id,
                    InterviewCriterionAssessmentRecord.turn_id == turn.id,
                )
            ).scalars().all()

        assert turn.candidate_answer == answer
        assert turn.question_id is not None
        assert json.loads(turn.transcript_segments_json) == [
            segment.model_dump() for segment in segments
        ]
        assert criterion_assessments
        assert all(item.question_id == turn.question_id for item in criterion_assessments)
    finally:
        websocket_cm.__exit__(None, None, None)
