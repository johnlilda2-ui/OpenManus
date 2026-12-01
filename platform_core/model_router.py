"""Resolve builder roles using only profiles provided by the host."""

from collections.abc import Collection
from dataclasses import dataclass


@dataclass(frozen=True)
class ModelProfile:
    role: str
    config_name: str


def resolve_profile(
    role: str, requested: str | None = None, *, configured: Collection[str] = ("default",)
) -> ModelProfile:
    if "default" not in configured:
        raise ValueError("The host must configure a default model profile")
    config_name = requested if requested and requested in configured else "default"
    return ModelProfile(role=role, config_name=config_name)
