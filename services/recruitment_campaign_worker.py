"""Database-polled dispatcher for durable recruitment campaign executions.

Observability: every work item runs inside ``run_work_item`` which binds its id
to the log context (``execution_id`` / ``application_id`` / ``communication_id``)
and records ``worker_work_items_total{kind,outcome}`` and
``worker_work_item_duration_seconds``. Each heartbeat updates
``worker_heartbeat_timestamp_seconds`` and ``worker_heartbeats_total``.
"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError

from config import settings
from config.production import (
    ProductionConfigurationError,
    validate_production_configuration,
)
from infrastructure.redis_store import RedisClient
from integrations.llm_providers.provider import LLMProvider
from services.candidate_application_service import (
    ApplicationResponse,
    CandidateApplicationService,
)
from services.candidate_availability_service import CandidateAvailabilityService
from services.candidate_communication_service import (
    CandidateCommunicationService,
    CommunicationResponse,
)
from services.database import (
    CAMPAIGN_LIFECYCLE_WORKFLOW,
    CAMPAIGN_WORKER_CONTROL_ID,
    CandidateCommunicationRecord,
    RecruitmentApplicationRecord,
    RecruitmentCampaignExecutionRecord,
    RecruitmentCampaignWorkerControlRecord,
    SessionLocal,
    engine,
)
from services.interview_scheduling_service import InterviewSchedulingService
from services.recruitment_campaign_orchestrator import (
    CampaignAdvancementResponse,
    CampaignExecutionResponse,
    RecruitmentCampaignOrchestrator,
)
from services.recruitment_campaign_service import RecruitmentCampaignService
from services.recruitment_workflow_engine import (
    READINESS_WORKFLOW,
    RecruitmentWorkflowResponse,
)
from utils import metrics
from utils.logger import bind_log_context

logger = logging.getLogger(__name__)
CONTROL_ID = CAMPAIGN_WORKER_CONTROL_ID

_LOG_CONTEXT_FIELD_BY_KIND = {
    "campaign_execution": "execution_id",
    "campaign_workflow": "workflow_id",
    "candidate_application": "application_id",
    "candidate_communication": "communication_id",
}


class WorkerStartupError(RuntimeError):
    """A required production dependency is unavailable to the worker."""


def validate_worker_startup() -> None:
    validate_production_configuration(settings)
    if settings.ENVIRONMENT != "production":
        return

    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        raise WorkerStartupError(
            "Production campaign worker requires a reachable PostgreSQL database"
        ) from exc

    redis_client = None
    try:
        redis_client = RedisClient(
            settings.REDIS_URL,
            namespace="worker-startup-check",
            socket_timeout=settings.REDIS_TIMEOUT_SECONDS,
        )
        if not redis_client.ping():
            raise WorkerStartupError(
                "Production campaign worker requires a reachable Redis service"
            )
    except WorkerStartupError:
        raise
    except Exception as exc:
        raise WorkerStartupError(
            "Production campaign worker requires a reachable Redis service"
        ) from exc
    finally:
        if redis_client is not None:
            redis_client.close()


def run_work_item(kind: str, work_id: str, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run one work item with its id bound to logs and its outcome metered.

    Outcome: ``completed`` (a result was returned), ``skipped`` (``None``: the
    item was no longer claimable) or ``error`` (raised; re-raised unchanged).
    """
    started = time.perf_counter()
    outcome = "error"
    try:
        with bind_log_context(**{_LOG_CONTEXT_FIELD_BY_KIND.get(kind, "execution_id"): work_id}):
            result = fn(work_id, *args, **kwargs)
        outcome = "skipped" if result is None else "completed"
        return result
    finally:
        labels = {"kind": kind, "outcome": outcome}
        metrics.inc("worker_work_items_total", labels)
        metrics.observe("worker_work_item_duration_seconds", time.perf_counter() - started, labels)


