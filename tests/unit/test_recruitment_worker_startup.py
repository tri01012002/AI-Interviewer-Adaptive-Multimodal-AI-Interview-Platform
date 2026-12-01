from __future__ import annotations

import pytest
from sqlalchemy.exc import SQLAlchemyError

from services import recruitment_campaign_worker as worker


def _configure_production(monkeypatch: pytest.MonkeyPatch, database_url: str) -> None:
    values = {
        "ENVIRONMENT": "production",
        "DEBUG": False,
        "SECRET_KEY": "synthetic-production-secret-key-long-enough",
        "ENABLE_DEV_ADMIN_BOOTSTRAP": False,
        "DATABASE_URL": database_url,
        "RATE_LIMIT_ENABLED": True,
        "RATE_LIMIT_FAIL_OPEN": False,
        "REDIS_URL": "redis://redis.internal:6379/0",
    }
    for name, value in values.items():
        monkeypatch.setattr(worker.settings, name, value)


class _Connection:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, statement):
        assert str(statement) == "SELECT 1"


class _RedisProbe:
    def __init__(self, *, available: bool = True):
        self.available = available
        self.closed = False

    def ping(self) -> bool:
        if not self.available:
            raise ConnectionError("synthetic Redis outage")
        return True

    def close(self) -> None:
        self.closed = True


def test_worker_startup_skips_production_checks_outside_production(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(worker.settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(
        worker.engine,
        "connect",
        lambda: pytest.fail("test mode must not check production database connectivity"),
    )
    monkeypatch.setattr(
        worker,
        "RedisClient",
        lambda *args, **kwargs: pytest.fail("test mode must not probe Redis"),
    )

    worker.validate_worker_startup()


def test_worker_command_disposes_engine_after_shutdown(
    monkeypatch: pytest.MonkeyPatch,
):
    disposed = []
    monkeypatch.setattr(worker.settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(worker.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(worker, "validate_worker_startup", lambda: None)
    monkeypatch.setattr(worker.engine, "dispose", lambda: disposed.append(True))

    class StoppedWorker:
        def __init__(self, *, stop_event):
            self.stop_event = stop_event

        def run(self):
            return None

    monkeypatch.setattr(worker, "RecruitmentCampaignWorker", StoppedWorker)

    worker._run_command()

    assert disposed == [True]


def test_worker_rejects_sqlite_production_database_before_processing(
    monkeypatch: pytest.MonkeyPatch,
):
    _configure_production(monkeypatch, "sqlite:///storage/not-for-production.db")
    monkeypatch.setattr(worker.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(
        worker.engine,
        "connect",
        lambda: pytest.fail("SQLite must be rejected before connecting"),
    )
    monkeypatch.setattr(worker.engine, "dispose", lambda: None)
    monkeypatch.setattr(
        worker.RecruitmentCampaignWorker,
        "run",
        lambda *_args: pytest.fail("worker must not process jobs"),
    )

    assert worker.main(["run"]) == 1


def test_worker_startup_checks_database_and_closes_redis_probe(
    monkeypatch: pytest.MonkeyPatch,
):
    _configure_production(
        monkeypatch,
        "postgresql+psycopg2://synthetic:synthetic@db.internal/test",
    )
    monkeypatch.setattr(worker.engine, "connect", lambda: _Connection())
    redis_probe = _RedisProbe()
    monkeypatch.setattr(
        worker, "RedisClient", lambda *args, **kwargs: redis_probe
    )

    worker.validate_worker_startup()

    assert redis_probe.closed


def test_worker_main_fails_closed_when_redis_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
):
    _configure_production(
        monkeypatch,
        "postgresql+psycopg2://synthetic:synthetic@db.internal/test",
    )
    monkeypatch.setattr(worker.engine, "connect", lambda: _Connection())
    redis_probe = _RedisProbe(available=False)
    monkeypatch.setattr(
        worker, "RedisClient", lambda *args, **kwargs: redis_probe
    )
    monkeypatch.setattr(worker.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(worker.engine, "dispose", lambda: None)
    monkeypatch.setattr(
        worker.RecruitmentCampaignWorker,
        "run",
        lambda *_args: pytest.fail("worker must not process jobs"),
    )

    assert worker.main(["run"]) == 1
    assert redis_probe.closed


def test_worker_startup_fails_when_postgresql_is_unreachable(
    monkeypatch: pytest.MonkeyPatch,
):
    _configure_production(
        monkeypatch,
        "postgresql+psycopg2://synthetic:synthetic@db.internal/test",
    )
    def fail_connect():
        raise SQLAlchemyError("synthetic outage")

    monkeypatch.setattr(worker.engine, "connect", fail_connect)
    monkeypatch.setattr(
        worker,
        "RedisClient",
        lambda *args, **kwargs: pytest.fail("Redis is checked after PostgreSQL"),
    )

    with pytest.raises(worker.WorkerStartupError, match="reachable PostgreSQL"):
        worker.validate_worker_startup()
