"""Resolve model selection consistently for the workflow and examples."""

import os


def resolve_model(*role_variables):
    """The first nonblank setting wins, then DEFAULT_MODEL."""
    for variable in role_variables:
        override = os.getenv(variable, "").strip() if variable else ""
        if override:
            return override
    return os.getenv("DEFAULT_MODEL", "").strip() or "smart-auto"


def agent_model(profile, job_variable=None):
    """An agent's own setting (LAB_<ID>_MODEL), then the job's legacy one."""
    return resolve_model(f"LAB_{profile.key.upper()}_MODEL" if profile.key else None, job_variable)