def _control_record(session) -> RecruitmentCampaignWorkerControlRecord:
    control = session.get(RecruitmentCampaignWorkerControlRecord, CONTROL_ID)
    if control is None:
        control = RecruitmentCampaignWorkerControlRecord(
            id=CONTROL_ID,
            paused=False,
            updated_at=datetime.now(UTC),
        )
        session.add(control)
        session.flush()
    return control


def set_worker_paused(paused: bool) -> None:
    with SessionLocal.begin() as session:
        control = _control_record(session)
        control.paused = paused
        control.updated_at = datetime.now(UTC)


def worker_status() -> dict[str, object]:
    now = datetime.now(UTC)
    with SessionLocal() as session:
        control = session.get(RecruitmentCampaignWorkerControlRecord, CONTROL_ID)
        counts = dict(
            session.execute(
                select(
                    RecruitmentCampaignExecutionRecord.status,
                    func.count(RecruitmentCampaignExecutionRecord.id),
                )
                .where(
                    RecruitmentCampaignExecutionRecord.workflow_type
                    == CAMPAIGN_LIFECYCLE_WORKFLOW
                )
                .group_by(RecruitmentCampaignExecutionRecord.status)
            ).all()
        )
        workflow_counts = dict(
            session.execute(
                select(
                    RecruitmentCampaignExecutionRecord.status,
                    func.count(RecruitmentCampaignExecutionRecord.id),
                )
                .where(
                    RecruitmentCampaignExecutionRecord.workflow_type
                    == READINESS_WORKFLOW
                )
                .group_by(RecruitmentCampaignExecutionRecord.status)
            ).all()
        )
        application_counts = dict(
            session.execute(
                select(
                    RecruitmentApplicationRecord.status,
                    func.count(RecruitmentApplicationRecord.id),
                ).group_by(RecruitmentApplicationRecord.status)
            ).all()
        )
        heartbeat = None if control is None else control.heartbeat_at
        if heartbeat is not None and heartbeat.tzinfo is None:
            heartbeat = heartbeat.replace(tzinfo=UTC)
        stale_after = timedelta(
            seconds=max(settings.CAMPAIGN_WORKER_POLL_SECONDS * 3, 10)
        )
        healthy = heartbeat is not None and now - heartbeat <= stale_after
        return {
            "healthy": healthy,
            "ready": healthy and not (False if control is None else control.paused),
            "paused": False if control is None else control.paused,
            "heartbeat_stale": not healthy,
            "heartbeat_at": (
                None if heartbeat is None else heartbeat.isoformat()
            ),
            "last_error": None if control is None else control.last_error,
            "execution_counts": counts,
            "workflow_counts": workflow_counts,
            "application_counts": application_counts,
            "communication_counts": dict(
                session.execute(
                    select(
                        CandidateCommunicationRecord.status,
                        func.count(CandidateCommunicationRecord.id),
                    ).group_by(CandidateCommunicationRecord.status)
                ).all()
            ),
            "retryable_due": session.execute(
                select(func.count(RecruitmentCampaignExecutionRecord.id)).where(
                    RecruitmentCampaignExecutionRecord.workflow_type
                    == CAMPAIGN_LIFECYCLE_WORKFLOW,
                    RecruitmentCampaignExecutionRecord.status == "retryable_failure",
                    RecruitmentCampaignExecutionRecord.available_at <= now,
                )
            ).scalar_one(),
            "expired_leases": session.execute(
                select(func.count(RecruitmentCampaignExecutionRecord.id)).where(
                    RecruitmentCampaignExecutionRecord.workflow_type
                    == CAMPAIGN_LIFECYCLE_WORKFLOW,
                    RecruitmentCampaignExecutionRecord.status == "running",
                    RecruitmentCampaignExecutionRecord.lease_expires_at <= now,
                )
            ).scalar_one(),
            "application_retryable_due": session.execute(
                select(func.count(RecruitmentApplicationRecord.id)).where(
                    RecruitmentApplicationRecord.status == "retryable_failure",
                    RecruitmentApplicationRecord.available_at <= now,
                )
            ).scalar_one(),
            "application_expired_leases": session.execute(
                select(func.count(RecruitmentApplicationRecord.id)).where(
                    RecruitmentApplicationRecord.status == "running",
                    RecruitmentApplicationRecord.lease_expires_at <= now,
                )
            ).scalar_one(),
            "communication_retryable_due": session.execute(
                select(func.count(CandidateCommunicationRecord.id)).where(
                    CandidateCommunicationRecord.status == "retryable_failure",
                    CandidateCommunicationRecord.available_at <= now,
                )
            ).scalar_one(),
            "communication_expired_leases": session.execute(
                select(func.count(CandidateCommunicationRecord.id)).where(
                    CandidateCommunicationRecord.status == "sending",
                    CandidateCommunicationRecord.lease_expires_at <= now,
                )
            ).scalar_one(),
        }


