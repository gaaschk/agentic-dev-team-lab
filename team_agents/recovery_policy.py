"""Reviewed, data-only controls for Feature Crew automatic deadlines."""
from pathlib import Path
import json

POLICY_RELATIVE = "config/crew_recovery.json"
DEFAULT_CEILING = 360
HARD_CEILING = 600
POLICY_PATH = Path(__file__).resolve().parents[1] / POLICY_RELATIVE


def cap_from_text(text):
    if len(text) > 2048:
        raise ValueError("Recovery policy file is too large.")
    policy = json.loads(text)
    if (not isinstance(policy, dict) or set(policy) != {"version", "adaptive_timeout_cap_seconds"}
            or type(policy["version"]) is not int or policy["version"] != 1
            or type(policy["adaptive_timeout_cap_seconds"]) is not int
            or not DEFAULT_CEILING <= policy["adaptive_timeout_cap_seconds"] <= HARD_CEILING):
        raise ValueError("Invalid adaptive timeout cap policy.")
    return policy["adaptive_timeout_cap_seconds"]


def load_cap():
    try:
        return cap_from_text(POLICY_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return DEFAULT_CEILING

