import logging
from unittest.mock import Mock

import pytest
from requests import HTTPError, Response

from apps.api.db import mongo
from apps.api.services import publication
from src.pipeline import main
from src.pipeline.flows import ingest


@pytest.mark.parametrize(
    ("status", "other_healthy", "unavailable", "exit_code"),
    [(403, True, 1, 0), (403, False, 1, 1), (500, True, 0, 1)],
)
def test_collection_outage_records_failure_and_controls_workflow_exit(
    monkeypatch, capsys, caplog, status, other_healthy, unavailable, exit_code
):
    failed = {
        "id": "FDA_GH", "org": "Ghana FDA", "unavailable_http_statuses": [403],
    }
    healthy = {"id": "FDA_US", "org": "US FDA"}
    raw = Response()
    raw.status_code = status

    def collect(source):
        if source is failed:
            raise HTTPError(response=raw)
        return []

    runs = Mock()
    monkeypatch.setenv("PIPELINE_REVIEW_STORE", "mongo")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(mongo, "client", Mock())
    monkeypatch.setattr(publication, "review_records", Mock())
    monkeypatch.setattr(publication, "source_runs", lambda: runs)
    monkeypatch.setattr(ingest, "process_source", collect)
    monkeypatch.setattr(ingest.settings, "load_sources", lambda: (
        [failed, healthy] if other_healthy else [failed]
    ))
    monkeypatch.setattr(main, "ingest_flow", ingest.run_ingest)

    with caplog.at_level(logging.WARNING):
        assert main.main([]) == exit_code

    recorded = runs.update_one.call_args_list
    assert recorded[0].args[0] == {"_id": "FDA_GH"}
    assert recorded[0].args[1]["$set"]["last_result"] == "failed"
    assert "last_success_at" not in recorded[0].args[1]["$set"]
    if other_healthy:
        assert recorded[1].args[1]["$set"]["last_result"] == "success"
    output = capsys.readouterr().out
    assert f"'unavailable': {unavailable}" in output
    assert ("::warning::" in output) == bool(unavailable)