class RecruitmentCampaignWorker:
    def __init__(
        self,
        *,
        concurrency: int | None = None,
        poll_seconds: float | None = None,
        stop_event: threading.Event | None = None,
        provider: LLMProvider | None = None,
    ) -> None:
        self.concurrency = (
            settings.CAMPAIGN_WORKER_CONCURRENCY
            if concurrency is None
            else concurrency
        )
        self.poll_seconds = (
            settings.CAMPAIGN_WORKER_POLL_SECONDS
            if poll_seconds is None
            else poll_seconds
        )
        if not 1 <= self.concurrency <= 32:
            raise ValueError("Worker concurrency must be between 1 and 32")
        if not 0 < self.poll_seconds <= 60:
            raise ValueError("Worker poll interval must be greater than 0 and at most 60 seconds")
        self.stop_event = stop_event or threading.Event()
        self.provider = provider

    def dispatch_once(
        self,
    ) -> list[
        CampaignExecutionResponse
        | RecruitmentWorkflowResponse
        | ApplicationResponse
        | CommunicationResponse
        | CampaignAdvancementResponse
    ]:
        """Run one item from each available recruitment workflow."""
        RecruitmentCampaignService.process_cancellation_once(limit=1)
        with SessionLocal() as session:
            control = session.get(RecruitmentCampaignWorkerControlRecord, CONTROL_ID)
            if control is not None and control.paused:
                return []
        results: list[
            CampaignExecutionResponse
            | RecruitmentWorkflowResponse
            | ApplicationResponse
            | CommunicationResponse
            | CampaignAdvancementResponse
        ] = list(
            RecruitmentCampaignOrchestrator.dispatch_once(
                limit=1,
                provider=self.provider,
            )
        )
        results.extend(
            RecruitmentCampaignOrchestrator.dispatch_registered_workflows_once(
                limit=1
            )
        )
        application_ids = CandidateApplicationService.discover_eligible(1)
        if application_ids:
            application_result = run_work_item(
                "candidate_application",
                application_ids[0],
                CandidateApplicationService.process_dispatched,
            )
            if application_result is not None:
                results.append(application_result)
        communication_ids = CandidateCommunicationService.discover_eligible(1)
        if communication_ids:
            communication_result = run_work_item(
                "candidate_communication",
                communication_ids[0],
                CandidateCommunicationService.process_dispatched,
            )
            if communication_result is not None:
                results.append(communication_result)
        results.extend(
            RecruitmentCampaignOrchestrator.advance_eligible_applications(1)
        )
        CandidateAvailabilityService.expire_due(limit=100)
        InterviewSchedulingService.expire_due(limit=100)
        InterviewSchedulingService.process_notification_outbox_once(limit=100)
        return results

    def run(self) -> None:
        active: dict[Future[object], tuple[str, str]] = {}
        logger.info(
            "Recruitment campaign worker starting",
            extra={
                "concurrency": self.concurrency,
                "poll_seconds": self.poll_seconds,
            },
        )
        with ThreadPoolExecutor(
            max_workers=self.concurrency,
            thread_name_prefix="campaign-worker",
        ) as executor:
            while not self.stop_event.is_set():
                try:
                    paused = self._heartbeat()
                    self._collect_completed(active)
                    RecruitmentCampaignService.process_cancellation_once(limit=1)
                    if not paused:
                        CandidateAvailabilityService.expire_due(limit=100)
                        InterviewSchedulingService.expire_due(limit=100)
                        InterviewSchedulingService.process_notification_outbox_once(
                            limit=100
                        )
                        capacity = self.concurrency - len(active)
                        if capacity:
                            execution_ids = RecruitmentCampaignOrchestrator.discover_eligible(
                                capacity
                            )
                            for execution_id in execution_ids:
                                future = executor.submit(
                                    run_work_item,
                                    "campaign_execution",
                                    execution_id,
                                    RecruitmentCampaignOrchestrator.run_dispatched,
                                    provider=self.provider,
                                )
                                active[future] = ("campaign_execution", execution_id)
                                logger.info(
                                    "Recruitment campaign execution dispatched",
                                    extra={"execution_id": execution_id},
                                )
                            capacity = self.concurrency - len(active)
                            for workflow_id in RecruitmentCampaignOrchestrator.discover_registered_workflows(
                                capacity
                            ):
                                future = executor.submit(
                                    run_work_item,
                                    "campaign_workflow",
                                    workflow_id,
                                    RecruitmentCampaignOrchestrator.run_registered_workflow_dispatched,
                                )
                                active[future] = ("campaign_workflow", workflow_id)
                                logger.info(
                                    "Recruitment campaign workflow dispatched",
                                    extra={"workflow_id": workflow_id},
                                )
                            capacity = self.concurrency - len(active)
                            for application_id in CandidateApplicationService.discover_eligible(
                                capacity
                            ):
                                future = executor.submit(
                                    run_work_item,
                                    "candidate_application",
                                    application_id,
                                    CandidateApplicationService.process_dispatched,
                                )
                                active[future] = ("candidate_application", application_id)
                                logger.info(
                                    "Candidate application processing dispatched",
                                    extra={"application_id": application_id},
                                )
                            capacity = self.concurrency - len(active)
                            for communication_id in CandidateCommunicationService.discover_eligible(
                                capacity
                            ):
                                future = executor.submit(
                                    run_work_item,
                                    "candidate_communication",
                                    communication_id,
                                    CandidateCommunicationService.process_dispatched,
                                )
                                active[future] = (
                                    "candidate_communication",
                                    communication_id,
                                )
                                logger.info(
                                    "Candidate communication dispatched",
                                    extra={"communication_id": communication_id},
                                )
                            capacity = self.concurrency - len(active)
                            if capacity:
                                RecruitmentCampaignOrchestrator.advance_eligible_applications(
                                    capacity
                                )
                except SQLAlchemyError as exc:
                    metrics.inc("worker_loop_errors_total", {"error_category": "database"})
                    self._record_error(exc)
                except Exception as exc:
                    metrics.inc("worker_loop_errors_total", {"error_category": "unexpected"})
                    logger.error(
                        "Recruitment campaign worker loop failed",
                        extra={"failure_type": type(exc).__name__},
                    )
                    self._record_error(exc)

                if active:
                    completed, _ = wait(
                        active,
                        timeout=self.poll_seconds,
                        return_when=FIRST_COMPLETED,
                    )
                    self._log_completed(active, completed)
                else:
                    self.stop_event.wait(self.poll_seconds)

            logger.info(
                "Recruitment campaign worker stopping; waiting for active executions",
                extra={"active_executions": len(active)},
            )
            for future in active:
                try:
                    future.result()
                except Exception as exc:
                    work_type, work_id = active[future]
                    logger.error(
                        "Recruitment dispatcher work item failed during shutdown",
                        extra={
                            "work_type": work_type,
                            "work_id": work_id,
                            "failure_type": type(exc).__name__,
                        },
                    )
                    self._record_error(exc)
        logger.info("Recruitment campaign worker stopped")

    @staticmethod
    def _collect_completed(
        active: dict[Future[object], tuple[str, str]],
    ) -> None:
        completed = {future for future in active if future.done()}
        RecruitmentCampaignWorker._log_completed(active, completed)

    @staticmethod
    def _log_completed(
        active: dict[Future[object], tuple[str, str]],
        completed: set[Future[object]],
    ) -> None:
        for future in completed:
            work_type, work_id = active.pop(future)
            try:
                result = future.result()
                logger.info(
                    "Recruitment dispatcher work item finished",
                    extra={
                        "work_type": work_type,
                        "work_id": work_id,
                        "status": (
                            None
                            if result is None
                            else getattr(result, "status", None)
                        ),
                    },
                )
            except Exception as exc:
                logger.error(
                    "Recruitment dispatcher work item raised",
                    extra={
                        "work_type": work_type,
                        "work_id": work_id,
                        "failure_type": type(exc).__name__,
                    },
                )
                RecruitmentCampaignWorker._record_error(exc)

    def _heartbeat(self) -> bool:
        now = datetime.now(UTC)
        with SessionLocal.begin() as session:
            control = _control_record(session)
            control.heartbeat_at = now
            control.last_error = None
            control.updated_at = now
            paused = control.paused
        metrics.set_gauge("worker_heartbeat_timestamp_seconds", now.timestamp())
        metrics.inc("worker_heartbeats_total", {"worker_state": "paused" if paused else "running"})
        return paused

    @staticmethod
    def _record_error(exc: Exception) -> None:
        logger.error(
            "Recruitment campaign dispatcher could not access required state",
            extra={"failure_type": type(exc).__name__},
        )
        try:
            with SessionLocal.begin() as session:
                control = _control_record(session)
                control.last_error = f"Dispatcher operation failed: {type(exc).__name__}"
                control.updated_at = datetime.now(UTC)
        except SQLAlchemyError as persist_exc:
            logger.error(
                "Could not persist recruitment worker error status",
                extra={"failure_type": type(persist_exc).__name__},
            )


