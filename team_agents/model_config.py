"""Resolve model selection consistently for the workflow and examples.

Order for an agent: its own ``LAB_<ID>_MODEL``, then the job's legacy variable,
then a host-owned per-role default from ``config/role_models.json``, then
``DEFAULT_MODEL``, then ``smart-auto``. The per-role file holds cheap routes for
small structured roles (Operations, the decision adviser, the product-question
reviewer, and memory steps). ``LAB_ROLE_MODELS=off`` ignores the file.

A route that came from the file carries a fallback: if the router refuses it
because nothing in its catalog matches (HTTP 422), the transport retries that
call once on the route the role would otherwise have used.
"""

import json
import os
import re
from functools import lru_cache
from pathlib import Path

ROLE_MODELS_PATH = Path(__file__).resolve().parents[1] / "config" / "role_models.json"
_ROUTE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+~-]{0,199}\Z")
_KEY = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")


class DefaultRoute(str):
    """A route taken from config/role_models.json, with the route to use instead
    if the router can't serve it."""

    fallback = None

    def __new__(cls, value, fallback):
        route = super().__new__(cls, value)
        route.fallback = fallback
        return route


def resolve_model(*role_variables):
    """The first nonblank setting wins, then DEFAULT_MODEL."""
    for variable in role_variables:
        override = os.getenv(variable, "").strip() if variable else ""
        if override:
            return override
    return os.getenv("DEFAULT_MODEL", "").strip() or "smart-auto"


@lru_cache(maxsize=4)
def _load_role_models(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ValueError(f"Could not read {Path(path).name}: {exc}") from None
    models = data.get("models") if isinstance(data, dict) and data.get("version") == 1 else None
    if not isinstance(models, dict) or not all(
            isinstance(k, str) and _KEY.fullmatch(k) and isinstance(v, str) and _ROUTE.fullmatch(v)
            for k, v in models.items()):
        raise ValueError(f"{Path(path).name} must be {{\"version\": 1, \"models\": {{role: route}}}}.")
    return dict(models)


def role_models(path=None):
    """The per-role defaults in effect: {} when switched off or absent."""
    if os.getenv("LAB_ROLE_MODELS", "").strip().lower() == "off":
        return {}
    return _load_role_models(str(path or ROLE_MODELS_PATH))


def role_default(key, fallback):
    """``fallback`` unless the per-role file names a route for ``key``."""
    route = role_models().get(key) if key else None
    return DefaultRoute(route, fallback) if route and route != fallback else fallback


def agent_model(profile, job_variable=None):
    """An agent's own setting (LAB_<ID>_MODEL), the job's legacy one, then its per-role default."""
    own = f"LAB_{profile.key.upper()}_MODEL" if profile.key else None
    for variable in (own, job_variable):
        override = os.getenv(variable, "").strip() if variable else ""
        if override:
            return override
    return role_default(profile.key, resolve_model())


def stage_model(key, fallback):
    """A model for one kind of step, independent of who runs it: ``LAB_<KEY>_MODEL``,
    then the per-role file, then the agent's own model (``fallback``)."""
    override = os.getenv(f"LAB_{key.upper()}_MODEL", "").strip()
    if override:
        return override
    return role_default(key, fallback)
