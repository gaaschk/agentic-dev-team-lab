import contextlib
import io
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError

import plan_release
from team_agents import model_config
from team_agents.model_config import DefaultRoute, agent_model, role_default, role_models, stage_model

ENV = {"SMART_ROUTER_URL": "https://example.invalid", "SMART_ROUTER_API_KEY": "test"}


def profile(key):
    return SimpleNamespace(key=key)


class RoleModelTests(TestCase):
    def test_shipped_file_routes_only_the_small_roles(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(role_models(), {"operations": "smart-flash", "decision_adviser": "smart-flash",
                                             "question_review": "smart-flash", "memory": "smart-flash"})
            for key in ("operations", "decision_adviser"):
                route = agent_model(profile(key))
                self.assertEqual((route, route.fallback), ("smart-flash", "smart-auto"))
            for key in ("architect", "implementer", "reviewer", "product_lead", None):
                route = agent_model(profile(key), "LAB_REVIEW_MODEL")
                self.assertEqual(route, "smart-auto")
                self.assertNotIsInstance(route, DefaultRoute)

    def test_precedence_and_switch_off(self):
        with patch.dict("os.environ", {"LAB_OPERATIONS_MODEL": "smart-auto", "DEFAULT_MODEL": "smart-sonnet"},
                        clear=True):
            # An explicit per-agent setting still wins; the file beats DEFAULT_MODEL.
            self.assertEqual(agent_model(profile("operations"), "LAB_OPERATIONS_MODEL"), "smart-auto")
            route = agent_model(profile("decision_adviser"))
            self.assertEqual((route, route.fallback), ("smart-flash", "smart-sonnet"))
            self.assertEqual(agent_model(profile("architect")), "smart-sonnet")
        with patch.dict("os.environ", {"LAB_ROLE_MODELS": "off"}, clear=True):
            self.assertEqual(role_models(), {})
            self.assertEqual(agent_model(profile("operations")), "smart-auto")
            self.assertEqual(stage_model("memory", "smart-sonnet"), "smart-sonnet")

    def test_stage_model(self):
        with patch.dict("os.environ", {"LAB_MEMORY_MODEL": "smart-google"}, clear=True):
            self.assertEqual(stage_model("memory", "smart-auto"), "smart-google")
        with patch.dict("os.environ", {}, clear=True):
            route = stage_model("question_review", "smart-sonnet")
            self.assertEqual((route, route.fallback), ("smart-flash", "smart-sonnet"))
            self.assertEqual(stage_model("unlisted", "smart-sonnet"), "smart-sonnet")
            self.assertEqual(role_default("memory", "smart-flash"), "smart-flash")  # same route: no fallback

    def test_file_is_validated(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "role_models.json"
            for bad in ('{"version": 2, "models": {}}', '{"version": 1, "models": {"x": "bad route"}}',
                        '{"version": 1, "models": {"Bad-Key": "smart-auto"}}', "not json"):
                path.write_text(bad)
                model_config._load_role_models.cache_clear()
                with self.assertRaises(ValueError):
                    role_models(path)
            model_config._load_role_models.cache_clear()
            self.assertEqual(role_models(Path(root) / "missing.json"), {})


class FallbackTests(TestCase):
    def test_router_refusal_of_a_per_role_route_retries_once_on_the_usual_route(self):
        sent = []

        def reply(request, timeout):
            model = json.loads(request.data)["model"]
            sent.append(model)
            if model == "smart-flash":
                raise HTTPError(request.full_url, 422, "no model", {"X-Request-ID": "x"}, None)
            response = io.StringIO(json.dumps({"choices": [{"message": {"content": "Answer"}}]}))
            response.headers = {"X-Smart-Router-Memory": "off", "X-Request-ID": request.get_header("X-request-id")}
            return response

        with patch.dict("os.environ", ENV), patch.object(plan_release, "build_opener") as build:
            build.return_value.open.side_effect = reply
            with contextlib.redirect_stderr(io.StringIO()) as log:
                answer = plan_release.ask_role("Role", "Goal", model=DefaultRoute("smart-flash", "smart-auto"),
                                               stage="Operations")
            self.assertEqual(answer, "Answer")
            self.assertEqual(sent, ["smart-flash", "smart-auto"])
            self.assertIn("retrying once on smart-auto", log.getvalue())

            # A route someone chose on purpose is never swapped behind their back.
            sent.clear()
            with self.assertRaisesRegex(SystemExit, "HTTP 422"), contextlib.redirect_stderr(io.StringIO()):
                plan_release.ask_role("Role", "Goal", model="smart-flash", stage="Operations")
            self.assertEqual(sent, ["smart-flash"])


class MemoryRouteTests(TestCase):
    def test_memory_steps_use_the_memory_route(self):
        from team_agents.workbench import Team

        seen = []
        team = Team(lambda *a, **k: seen.append(k["model"]) or "{}", emit=lambda _: None)
        with patch.dict("os.environ", {}, clear=True):
            team._ask("Architect", "smart-sonnet")("system", "task")
            route = seen[-1]
            self.assertEqual((route, route.fallback), ("smart-flash", "smart-sonnet"))
        with patch.dict("os.environ", {"LAB_ROLE_MODELS": "off"}, clear=True):
            team._ask("Architect", None)("system", "task")
            self.assertEqual(seen[-1], "smart-auto")
