# Reading-list example

Run these commands from the project root. This example is not imported by the
reusable workflow.

## Ask the team for a plan

```sh
python3 -B plan_release.py --example reading-list
```

This prints an independent QA plan but does not run tests or write a candidate.
The team is free to propose a public interface. The exercises below target the
older, specific menu-driven fixture, not any newly generated reading-list design.

## Review and test a saved interactive candidate

A candidate folder contains `readinglist.py` and `store.py`, with menu choices
1 to add, 2 to list, and 3 to quit. Open the exact files in the Reviewer and,
if it returns a clean pass, decide whether to run deterministic checks:

```sh
python3 -B -m examples.reading_list.qa_gate --agents /path/to/candidate
```

The execution prompt names the fingerprint of the snapshot being tested. On
approval, the runner uses a private copy, fresh data, and the macOS sandbox.
No inherited credentials and no fallback to unrestricted execution.

## Other exercises

- `python3 -B -m examples.reading_list.implementer_agent /path/to/candidate`
  inspects the menu-driven fixture. With `--edit`, it can change exactly one
  message in a new scratch copy, then hands off to Reviewer and the same QA
  approval. Its instructions are in `implementer_agent.md`.
- `python3 -B -m examples.reading_list.review_fixtures` checks the native
  artifact-reading Reviewer on two fixed examples, one of which is missing an
  import. Use `--runtime both` with the optional SDK installed to compare the
  same fixed candidates. Neither Reviewer runs either example.

## ASDLC pilot: evolve a verified baseline

This pilot separates an enduring [behavior spec](asdlc/spec.md) from a scoped
[search change](asdlc/PBI-001.md). It is an example, not a hardcoded crew or a
general repository importer.

1. Use the managed web lab with the baseline spec as the brief. In this
   example the contract is the two-file menu-driven Python CLI described in
   the spec. Use only the published `implementation/` from a passing run.
2. From the lab root, run the host-owned preparation command. It independently
   tests the baseline under the macOS sandbox, then prints its fingerprint and
   a complete second-run brief. Copy the `brief` value into the managed lab
   to get a second candidate. Keep the original baseline unchanged.

   ```sh
   python3 -B -m examples.reading_list.asdlc_pilot prepare /path/to/baseline
   ```

3. Verify the published second candidate. The same harness rechecks both
   snapshots, creates test data using the baseline, and checks title/author
   search, no matches, and read-only behavior on the actual candidate. It
   emits the source patch, updated spec, exact digests and requirement-level
   results only if the checks pass.

   ```sh
   python3 -B -m examples.reading_list.asdlc_pilot verify /path/to/baseline /path/to/candidate --base-sha <baseline_sha256>
   ```

The module reads only the two contract files and executes private snapshots
with synthetic data and no network. It does not change the inputs, publish to
GitHub, or execute candidate-supplied test instructions. The PM's
`spec_anchored_change` catalog entry is partial: the managed runner can reason
from supplied context, while this separate harness performs pilot validation.
