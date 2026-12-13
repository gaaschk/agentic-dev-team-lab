#!/usr/bin/env python3
"""Run the lab as one loopback-only process; dependencies are installed separately."""

import argparse
from contextlib import contextmanager, nullcontext
import fcntl
import hmac
import importlib
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import sys
import threading

DEFAULT_CONFIG = Path.home() / "Library/Application Support/AgenticDevTeam/service.json"
MAX_CONFIG_BYTES = 64 * 1024
_ENV_NAME = re.compile(r"LAB_[A-Z][A-Z0-9_]*\Z")
_ACCESS_SETTING = "LAB_INSTANCE_ACCESS_TOKEN"
_ROUTER_SETTINGS = {"SMART_ROUTER_URL", "SMART_ROUTER_API_KEY"}


class ConfigurationError(ValueError):
    """Safe-to-display configuration failure; never includes setting values."""


def load_config(path):
    """Read private settings without following a file symlink or exposing secrets."""
    descriptor = None
    try:
        # O_NOFOLLOW checks the opened object, not an earlier race-prone path check.
        descriptor = os.open(Path(path).expanduser(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise ConfigurationError("Service config must be a regular file owned by this user with mode 0600.")
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = None
            raw = stream.read(MAX_CONFIG_BYTES + 1)
        if len(raw) > MAX_CONFIG_BYTES:
            raise ConfigurationError("Service config exceeds the size limit.")
        settings = json.loads(raw)
    except ConfigurationError:
        raise
    except (OSError, ValueError, UnicodeError):
        raise ConfigurationError("Cannot read service config. Create a private, valid JSON config file.") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)
    if (not isinstance(settings, dict) or any(
            not isinstance(name, str)
            or not (name in _ROUTER_SETTINGS or name == "DEFAULT_MODEL" or _ENV_NAME.fullmatch(name))
            or not isinstance(value, str) or "\x00" in value
            for name, value in settings.items())):
        raise ConfigurationError("Service config must contain supported environment names and string values.")
    if any(not settings.get(name, "").strip() for name in _ROUTER_SETTINGS):
        raise ConfigurationError("Service config requires SMART_ROUTER_URL and SMART_ROUTER_API_KEY.")
    return settings


def bind_address(environment):
    host = environment.get("LAB_BIND_HOST", "127.0.0.1")
    try:
        # A literal address avoids hostname resolution changing exposure later.
        if not ipaddress.ip_address(host).is_loopback:
            raise ValueError
        port_text = environment.get("LAB_PORT", "5050")
        if not re.fullmatch(r"[0-9]{1,5}", port_text):
            raise ValueError
        port = int(port_text)
        if not 1 <= port <= 65535:
            raise ValueError
    except (TypeError, ValueError):
        raise ConfigurationError("LAB_BIND_HOST must be a loopback IP and LAB_PORT must be 1–65535.") from None
    return host, port


_HOOK_PATHS = {"/connectors/github/webhook", "/connectors/slack/answer"}


def ingress_port(environment, ui_port, *, isolated):
    raw = environment.get("LAB_CONNECTOR_INGRESS_PORT")
    if raw is None:
        return None
    if isolated:
        raise ConfigurationError("Private staging instances must leave the connector listener off.")
    if not re.fullmatch(r"[0-9]{1,5}", raw) or not 1 <= int(raw) <= 65535 or int(raw) == ui_port:
        raise ConfigurationError("LAB_CONNECTOR_INGRESS_PORT must be a separate port between 1 and 65535.")
    return int(raw)


def webhook_only(app):
    """Keep the operator API off the external webhook-facing listener."""
    def handle(environ, start_response):
        if (environ.get("REQUEST_METHOD") == "POST" and environ.get("PATH_INFO") in _HOOK_PATHS
                and not environ.get("QUERY_STRING") and not environ.get("SCRIPT_NAME")):
            return app(environ, start_response)
        body = b"Not found."
        start_response("404 Not Found", [("Content-Type", "text/plain; charset=utf-8"),
                                         ("Content-Length", str(len(body))), ("Cache-Control", "no-store")])
        return [body]
    return handle


@contextmanager
def connector_listener(host, port, app, make_server):
    if port is None:
        yield
        return
    from werkzeug.serving import WSGIRequestHandler

    class HookRequestHandler(WSGIRequestHandler):
        timeout = 10

        def log_request(self, code="-", size="-"):
            self.log("info", "Connector ingress status %s", code)

        def log_error(self, message, *args):
            self.log("warning", "Connector ingress rejected a malformed request.")

    listener = make_server(host, port, webhook_only(app), request_handler=HookRequestHandler,
                           threaded=False, processes=1)
    thread = threading.Thread(target=listener.serve_forever, name="connector-ingress", daemon=True)
    try:
        thread.start()
        try:
            yield
        finally:
            listener.shutdown()
            thread.join(timeout=2)
    finally:
        listener.server_close()


def instance_directory(environment):
    """Opt-in local-instance separation, never a directory supplied by a request."""
    raw = environment.get("LAB_INSTANCE_DATA")
    if raw is None:
        return None
    try:
        path = Path(raw)
        if not path.is_absolute() or path.is_symlink():
            raise ValueError
        instance = path.resolve(strict=True)
        info = instance.stat()
        legacy = (Path(__file__).resolve().parents[1] / ".agents").resolve()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o700 or
                instance == legacy or instance in legacy.parents or legacy in instance.parents):
            raise ValueError
        if any(child.is_symlink() for child in instance.iterdir()):
            raise ValueError
    except (OSError, ValueError, RuntimeError):
        raise ConfigurationError("LAB_INSTANCE_DATA must be a separate absolute private directory owned by "
                                 "this user, mode 0700, with no linked entries.") from None
    if environment.get("LAB_AGENT_SHELL") == "host":
        raise ConfigurationError("Isolated instances do not support unrestricted host shell access.")
    if any(value for key, value in environment.items() if key.startswith(("LAB_GITHUB_", "LAB_SLACK_"))):
        raise ConfigurationError("Isolated staging instances must leave GitHub and Slack connectors off.")
    return instance


