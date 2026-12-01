from __future__ import annotations

import json
import logging

from utils.logger import CustomJsonFormatter


def test_structured_logs_redact_pii_credentials_and_pseudonymize_identifiers():
    record = logging.LogRecord(
        name="synthetic",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg=(
            "request for candidate@example.com used token=plain-secret "
            "OPENAI_API_KEY=provider-secret "
            "Bearer sk-1234567890123456 postgres://db-user:db-password@db.example/ai"
        ),
        args=(),
        exc_info=None,
    )
    record.organization_id = "tenant-private-id"
    record.candidate_id = "candidate-private-id"
    record.transcript = "synthetic transcript content"
    record.access_token = "plain-secret"
    record.provider_request_id = "provider-request-123"

    rendered = CustomJsonFormatter().format(record)
    parsed = json.loads(rendered)

    assert "candidate@example.com" not in rendered
    assert "plain-secret" not in rendered
    assert "provider-secret" not in rendered
    assert "sk-1234567890123456" not in rendered
    assert "db-user" not in rendered
    assert "db-password" not in rendered
    assert "tenant-private-id" not in rendered
    assert "candidate-private-id" not in rendered
    assert "synthetic transcript content" not in rendered
    assert parsed["tenant_ref"] != "tenant-private-id"
    assert parsed["candidate_ref"] != "candidate-private-id"
    assert parsed["transcript"] == "[REDACTED]"
    assert parsed["access_token"] == "[REDACTED]"
    assert parsed["provider_request_id"] == "provider-request-123"
