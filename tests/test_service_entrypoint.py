import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

_SPEC = importlib.util.spec_from_file_location(
    "service_entrypoint", Path(__file__).resolve().parents[1] / "scripts/serve.py")
serve = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(serve)

SETTINGS = {"SMART_ROUTER_URL": "http://127.0.0.1:9999/v1", "SMART_ROUTER_API_KEY": "private-value"}


class ServiceEntrypointTests(TestCase):
    def config(self, root, settings=None):
        path = Path(root) / "service.json"
        if path.exists():
            path.chmod(0o600)
        path.write_text(json.dumps(SETTINGS if settings is None else settings))
        path.chmod(0o600)
        return path

    def test_private_config_loads_strings_without_changing_environment(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            path = self.config(tmp, {**SETTINGS, "LAB_PORT": "5051", "DEFAULT_MODEL": "smart-auto"})
            self.assertEqual(serve.load_config(path)["LAB_PORT"], "5051")
            self.assertNotIn("SMART_ROUTER_API_KEY", os.environ)

    def test_missing_invalid_or_public_config_fails_without_leaking_contents(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "missing.json"
            with self.assertRaises(serve.ConfigurationError):
                serve.load_config(path)
            for mode in (0o644, 0o640, 0o400, 0o700):
                path = self.config(tmp)
                path.chmod(mode)
                with self.subTest(mode=mode), self.assertRaises(serve.ConfigurationError):
                    serve.load_config(path)
            path.chmod(0o600)
            path.write_text('"private-value" invalid')
            with self.assertRaises(serve.ConfigurationError) as error:
                serve.load_config(path)
            self.assertNotIn("private-value", str(error.exception))

    def test_rejects_symlinks_directories_and_other_owners(self):
        with TemporaryDirectory() as tmp:
            path = self.config(tmp)
            link = Path(tmp) / "link.json"
            link.symlink_to(path)
            for invalid in (link, Path(tmp)):
                with self.subTest(path=invalid), self.assertRaises(serve.ConfigurationError):
                    serve.load_config(invalid)
            metadata = SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=os.getuid() + 1)
            with patch.object(serve.os, "fstat", return_value=metadata), self.assertRaises(serve.ConfigurationError):
                serve.load_config(path)

    def test_rejects_missing_required_values_unknown_names_and_nonstrings(self):
        invalid = [{}, {**SETTINGS, "SMART_ROUTER_API_KEY": " "},
                   {**SETTINGS, "LD_PRELOAD": "private-value"}, {**SETTINGS, "LAB_PORT": 5050},
                   {**SETTINGS, "LAB_PORT": "\x00"}]
        with TemporaryDirectory() as tmp:
            for settings in invalid:
                with self.subTest(settings=list(settings)), self.assertRaises(serve.ConfigurationError):
                    serve.load_config(self.config(tmp, settings))

    def test_binding_defaults_and_loopback_only(self):
        self.assertEqual(serve.bind_address({}), ("127.0.0.1", 5050))
        self.assertEqual(serve.bind_address({"LAB_BIND_HOST": "::1", "LAB_PORT": "8080"}), ("::1", 8080))
        for host in ("0.0.0.0", "192.168.1.2", "localhost", "private-value"):
            with self.subTest(host=host), self.assertRaises(serve.ConfigurationError):
                serve.bind_address({"LAB_BIND_HOST": host})
        for port in ("0", "65536", "-1", "5.0", " 5050", "private-value"):
            with self.subTest(port=port), self.assertRaises(serve.ConfigurationError):
                serve.bind_address({"LAB_PORT": port})

    def test_connector_port_is_opt_in_distinct_and_off_for_private_instances(self):
        self.assertIsNone(serve.ingress_port({}, 5050, isolated=False))
        self.assertEqual(serve.ingress_port({"LAB_CONNECTOR_INGRESS_PORT": "5051"}, 5050, isolated=False), 5051)
        for value in ("5050", "0", "99999", "all"):
            with self.subTest(value=value), self.assertRaises(serve.ConfigurationError):
                serve.ingress_port({"LAB_CONNECTOR_INGRESS_PORT": value}, 5050, isolated=False)
        with self.assertRaisesRegex(serve.ConfigurationError, "Private staging"):
            serve.ingress_port({"LAB_CONNECTOR_INGRESS_PORT": "5051"}, 5050, isolated=True)

    def test_applies_config_before_import_and_runs_one_threaded_server_without_debug(self):
        app = SimpleNamespace(debug=True, config={"DEBUG": True, "TESTING": True})
        server = Mock()
        factory = Mock(return_value=server)

        def import_app(name):
            self.assertEqual(name, "webapp")
            self.assertEqual(os.environ["SMART_ROUTER_API_KEY"], SETTINGS["SMART_ROUTER_API_KEY"])
            return SimpleNamespace(app=app)

        with (TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True),
              patch.object(serve.importlib, "import_module", side_effect=import_app),
              patch.dict(sys.modules, {"werkzeug.serving": SimpleNamespace(make_server=factory)})):
            path = self.config(tmp, {**SETTINGS, "LAB_PORT": "5051"})
            self.assertEqual(serve.main(["--config", str(path)]), 0)
        factory.assert_called_once_with("127.0.0.1", 5051, app, threaded=True, processes=1)
        server.serve_forever.assert_called_once_with()
        server.server_close.assert_called_once_with()
        self.assertFalse(app.debug)
        self.assertEqual(app.config, {"DEBUG": False, "TESTING": False})

    def test_config_failure_does_not_import_app_and_is_redacted(self):
        with TemporaryDirectory() as tmp, patch.object(serve.importlib, "import_module") as imported:
            path = self.config(tmp, {**SETTINGS, "LAB_BIND_HOST": "private-value"})
            output = io.StringIO()
            with contextlib.redirect_stderr(output), self.assertRaises(SystemExit) as error:
                serve.main(["--config", str(path)])
            self.assertEqual(error.exception.code, 2)
            self.assertNotIn("private-value", output.getvalue())
            imported.assert_not_called()

    def test_server_is_closed_when_serving_fails(self):
        app = SimpleNamespace(debug=True, config={})
        server = Mock()
        server.serve_forever.side_effect = RuntimeError("stopped")
        with (TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True),
              patch.object(serve.importlib, "import_module", return_value=SimpleNamespace(app=app)),
              patch.dict(sys.modules, {"werkzeug.serving": SimpleNamespace(make_server=Mock(return_value=server))})):
            with self.assertRaises(RuntimeError):
                serve.main(["--config", str(self.config(tmp))])
        server.server_close.assert_called_once_with()

    def test_check_validates_and_imports_app_without_opening_listener(self):
        app = SimpleNamespace(debug=True, config={})
        factory = Mock()
        with (TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True),
              patch.object(serve.importlib, "import_module", return_value=SimpleNamespace(app=app)) as imported,
              patch.dict(sys.modules, {"werkzeug.serving": SimpleNamespace(make_server=factory)})):
            path = self.config(tmp)
            self.assertEqual(serve.main(["--config", str(path), "--check"]), 0)
            imported.assert_called_once_with("webapp")
            factory.assert_not_called()
            self.assertFalse(app.debug)

    def test_report_distinguishes_configured_incomplete_and_off_without_exposing_settings(self):
        from team_agents.github_tasks import webhook_config
        from team_agents.slack_decisions import slack_config
        settings = {**SETTINGS, "LAB_GITHUB_TASK_REPOSITORY": "example/private-name",
                    "LAB_GITHUB_WEBHOOK_SECRET": "g" * 36, "LAB_SLACK_BOT_TOKEN": "partial-secret"}
        app = SimpleNamespace(debug=True, config={})
        module = SimpleNamespace(app=app, webhook_config=webhook_config, slack_config=slack_config)
        factory = Mock()
        with (TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True),
              patch.object(serve.importlib, "import_module", return_value=module),
              patch.dict(sys.modules, {"werkzeug.serving": SimpleNamespace(make_server=factory)}),
              contextlib.redirect_stdout(io.StringIO()) as output):
            path = self.config(tmp, settings)
            self.assertEqual(serve.main(["--config", str(path), "--check", "--report"]), 0)
        factory.assert_not_called()
        self.assertEqual(json.loads(output.getvalue()), {
            "mode": "default", "staging_login": "off", "connector_listener": "off",
            "github": "configured", "slack": "incomplete", "delivery_verified": False,
            "listener_started": False,
        })
        for value in settings.values():
            self.assertNotIn(value, output.getvalue())

    def test_report_requires_check_and_does_not_import_app(self):
        with (patch.object(serve.importlib, "import_module") as imported,
              contextlib.redirect_stderr(io.StringIO()),
              self.assertRaises(SystemExit) as error):
            serve.main(["--report"])
        self.assertEqual(error.exception.code, 2)
        imported.assert_not_called()