def private_access_token(settings, instance):
    token = settings.pop(_ACCESS_SETTING, None)
    if token is not None and (instance is None or not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", token)):
        raise ConfigurationError("Private access requires a separate instance and a URL-safe token of 43–128 characters.")
    return token


def private_ui(app, token, host, port):
    """Opt-in guard for one loopback staging instance; never enable external ingress here."""
    from werkzeug.datastructures import Authorization
    from werkzeug.wrappers import Response

    authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    origin = f"http://{authority}"
    secret = token.encode("ascii")

    def handle(environ, start_response):
        supplied_origin = environ.get("HTTP_ORIGIN")
        if (environ.get("HTTP_HOST") != authority
                or environ.get("HTTP_SEC_FETCH_SITE") in {"cross-site", "same-site"}
                or (supplied_origin is not None and supplied_origin != origin)):
            return Response("This private instance accepts only its loopback origin.", status=403,
                            headers={"Cache-Control": "no-store"})(environ, start_response)
        header = environ.pop("HTTP_AUTHORIZATION", "")
        auth = Authorization.from_header(header) if len(header) <= 512 and header.isascii() else None
        if (auth is None or auth.type != "basic" or auth.username != "operator"
                or not hmac.compare_digest((auth.password or "").encode("utf-8"), secret)):
            return Response("Private staging credentials required.", status=401, headers={
                "WWW-Authenticate": f'Basic realm="Dev Team staging {port}", charset="UTF-8"',
                "Cache-Control": "no-store",
            })(environ, start_response)
        return app(environ, start_response)
    return handle


@contextmanager
def private_permissions():
    previous = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(previous)


@contextmanager
def exclusive_instance(root):
    try:
        fd = os.open(root / ".web-instance.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError:
        raise ConfigurationError("Could not reserve this private instance.") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ConfigurationError("Could not reserve this private instance.")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ConfigurationError("This private instance is already in use.") from None
        yield
    finally:
        os.close(fd)


def config_report(environment, webapp, *, isolated, login, listener):
    """Static readiness labels only. Never include identifiers or secret values."""
    def status(prefix, configured):
        if configured:
            return "configured"
        if any(value for key, value in environment.items() if key.startswith(prefix)):
            return "incomplete"
        return "off"

    return {
        "mode": "private-staging" if isolated else "default",
        "staging_login": "configured" if login else "off",
        "connector_listener": "configured" if listener else "off",
        "github": status("LAB_GITHUB_", webapp.webhook_config(environment) is not None),
        "slack": status("LAB_SLACK_", webapp.slack_config(environment) is not None),
        "listener_started": False,
        "delivery_verified": False,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG,
                        help="Private JSON settings file (owned by this user, mode 0600).")
    parser.add_argument("--check", action="store_true",
                        help="Validate private settings and import the app without serving.")
    parser.add_argument("--report", action="store_true",
                        help="With --check, print a redacted JSON configuration report.")
    args = parser.parse_args(argv)
    if args.report and not args.check:
        parser.error("--report requires --check and never starts a listener.")
    try:
        settings = load_config(args.config)
        # The UI secret is config-file-only, never an agent/provider environment variable.
        os.environ.pop(_ACCESS_SETTING, None)
        environment = {**os.environ, **settings}
        host, port = bind_address(environment)
        instance = instance_directory(environment)
        hooks = ingress_port(environment, port, isolated=instance is not None)
        token = private_access_token(settings, instance)
        os.environ.update(settings)
        # Running a script normally puts scripts/, not the checkout root, on sys.path.
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from team_agents.crew_limits import worker_limit
        from team_agents.spend import spend_limit

        try:
            worker_limit(environment)
            spend_limit(environment)
        except ValueError as exc:
            raise ConfigurationError(str(exc)) from None
        separate = bool(instance and not args.check)
        with (private_permissions() if separate else nullcontext(),
              exclusive_instance(instance) if separate else nullcontext()):
            webapp = importlib.import_module("webapp")
            from werkzeug.serving import make_server

            webapp.app.debug = False
            webapp.app.config.update(DEBUG=False, TESTING=False)
            if instance:
                webapp.configure_private_instance(instance)
            if hooks is not None and not (webapp.webhook_config(environment) or webapp.slack_config(environment)):
                raise ConfigurationError("The connector listener requires an explicitly configured supported connector.")
            if args.check:
                if args.report:
                    print(json.dumps(config_report(environment, webapp, isolated=instance is not None,
                                                   login=token is not None, listener=hooks is not None)))
                return 0
            ui = private_ui(webapp.app, token, host, port) if token is not None else webapp.app
            server = make_server(host, port, ui, threaded=True, processes=1)
            try:
                with connector_listener(host, hooks, webapp.app, make_server):
                    server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                server.server_close()
    except ConfigurationError as exc:
        parser.exit(2, f"Service configuration error: {exc}\n")
    return 0



if __name__ == "__main__":
    raise SystemExit(main())
