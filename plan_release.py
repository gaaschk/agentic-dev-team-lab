import argparse
import http.client
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

from team_agents.agent_retry import (AgentRetry, CreditsUnavailable, EmptyModelResponse, LocalInferenceTimeout, RetryableAgentError,
                                     TransientTimeout)
from team_agents.model_config import resolve_model
from team_agents.spend import SPEND_METER, SpendMeter, metered, spend_limit
from team_agents.crew_metrics import CREW_QUEUE_WAIT, OBSERVE_CALL, token_count, verified_cost
from team_agents.role_agents import run as native_artifacts
from examples import EXAMPLES, load_brief, load_integration_checks
from runtimes import select_reviewer
from runtimes.workflow import WORKFLOW_RUNTIMES
from workflows.release import release_workflow
from workflows.feature_crews import run as run_feature_crews
from workflows.integration_qa import select_suite


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_ROUTE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+~-]{0,199}\Z")
_PROVIDERS = {"openrouter", "ollama", "bedrock"}


def _verified_route(headers, request_id):
    if not headers or headers.get("X-Request-ID") != request_id:
        return None
    model = headers.get("X-Smart-Router-Upstream-Model", "")
    provider = headers.get("X-Smart-Router-Upstream-Provider", "")
    status = headers.get("X-Smart-Router-Upstream-Status", "")
    if (_ROUTE_ID.fullmatch(model) and provider in _PROVIDERS
            and re.fullmatch(r"[1-5][0-9]{2}", status)):
        return provider, model, status
    return None


def _route_diagnostic(headers, request_id, *, old_router_success=False):
    if not headers or headers.get("X-Request-ID") != request_id:
        return "upstream route unavailable"
    if verified := _verified_route(headers, request_id):
        provider, model, status = verified
        return f"last upstream provider: {provider}; model: {model}; status: {status}"
    if old_router_success:
        routed = headers.get("X-Routed-Model", "")
        if _ROUTE_ID.fullmatch(routed):
            # Old responses can retain the initial selection after failover.
            return f"router-reported model: {routed}; final upstream route unavailable"
    return "upstream route unavailable"


def ask_role(role, goal, *, response_format=None, model=None, stage="Model", timeout=120):
    missing = [name for name in REQUIRED_ENV if not os.environ.get(name)]
    if missing:
        # One line naming the fix, where the KeyError traceback used to be.
        raise SystemExit(f"{' and '.join(missing)} {'is' if len(missing) == 1 else 'are'} not set."
                         ' See README "Run the team".')
    meter = SPEND_METER.get()
    if meter is not None:
        meter.check(stage)
    request_id = str(uuid4())
    started = time.monotonic()

    selected_model = model or resolve_model()
    requested = selected_model if _ROUTE_ID.fullmatch(selected_model) else "unavailable"

    def diagnostic(reason, headers=None, *, old_router_success=False, usage=None):
        elapsed = time.monotonic() - started
        queue_wait = CREW_QUEUE_WAIT.get()
        if observer := OBSERVE_CALL.get():
            provider, upstream, _ = _verified_route(headers, request_id) or (None, None, None)
            usage = usage if isinstance(usage, dict) else {}
            observer({"stage": stage, "requested": requested, "provider": provider, "model": upstream,
                      "outcome": reason.split(" (", 1)[0], "elapsed": elapsed, "timeout": timeout,
                      "queue_wait": queue_wait,
                      "input_tokens": token_count(usage.get("prompt_tokens")),
                      "output_tokens": token_count(usage.get("completion_tokens")),
                      "cost_usd": verified_cost(usage.get("cost")) if provider else None})
        route = _route_diagnostic(headers, request_id, old_router_success=old_router_success)
        queue = "" if queue_wait is None else f"; crew dispatch queue: {queue_wait:.3f}s"
        return (f"{stage}: {reason} after {elapsed:.1f}s "
                f"(request ID: {request_id}; requested model: {requested}; {route}{queue}).")
    base = os.environ["SMART_ROUTER_URL"].rstrip("/")
    url = base.removesuffix("/v1") + "/v1/chat/completions"
    body = {
        "model": selected_model,
        "agent": False,
        "stream": False,
        "messages": [
            {"role": "system", "content": role},
            {"role": "user", "content": goal},
        ],
    }
    if response_format is not None:
        body["response_format"] = response_format

    request = Request(
        url,
        data=json.dumps(body).encode(),
        headers={
            "Authorization": "Bearer " + os.environ["SMART_ROUTER_API_KEY"],
            "Content-Type": "application/json",
            "User-Agent": "agentic-dev-team-lab/0.1",
            "X-Smart-Router-Memory": "off",
            "X-Request-ID": request_id,
        },
    )
    try:
        with build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            if response.headers.get("X-Smart-Router-Memory") != "off":
                raise SystemExit(diagnostic("router did not confirm memory is off"))
            if response.headers.get("X-Request-ID") != request_id:
                raise SystemExit(diagnostic("router did not echo the request ID"))
            data = json.load(response)
            answer = data["choices"][0]["message"].get("content")
            if not isinstance(answer, str) or not answer.strip():
                raise EmptyModelResponse(diagnostic("router returned no text content", response.headers))
            print(diagnostic("response received", response.headers, old_router_success=True,
                             usage=data.get("usage")), file=sys.stderr)
            if meter is not None:
                usage = data.get("usage")
                meter.add(verified_cost(usage.get("cost")) if isinstance(usage, dict) else None)
            return answer
    except HTTPError as exc:
        fallback = getattr(selected_model, "fallback", None)
        if exc.code == 422 and fallback:
            # A per-role default the router's catalog can't serve: use the role's usual route.
            print(diagnostic(f"router refused per-role route {selected_model} (HTTP 422); "
                             f"retrying once on {fallback}", exc.headers), file=sys.stderr)
            return ask_role(role, goal, response_format=response_format, model=str(fallback),
                            stage=stage, timeout=timeout)
        # 520-524 are Cloudflare gateway errors in front of the router; 504/522/524 are timeouts.
        if exc.code == 402:
            error = CreditsUnavailable
        elif exc.code in {504, 522, 524}:
            error = TransientTimeout
        elif exc.code in {408, 429, 500, 502, 503, 520, 521, 523}:
            error = RetryableAgentError
        else:
            error = SystemExit
        raise error(diagnostic(f"router returned HTTP {exc.code}", exc.headers)) from None
    except TimeoutError:
        raise LocalInferenceTimeout(diagnostic("request timed out")) from None
    except URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise TransientTimeout(diagnostic("connection timed out")) from None
        raise RetryableAgentError(diagnostic(f"connection failed ({type(exc.reason).__name__})")) from None
    except (ConnectionError, http.client.HTTPException) as exc:
        raise RetryableAgentError(diagnostic(f"response interrupted ({type(exc).__name__})")) from None
    except (ValueError, KeyError, IndexError, AttributeError, TypeError):
        raise RetryableAgentError(diagnostic("router returned a malformed response")) from None


