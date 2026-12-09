"""deploy/ci/gate.py: the release gate's verdict from commit statuses."""

import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "deploy_gate", Path(__file__).resolve().parents[2] / "deploy" / "ci" / "gate.py")
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)


def status(job, state, at, event="push"):
    return {"context": f"Nova Client Tests / {job} ({event})", "status": state, "updated_at": at}


def green(at="2026-12-09T23:10:00Z"):
    return [status("python (3.12)", "success", at), status("python (3.13)", "success", at),
            status("powershell", "success", at)]


def test_all_green_opens():
    state, _ = gate.evaluate(green())
    assert state == "open"


def test_newest_result_wins_over_older_pending():
    statuses = green() + [status("powershell", "pending", "2026-12-09T23:00:00Z")]
    assert gate.evaluate(statuses)[0] == "open"


def test_a_running_job_is_pending():
    statuses = green() + [status("python (3.14)", "pending", "2026-12-09T23:11:00Z")]
    state, reasons = gate.evaluate(statuses)
    assert state == "pending"
    assert reasons == ["python (3.14): pending"]


def test_a_failure_closes_even_while_others_run():
    statuses = [status("python (3.12)", "failure", "2026-12-09T23:10:00Z"),
                status("powershell", "pending", "2026-12-09T23:10:00Z")]
    state, reasons = gate.evaluate(statuses)
    assert state == "closed"
    assert "python (3.12): failure" in reasons


def test_a_rerun_that_passed_replaces_the_failure():
    statuses = green() + [status("python (3.12)", "failure", "2026-12-09T23:00:00Z")]
    assert gate.evaluate(statuses)[0] == "open"


def test_nothing_reported_yet_is_pending():
    assert gate.evaluate([])[0] == "pending"


def test_missing_powershell_closes():
    statuses = [s for s in green() if "powershell" not in s["context"]]
    state, reasons = gate.evaluate(statuses)
    assert state == "closed"
    assert any("powershell" in r for r in reasons)


def test_other_workflows_and_events_are_ignored_or_folded():
    statuses = [status("python (3.12)", "success", "2026-12-09T23:10:00Z", "pull_request"),
                status("powershell", "success", "2026-12-09T23:10:00Z"),
                {"context": "Other / thing (push)", "status": "failure",
                 "updated_at": "2026-12-09T23:12:00Z"}]
    assert gate.evaluate(statuses)[0] == "open"