def _run_command() -> None:
    stop_event = threading.Event()

    def request_stop(signum, frame) -> None:
        logger.info("Recruitment worker received shutdown signal", extra={"signal": signum})
        stop_event.set()

    try:
        signal.signal(signal.SIGINT, request_stop)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, request_stop)
        if hasattr(signal, "SIGBREAK"):
            signal.signal(signal.SIGBREAK, request_stop)
        validate_worker_startup()
        RecruitmentCampaignWorker(stop_event=stop_event).run()
    finally:
        engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in ("run", "pause", "resume", "status"):
        subparsers.add_parser(command)
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            _run_command()
        elif args.command == "pause":
            set_worker_paused(True)
            print("Recruitment campaign worker paused.")
        elif args.command == "resume":
            set_worker_paused(False)
            print("Recruitment campaign worker resumed.")
        else:
            state = worker_status()
            print(json.dumps(state, default=str, sort_keys=True))
            return 0 if state["ready"] else 1
    except (ProductionConfigurationError, WorkerStartupError) as exc:
        logger.error(
            "Recruitment campaign worker startup validation failed",
            extra={"reason": str(exc)},
        )
        return 1
    except SQLAlchemyError as exc:
        logger.error(
            "Recruitment campaign worker command could not access the database",
            extra={"failure_type": type(exc).__name__},
        )
        return 1
    return 0


if __name__ == "__main__":
    logging.basicConfig(
        level=settings.LOG_LEVEL.upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    raise SystemExit(main())