REQUIRED_ENV = ("SMART_ROUTER_URL", "SMART_ROUTER_API_KEY")


def approve_on_stdin(prompt):
    """A gate's answer from the terminal. EOF (piped or closed stdin) is a
    rejection, matching the runner's own EOF handling; Ctrl-C stops cleanly."""
    try:
        return input(prompt).strip().lower() == "y"
    except EOFError:
        print("\nNo input received (stdin closed); treated as a rejection.")
        return False


def summarize_preview(preview):
    """What the crew built, in a few lines, before the full JSON blob."""
    files = preview.get("implementation_preview", {}).get("files", [])
    verdict = preview.get("verification", "NOT_RUN")
    lines = [f"Preview: {len(files)} file(s), verification: {verdict}."]
    for file in files[:10]:
        lines.append(f"  - {file['path']} ({len(str(file['content']))} chars)")
    if len(files) > 10:
        lines.append(f"  … and {len(files) - 10} more")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="Plan, design, and review a product brief.")
    parser.add_argument("--workflow-runtime", choices=WORKFLOW_RUNTIMES, default="native",
                        help="runtime for the release workflow (default: native)")
    parser.add_argument("--feature-crews", action="store_true",
                        help="preview a collaborative multi-feature delivery run")
    parser.add_argument("--integration-checks", type=Path,
                        help="trusted JSON acceptance checks for --feature-crews")
    brief = parser.add_mutually_exclusive_group(required=True)
    brief.add_argument("prompt", nargs="?", help="custom product brief")
    brief.add_argument("--example", choices=EXAMPLES, help="use a bundled product brief")
    args = parser.parse_args()

    goal = load_brief(args.example) if args.example else args.prompt
    if not goal.strip():
        parser.error("prompt cannot be blank")
    try:
        meter = SpendMeter(spend_limit())
    except ValueError as exc:
        parser.error(str(exc))
    ask = metered(ask_role, meter)

    bundled_checks = load_integration_checks(args.example) if args.example else None
    if (bundled_checks is not None or args.example == "loan-browser-pilot") and not args.feature_crews:
        parser.error(f"--example {args.example} requires --feature-crews")
    if args.integration_checks and args.example == "loan-browser-pilot":
        parser.error("The browser sample uses its bundled browser check.")
    if args.integration_checks and not args.feature_crews:
        parser.error("--integration-checks requires --feature-crews")
    spending = SPEND_METER.set(meter)  # transports that call ask_role directly in this thread
    try:
        if args.feature_crews:
            if args.workflow_runtime != "native":
                parser.error("--feature-crews uses the native runtime")
            checks = (json.loads(args.integration_checks.read_text(encoding="utf-8"))
                      if args.integration_checks else bundled_checks)
            suite = select_suite(args.example, checks)
            if suite and hasattr(suite, "runtime_problem") and (blocked := suite.runtime_problem()):
                parser.error(f"Browser QA cannot run: {blocked}")
            preview = run_feature_crews(goal, decide=ask, integration=suite,
                                        approve=approve_on_stdin)
            if preview is not None:
                print(summarize_preview(preview))
                print(json.dumps(preview, indent=2))
                if suite is not None and preview["verification"] != "PASS":
                    raise SystemExit(1)
            return

        engine = WORKFLOW_RUNTIMES[args.workflow_runtime]
        reviewer = select_reviewer(getattr(engine, "review_runtime", "native"), decide=ask)
        try:
            workflow = release_workflow(
                decide=getattr(engine, "decide", ask), review=reviewer,
                artifact_runner=getattr(engine, "artifact_runner", native_artifacts),
            )
        except ValueError as exc:
            raise SystemExit(f"Configuration error: {exc}") from None
        engine(workflow, {"goal": goal}, retry=AgentRetry(), prompt=input, emit=print)
    except (OSError, ValueError, RetryableAgentError) as exc:
        label = "Feature crews stopped" if args.feature_crews else "Run stopped"
        raise SystemExit(f"{label}: {exc}") from None
    except KeyboardInterrupt:
        raise SystemExit("Stopped. Nothing was written.") from None
    finally:
        SPEND_METER.reset(spending)
        if meter.spent or meter.unknown:
            print(meter.summary(), file=sys.stderr)


if __name__ == "__main__":
    main()
