import importlib.util
import io
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zipfile import ZipFile

from scripts import serve


class PrivateInstancesTests(unittest.TestCase):
    def test_requires_private_explicit_data_directory_and_exclusive_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "instance"
            data.mkdir(mode=0o700)
            self.assertIsNone(serve.instance_directory({}))
            self.assertEqual(serve.instance_directory({"LAB_INSTANCE_DATA": str(data)}), data.resolve())
            with serve.exclusive_instance(data):
                with self.assertRaisesRegex(serve.ConfigurationError, "already in use"):
                    with serve.exclusive_instance(data):
                        self.fail("Two processes must not serve the same private instance.")
            data.chmod(0o755)
            for path in (data, root / "missing", Path("relative/path")):
                with self.subTest(path=path), self.assertRaises(serve.ConfigurationError):
                    serve.instance_directory({"LAB_INSTANCE_DATA": str(path)})
            data.chmod(0o700)
            with self.assertRaisesRegex(serve.ConfigurationError, "unrestricted host shell"):
                serve.instance_directory({"LAB_INSTANCE_DATA": str(data), "LAB_AGENT_SHELL": "host"})
            with self.assertRaisesRegex(serve.ConfigurationError, "connectors off") as error:
                serve.instance_directory({"LAB_INSTANCE_DATA": str(data), "LAB_SLACK_BOT_TOKEN": "private-test"})
            self.assertNotIn("private-test", str(error.exception))
            (data / "project_history.sqlite3").symlink_to(root / "unrelated.sqlite3")
            with self.assertRaisesRegex(serve.ConfigurationError, "no linked entries"):
                serve.instance_directory({"LAB_INSTANCE_DATA": str(data)})

    @unittest.skipUnless(importlib.util.find_spec("flask"), "Flask not installed")
    def test_two_loopback_processes_run_concurrently_with_independent_state(self):
        fixture = Path(__file__).with_name("private_instance_server.py")

        def port():
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                return sock.getsockname()[1]

        def request(address, route, payload=None):
            data = json.dumps(payload).encode() if payload is not None else None
            req = Request(address + route, data=data, headers={"Content-Type": "application/json"})
            try:
                with urlopen(req, timeout=.5) as reply:
                    return reply.status, reply.read()
            except HTTPError as err:
                with err:
                    return err.code, b""

        def wait_for(predicate):
            until = time.monotonic() + 8
            while time.monotonic() < until:
                try:
                    if result := predicate():
                        return result
                except (URLError, ConnectionError):
                    pass
                time.sleep(.03)
            self.fail("An isolated instance did not reach the expected state.")

        def startup(tag, home):
            root = home / tag
            root.mkdir(mode=0o700)
            listen = port()
            cfg = home / (tag + ".json")
            cfg.write_text(json.dumps({"LAB_INSTANCE_DATA": str(root), "LAB_PORT": str(listen),
                                       "SMART_ROUTER_URL": "http://127.0.0.1:1",
                                       "SMART_ROUTER_API_KEY": "fake-fixture-key"}))
            cfg.chmod(0o600)
            process = subprocess.Popen([sys.executable, "-B", str(fixture), str(cfg)],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            # Register cleanup before waiting on the service.
            self.addCleanup(stop, process)
            address = f"http://127.0.0.1:{listen}"
            wait_for(lambda: request(address, "/state")[0] == 200)
            return address, root, process

        def stop(process):
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3)

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            left, left_root, left_process = startup("left", home)
            right, right_root, right_process = startup("right", home)
            try:
                for address, brief in ((left, "left brief"), (right, "right brief")):
                    payload = {"goal": brief, "workflow": "feature-crews", "autonomous": True}
                    self.assertEqual(request(address, "/start", payload)[0], 200)
                    self.assertEqual(request(address, "/start", payload)[0], 409)

                def state(address):
                    return json.loads(request(address, "/state")[1])

                lstate, rstate = state(left), state(right)
                self.assertFalse(lstate["done"])
                self.assertFalse(rstate["done"])
                lrun, rrun = lstate["run_id"], rstate["run_id"]
                self.assertNotEqual(lrun, rrun)
                self.assertEqual(request(left, f"/runs/{rrun}/brief")[0], 404)
                self.assertEqual(request(right, f"/runs/{lrun}/brief")[0], 404)

                for address, root, own, other in ((left, left_root, lrun, "right brief"),
                                                  (right, right_root, rrun, "left brief")):
                    inbox = wait_for(lambda: json.loads(request(address, "/decisions")[1])["questions"])
                    self.assertEqual([q["run_id"] for q in inbox], [own])
                    self.assertNotIn(other, json.dumps(inbox))
                    (root / "finish").touch()

                for address, own, other, brief in ((left, lrun, rrun, "left brief"),
                                                    (right, rrun, lrun, "right brief")):
                    wait_for(lambda: state(address)["done"])
                    self.assertEqual(request(address, f"/runs/{other}/download")[0], 404)
                    status, archive = request(address, f"/runs/{own}/download")
                    self.assertEqual(status, 200)
                    with ZipFile(io.BytesIO(archive)) as bundle:
                        self.assertEqual(bundle.read("project/demo.txt").decode(), brief)
            finally:
                stop(left_process)
                stop(right_process)
