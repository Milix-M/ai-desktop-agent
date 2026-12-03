"""Recover the durable submission receipt before deleting its last source."""

import os
from contextlib import closing
from unittest.mock import Mock

import pytest

from ai_desktop_agent.server.persistence import StorageError
from ai_desktop_agent.server.store import TaskRecord, TaskStore
from ai_desktop_agent.server.submissions import (
    SubmissionGoneError,
    fingerprint,
    key_digest,
    task_id_for,
)


def test_delete_preserves_the_only_receipt_source_until_repair_succeeds(tmp_path, monkeypatch):
    store = TaskStore(tmp_path)
    digest = key_digest("receipt-recovery-001")
    request_fp = fingerprint({"instruction": "check the report"})
    record = TaskRecord(
        id=task_id_for(digest),
        instruction="check the report",
        state="understanding",
        request_digest=digest,
        request_fingerprint=request_fp,
    )
    with monkeypatch.context() as patch:
        patch.setattr(store, "_write_receipt", Mock(side_effect=StorageError("disk full")))
        with pytest.raises(StorageError):
            store.save(record)
        with pytest.raises(StorageError):
            store.delete(record.id)
        assert store.load(record.id).request_digest == digest

    restarted = TaskStore(tmp_path)
    assert restarted.delete(record.id)
    assert restarted.load(record.id) is None
    with pytest.raises(SubmissionGoneError):
        restarted.claim_submission(digest, request_fp)


@pytest.mark.parametrize("error", [OSError("stream unavailable"), KeyboardInterrupt()])
def test_unopened_claim_stream_releases_its_descriptor(tmp_path, monkeypatch, error):
    store = TaskStore(tmp_path)
    digest = key_digest("receipt-claim-stream")
    request_fp = fingerprint({"instruction": "check the report"})
    descriptors = []

    def fail(descriptor, *args, **kwargs):
        descriptors.append(descriptor)
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(os, "fdopen", fail)
        with pytest.raises(StorageError if isinstance(error, OSError) else KeyboardInterrupt):
            store.claim_submission(digest, request_fp)

    [descriptor] = descriptors
    with pytest.raises(OSError):
        os.fstat(descriptor)
    with closing(store.claim_submission(digest, request_fp)) as claim:
        assert claim.record is None
