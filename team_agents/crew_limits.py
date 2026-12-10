"""Operator-owned limits for parallel crew execution."""
import os

DEFAULT_WORKERS = 3
MAX_WORKERS = 6


def worker_limit(environment=None):
    environment = os.environ if environment is None else environment
    raw = environment.get("LAB_CREW_WORKERS")
    if raw is None:
        return DEFAULT_WORKERS
    allowed = {str(n): n for n in range(1, MAX_WORKERS + 1)}
    if raw not in allowed:
        raise ValueError(f"LAB_CREW_WORKERS must be between 1 and {MAX_WORKERS}.")
    return allowed[raw]
