"""Validate builder phases at the boundary before a worker consumes them."""

from .schemas import WorkflowCreate


def normalize_steps(steps: list[dict]) -> list[dict]:
    workflow = WorkflowCreate(name="Workflow", steps=steps)
    return [step.model_dump() for step in workflow.steps]
