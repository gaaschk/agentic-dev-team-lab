import importlib.util
import json
from pathlib import Path
import plistlib
import tempfile
import unittest

spec = importlib.util.spec_from_file_location("service_install", Path(__file__).resolve().parents[1] / "scripts/install_macos_service.py")
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class ServiceInstallTests(unittest.TestCase):
    def test_daemon_runs_as_user_without_secrets_and_survives_logout(self):
        plist = installer.service_plist("/tmp/app", "/tmp/home", "kevin")
        self.assertEqual(plistlib.loads(plistlib.dumps(plist)), plist)
        self.assertEqual(plist["UserName"], "kevin")
        self.assertTrue(plist["RunAtLoad"])
        self.assertTrue(plist["KeepAlive"])
        self.assertEqual(plist["ProgramArguments"][:2], ["/usr/bin/caffeinate", "-i"])
        self.assertNotIn("SMART_ROUTER_API_KEY", plist["EnvironmentVariables"])

    def test_config_private_and_replace_is_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "service.json"
            installer.write_config(path, "http://127.0.0.1:9999/v1", "private-key")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(path.read_text())["DEFAULT_MODEL"], "smart-auto")
            installer.write_config(path, "https://router.example/v1", "new-key")
            self.assertEqual(json.loads(path.read_text())["SMART_ROUTER_API_KEY"], "new-key")
            self.assertEqual(list(Path(tmp).glob(".service-*")), [])

    def test_rejects_url_credentials_and_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "service.json"
            with self.assertRaises(ValueError):
                installer.write_config(path, "https://user:secret@router.example", "key")
            path.symlink_to(Path(tmp) / "elsewhere")
            with self.assertRaises(ValueError):
                installer.write_config(path, "https://router.example", "key")
