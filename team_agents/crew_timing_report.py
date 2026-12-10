"""Read a local Crew Metrics database and summarize routing observations."""
import argparse
import json
from pathlib import Path
import sqlite3

from .crew_metrics import CrewMetrics


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--metrics", type=Path, required=True)
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--groups", type=int, default=25)
    args = parser.parse_args(argv)
    try:
        result = CrewMetrics(args.metrics).timing_report(days=args.days, groups=args.groups)
    except ValueError as exc:
        parser.error(str(exc))
    except (OSError, sqlite3.Error):
        parser.error("Could not read the local Crew Metrics database.")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
