#!/usr/bin/env python3
"""Run the lab as one loopback-only process; dependencies are installed separately."""

import argparse
import importlib
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import sys

DEFAULT_CONFIG = Path.home() / "Library/Application Support/AgenticDevTeam/service.json"
MAX_CONFIG_BYTES = 64 * 1024
_ENV_NAME = re.compile(r"LAB_[A-Z][A-Z0-9_]*\Z")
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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG,
                        help="Private JSON settings file (owned by this user, mode 0600).")
    parser.add_argument("--check", action="store_true",
                        help="Validate private settings and import the app without serving.")
    args = parser.parse_args(argv)
    try:
        settings = load_config(args.config)
        host, port = bind_address({**os.environ, **settings})
    except ConfigurationError as exc:
        parser.exit(2, f"Service configuration error: {exc}\n")
    os.environ.update(settings)
    # Running a script normally puts scripts/, not the checkout root, on sys.path.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    webapp = importlib.import_module("webapp")
    from werkzeug.serving import make_server

    webapp.app.debug = False
    webapp.app.config.update(DEBUG=False, TESTING=False)
    if args.check:
        return 0
    server = make_server(host, port, webapp.app, threaded=True, processes=1)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
