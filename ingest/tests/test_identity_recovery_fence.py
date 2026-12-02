"""Focused checks for the identity Job's write boundary."""

from contextlib import contextmanager
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from ingest import operator_job_queue, source_record_dispositions


@pytest.mark.parametrize("allowed", [True, False])
def test_job_claim_is_fenced_before_a_disposition(monkeypatch, allowed):
    run_id, claim_token, subject_id = uuid4(), uuid4(), uuid4()
    entry = {
        "subject_id": str(subject_id),
        "previous_device_id": "previous",
        "proposed_device_id": "proposed",
        "outcome": "changed",
        "matcher": "serial",
        "candidates": ["proposed"],
        "compared": {},
        "source_instance_id": "source",
        "field_origin": "unknown",
    }
    cursor = MagicMock()
    cursor.fetchone.return_value = (allowed,)
    apply_move = MagicMock(return_value=True)
    monkeypatch.setattr(source_record_dispositions, "_apply_move", apply_move)
    monkeypatch.setattr(
        source_record_dispositions.source_record_reassessment,
        "preview",
        lambda tenant_id: {"entries": [entry], "summary": {}},
    )

    @contextmanager
    def transaction(tenant_id):
        assert tenant_id == 1
        yield cursor

    monkeypatch.setattr(source_record_dispositions.db, "findings_transaction", transaction)

    if allowed:
        result = source_record_dispositions._run(
            1, changes_only=True, run_id=run_id, claim_token=claim_token
        )
        assert result["dispositions"] == {"move:matched_identity": 1}
        apply_move.assert_called_once_with(cursor, 1, entry)
        assert "record_reassessment_disposition" in cursor.execute.call_args_list[1].args[0]
    else:
        with pytest.raises(operator_job_queue.JobCancellationRequested):
            source_record_dispositions._run(
                1, changes_only=True, run_id=run_id, claim_token=claim_token
            )
        apply_move.assert_not_called()
        assert cursor.execute.call_count == 1

    assert "jobs_fence_identity_disposition_v1" in cursor.execute.call_args_list[0].args[0]
    assert cursor.execute.call_args_list[0].args[1] == (1, run_id, claim_token)


def test_cancellation_is_checked_even_when_preview_has_no_moves(monkeypatch):
    monkeypatch.setattr(
        source_record_dispositions.source_record_reassessment,
        "preview",
        lambda tenant_id: {"entries": [], "summary": {}},
    )

    def cancelled():
        raise operator_job_queue.JobCancellationRequested("cancelled")

    with pytest.raises(operator_job_queue.JobCancellationRequested):
        source_record_dispositions._run(1, changes_only=True, checkpoint=cancelled)


def test_worker_heartbeat_bounds_job_row_lock_wait(monkeypatch):
    cursor = MagicMock()

    @contextmanager
    def transaction():
        yield cursor

    monkeypatch.setattr(operator_job_queue.db, "transaction", transaction)
    operator_job_queue.V1JobProgress(uuid4(), uuid4()).heartbeat()

    assert "lock_timeout = '2s'" in cursor.execute.call_args_list[1].args[0]
    assert "jobs_record_v1_progress" in cursor.execute.call_args_list[2].args[0]


@pytest.mark.parametrize("operation", ["finish", "cancel", "interrupt"])
def test_terminal_job_transitions_bound_job_row_lock_wait(monkeypatch, operation):
    cursor = MagicMock()
    cursor.fetchone.return_value = (True,)

    @contextmanager
    def transaction():
        yield cursor

    monkeypatch.setattr(operator_job_queue.db, "transaction", transaction)
    run_id, claim = uuid4(), uuid4()
    if operation == "finish":
        operator_job_queue._finish_v1(run_id, claim, "failed")
    elif operation == "cancel":
        operator_job_queue._finish_cancelled_v1(run_id, claim)
    else:
        operator_job_queue._interrupt_v1(run_id, claim, "fenced")

    assert "lock_timeout = '2s'" in cursor.execute.call_args_list[1].args[0]
