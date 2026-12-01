"""Bounded planning state for an externally hosted OpenManus tool loop."""

from dataclasses import asdict, dataclass, field


class PlanError(ValueError):
    pass


@dataclass
class Step:
    goal: str
    status: str = "pending"
    attempts: int = 0
    summary: str = ""


@dataclass
class WorkPlan:
    steps: list[Step] = field(default_factory=list)

    def snapshot(self):
        return {"steps": [asdict(step) for step in self.steps]}

    @classmethod
    def resume(cls, snapshot):
        """Restore reported progress, starting a fresh attempt at the first unfinished milestone."""
        rows = snapshot.get("steps") if isinstance(snapshot, dict) else None
        if not isinstance(rows, list) or not 2 <= len(rows) <= 6:
            raise PlanError("Invalid Work checkpoint.")
        plan = cls()
        plan.apply(action="create", goals=[row.get("goal") if isinstance(row, dict) else None for row in rows])
        for index, row in enumerate(rows):
            status = row.get("status")
            if status not in ("done", "active", "blocked", "pending"):
                raise PlanError("Invalid Work checkpoint milestone.")
            if status != "done":
                if any(not isinstance(later, dict) or later.get("status") != "pending"
                       for later in rows[index + 1:]):
                    raise PlanError("Invalid Work checkpoint order.")
                return plan
            plan.apply(action="report", step=index, outcome="done", summary=row.get("summary"))
        return plan

    def apply(self, *, action, goals=None, step=None, outcome=None, summary=None):
        if action == "create":
            if self.steps:
                raise PlanError("Use the existing plan.")
            if not isinstance(goals, list) or not 2 <= len(goals) <= 6 or any(
                not isinstance(goal, str) or not 1 <= len(goal.strip()) <= 180 for goal in goals
            ):
                raise PlanError("Provide two to six concise milestones, including final verification.")
            self.steps = [Step(goal.strip()) for goal in goals]
            self.steps[0].status = "active"
            self.steps[0].attempts = 1
        elif action == "report":
            active = next((i for i, item in enumerate(self.steps) if item.status == "active"), None)
            if type(step) is not int or step != active or outcome not in ("done", "blocked", "retry"):
                raise PlanError("Report only the active milestone with a valid outcome.")
            if not isinstance(summary, str) or not 1 <= len(summary.strip()) <= 300:
                raise PlanError("Provide a concise observation from the actual attempt.")
            item = self.steps[step]
            if outcome == "retry":
                if item.attempts >= 2:
                    raise PlanError("The retry limit was reached. Report the blocker.")
                item.attempts += 1
            else:
                item.status = outcome
            item.summary = summary.strip()
            if outcome == "done" and step + 1 < len(self.steps):
                self.steps[step + 1].status = "active"
                self.steps[step + 1].attempts = 1
        else:
            raise PlanError("Unknown planning action.")
        return self.snapshot()
