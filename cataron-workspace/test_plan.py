import pytest

from openmanus_cataron_plan import PlanError, WorkPlan


def test_resume_keeps_completed_steps_and_retries_only_first_unfinished_step():
    original = WorkPlan()
    original.apply(action="create", goals=["Export", "Download", "Verify"])
    original.apply(action="report", step=0, outcome="done", summary="Archive saved")
    original.apply(action="report", step=1, outcome="blocked", summary="Network interrupted")
    checkpoint = original.snapshot()
    resumed = WorkPlan.resume(checkpoint)
    assert [step.status for step in resumed.steps] == ["done", "active", "pending"]
    assert resumed.steps[0].summary == "Archive saved"
    assert checkpoint["steps"][1]["status"] == "blocked"
    checkpoint["steps"][2]["status"] = "done"
    with pytest.raises(PlanError):
        WorkPlan.resume(checkpoint)


def test_report_obeys_the_active_milestone_and_retry_limit():
    plan = WorkPlan()
    plan.apply(action="create", goals=["Build", "Verify"])
    with pytest.raises(PlanError):
        plan.apply(action="report", step=1, outcome="done", summary="Not yet")
    plan.apply(action="report", step=0, outcome="retry", summary="Validation failed")
    with pytest.raises(PlanError):
        plan.apply(action="report", step=0, outcome="retry", summary="Still failing")
    plan.apply(action="report", step=0, outcome="done", summary="Corrected input")
    final = plan.apply(action="report", step=1, outcome="blocked", summary="Download unavailable")
    assert [step["status"] for step in final["steps"]] == ["done", "blocked"]
