"""Implementer prompt and structured file-write proposal."""

import json
import re
from pathlib import PurePosixPath

_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:")

from .agent_retry import RetryableAgentError
from .model_config import agent_model
from .profiles import job_profile

FILE_FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "implementation_files",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "files": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "content": {"type": "string"},
                        },
                        "required": ["path", "content"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["files"],
            "additionalProperties": False,
        },
    },
}


def is_safe_relative_path(path):
    """Reject anything that isn't a plain relative path inside the output directory.

    Backslashes and drive letters are rejected outright rather than validated
    as path separators: a path is checked with PurePosixPath, but written to
    disk with the platform Path, and on Windows both a backslash and a drive
    prefix like "C:" mean something to the second that they don't to the
    first — "C:/evil.txt" isn't absolute by POSIX rules, but WindowsPath
    treats it as drive-rooted, so joining it onto run_dir replaces run_dir
    entirely instead of nesting inside it."""
    if not path or not isinstance(path, str) or "\\" in path or _WINDOWS_DRIVE.match(path):
        return False
    posix = PurePosixPath(path)
    if posix.is_absolute():
        return False
    parts = posix.parts
    return bool(parts) and not any(part in (".", "..") for part in parts)


def parse_files(raw):
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        raise RetryableAgentError("Implementer did not return clean JSON.") from None
    if (not isinstance(data, dict) or set(data) != {"files"} or not isinstance(data["files"], list)
            or not data["files"]):
        raise RetryableAgentError("Implementer returned no files.")
    for file in data["files"]:
        if (not isinstance(file, dict) or set(file) != {"path", "content"}
                or not isinstance(file["content"], str)
                or not is_safe_relative_path(file["path"])):
            raise RetryableAgentError("Implementer proposed an invalid or unsafe file path.")
    return data


def implement(failure, goal, plan, design, qa_plan, *reports, decide, profile=None):
    profile = profile or job_profile("implement")
    implementation_request = json.dumps({
        "goal": goal,
        "approved_plan": plan,
        "approved_design": design,
        # The black-box checks QA will hold the result to; not a widening of scope.
        "qa_plan": qa_plan,
        # Advice from specialists, or review feedback on a rejected draft; it never widens the approved scope.
        **({"specialist_advice": reports} if reports else {}),
        # Why the previous answer was rejected (malformed or incomplete), on a retry.
        **({"prior_failure": str(failure).split(" (request ID:", 1)[0]} if failure is not None else {}),
    })
    retry = (" Your previous answer was rejected: fix prior_failure while still meeting every "
             "approved requirement." if failure is not None else "")
    raw = decide(
        profile.instructions(),
        "Propose file paths and file contents for the approved product below. "
        "Each path must be relative, inside the project, and contain no '..' segment." + retry + "\n\n"
        + implementation_request,
        response_format=FILE_FORMAT,
        model=agent_model(profile, "LAB_IMPLEMENTER_MODEL"), stage=profile.role,
    )
    return parse_files(raw)
