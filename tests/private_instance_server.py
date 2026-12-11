"""Test fixture: real loopback server, deterministic local crew, no router traffic."""
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import serve
import webapp

webapp.operations_preflight = lambda **_: None


def crew(goal, *, checkpoint, ask_operator, workspace_root, **_):
    assert "LAB_INSTANCE_ACCESS_TOKEN" not in os.environ
    root = webapp.project_history.path.parent
    assert workspace_root.parent == root
    token = checkpoint.reserve("fixture-build", "1" * 64)
    checkpoint.complete(token, {"draft": goal})
    ask_operator({"fixture": [f"Question for {goal}"]}, ["fixture"])
    deadline = time.monotonic() + 12
    while not (root / "finish").exists() and time.monotonic() < deadline:
        time.sleep(.025)
    return {"verification": "NOT_RUN", "implementation_preview": {
        "files": [{"path": "demo.txt", "content": goal}]}}


webapp.run_feature_crews = crew
sys.exit(serve.main(["--config", sys.argv[1]]))
