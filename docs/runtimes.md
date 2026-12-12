# Workflow runtimes

[Back to the README](../README.md)

## Choose a workflow runtime

The native runtime remains the default and has no third-party dependencies.
`--workflow-runtime openai` runs all five roles with the OpenAI Agents SDK and
includes QA planning automatically. The host still enforces both approval
gates, artifact validation, and bounded retries. This runtime only holds the
Implementer's proposal in memory; it never writes or runs it (only the web
UI's optional output location does that). SDK trace export is disabled; model
requests go to your configured Smart AI Router.

Install the optional SDK in a virtual environment:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-openai.txt
```

Run the whole preview-only workflow with `smart-auto`:

```sh
DEFAULT_MODEL=smart-auto .venv/bin/python -B plan_release.py --workflow-runtime openai --example loan-submission
```

On the Mac with the router project's SDK already installed, you can use
`~/ProjectHome/smart-ai-router/.venv/bin/python` instead. Set
`SMART_ROUTER_URL` and `SMART_ROUTER_API_KEY` as usual. Unset any
`LAB_*_MODEL` role overrides if you want all five roles to use the same route.

To compare just the Reviewer backends, run the separate fixture command:

```sh
LAB_REVIEW_MODEL=smart-sonnet .venv/bin/python -B -m examples.reading_list.review_fixtures --runtime both
```

The runtime registry is in `runtimes/workflow.py`; all runtimes consume the
shared workflow definition in `workflows/release.py`. The SDK Reviewer can
only read the approved criteria and candidate in memory, not execute anything.

### CrewAI

The CrewAI runtime uses a `Flow` to sequence the same workflow definition and
one bounded, read-only Crew task for each role. The shared host gate still
requires explicit plan and design approvals. CrewAI uses the lab's existing
router transport, including the memory opt-out and request ID checks. It
doesn't execute the generated preview or export traces.

CrewAI and the pinned OpenAI Agents SDK require incompatible versions of the
`openai` package, so install CrewAI in a **separate** environment (Python 3.12
was used for testing):

```sh
python3.12 -m venv .venv-crewai
.venv-crewai/bin/python -m pip install -r requirements-crewai.txt
.venv-crewai/bin/python -B plan_release.py --workflow-runtime crewai --example reading-list
```

To compare Reviewer outcomes with identical fixtures and the same router
model pool, run each from its own environment:

```sh
LAB_REVIEW_MODEL=smart-sonnet .venv-crewai/bin/python -B -m examples.reading_list.review_fixtures --runtime crewai
LAB_REVIEW_MODEL=smart-sonnet .venv/bin/python -B -m examples.reading_list.review_fixtures --runtime openai
```

Add `--loan-regression` to either command to test the draft that was incorrectly
treated as an already-submitted application.
