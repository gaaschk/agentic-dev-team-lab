"""Compare verified Dev Team calls with local Smart Router upstream timing."""
import argparse
from collections import Counter
import json
import math
from pathlib import Path
import re
import stat


MAX_BYTES = 8 * 1024 * 1024
MAX_LINE = 8192
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
PROVIDER = r"openrouter|ollama|bedrock"
MODEL = r"[A-Za-z0-9][A-Za-z0-9._:/@+~-]{0,199}"
CREW_LINE = re.compile(
    rf"response received after ([0-9]{{1,6}}\.[0-9])s \(request ID: ({UUID}); "
    rf"requested model: {MODEL}; last upstream provider: ({PROVIDER}); "
    rf"model: ({MODEL}); status: (200)(?:; crew dispatch queue: ([0-9]{{1,6}}\.[0-9]{{3}})s)?\)\.$"
)
TRACE_PREFIX = "[request_trace] "


def recent_lines(path, cap=MAX_BYTES):
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("Timing inputs must be regular local files.")
    with path.open("rb") as stream:
        size = stream.seek(0, 2)
        offset = max(0, size - cap)
        stream.seek(offset)
        raw = stream.read(cap)
    if offset:
        raw = raw.partition(b"\n")[2]
    for line in raw.splitlines():
        if len(line) <= MAX_LINE:
            yield line.decode("utf-8", errors="replace")


def percentiles(samples):
    if not samples:
        return None
    ordered = sorted(samples)
    return {name: ordered[math.ceil(len(samples) * quantile) - 1]
            for name, quantile in (("p50_ms", .5), ("p95_ms", .95))}


def report(crew_lines, router_lines):
    expected = {}
    occurrences = Counter()
    for line in crew_lines:
        if match := CREW_LINE.search(line):
            wall, request, provider, model, status, queue = match.groups()
            occurrences[request] += 1
            expected[request] = ((provider, model, int(status)), round(float(wall) * 1000),
                                 round(float(queue) * 1000) if queue else None)
    seen = Counter()
    timing = {}
    for line in router_lines:
        _, marker, body = line.partition(TRACE_PREFIX)
        if not marker:
            continue
        try:
            trace = json.loads(body)
        except (ValueError, RecursionError):
            continue
        if not isinstance(trace, dict) or trace.get("event") != "upstream_response":
            continue
        request = trace.get("request_id")
        if not isinstance(request, str) or request not in expected:
            continue
        signature = (trace.get("provider"), trace.get("model"), trace.get("status"))
        if signature != expected[request][0]:
            continue
        seen[request] += 1
        elapsed, attempt = trace.get("elapsed_ms"), trace.get("attempt_ms")
        if type(elapsed) is int and type(attempt) is int and 0 <= attempt <= elapsed <= 86_400_000:
            timing[request] = (elapsed, attempt)
    rows = [(timing[key][0], timing[key][1], wall, queue)
            for key, (_, wall, queue) in expected.items()
            if occurrences[key] == seen[key] == 1 and key in timing]
    return {
        "verified_crew_requests": len(expected),
        "matched_unambiguous_requests": len(rows),
        "unmatched_or_ambiguous_requests": len(expected) - len(rows),
        "crew_wall_rounded": percentiles([wall for _, _, wall, _ in rows]),
        "crew_dispatch_queue": percentiles([queue for _, _, _, queue in rows if queue is not None]),
        "router_elapsed_through_upstream_response": percentiles([elapsed for elapsed, _, _, _ in rows]),
        "last_upstream_attempt_transport": percentiles([attempt for _, attempt, _, _ in rows]),
        "router_elapsed_minus_last_attempt": percentiles([elapsed - attempt for elapsed, attempt, _, _ in rows]),
        "interpretation": ("Upstream transport is not pure model inference. The paired remainder can include "
                           "earlier attempts, routing, or other overhead. Only matched successful calls are included."),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--crew-log", type=Path, required=True)
    parser.add_argument("--router-log", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = report(recent_lines(args.crew_log), recent_lines(args.router_log))
    except (OSError, ValueError):
        parser.error("Could not read the two local timing logs.")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
