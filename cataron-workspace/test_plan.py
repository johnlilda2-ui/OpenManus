import pytest

from openmanus_cataron_plan import PlanError, WorkPlan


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
