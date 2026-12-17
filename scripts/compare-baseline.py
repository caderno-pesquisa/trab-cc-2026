#!/usr/bin/env python3
"""Compare one corrected scenario summary with one exact committed three-way summary."""

from __future__ import annotations

import csv
import pathlib
import sys


def main() -> int:
    if len(sys.argv) != 4:
        print("usage: compare-baseline.py NEW_SUMMARY OLD_SUMMARY OUTPUT_CSV", file=sys.stderr)
        return 2

    new_path, old_path, output_path = map(pathlib.Path, sys.argv[1:])
    # Never join different workloads just because vendor/metric names match.
    keys = ('API', 'DEST', 'QPS', 'CONS', 'DUR', 'PAYLOAD', 'METRIC', 'UNIT')
    with old_path.open(newline="", encoding="utf-8") as handle:
        prior_rows = list(csv.DictReader(handle))
    with new_path.open(newline="", encoding="utf-8") as handle:
        new = list(csv.DictReader(handle))
    if not prior_rows or not new or any(any(k not in row for k in keys) for row in prior_rows + new):
        raise SystemExit('Both inputs must record API, workload, units, vendor, and metric; legacy ambiguous summaries cannot be compared safely')
    old = {tuple(row[k] for k in keys): row for row in prior_rows}
    if len(old) != len(prior_rows) or len({tuple(r[k] for k in keys) for r in new}) != len(new):
        raise SystemExit('Duplicate scenario/metric rows')
    if not any(tuple(r[k] for k in keys) in old for r in new):
        raise SystemExit('No identical workload/metric pairs; refusing a cross-scenario comparison')

    fields = [
        "DEST",
        "METRIC",
        "OLD_MEDIAN",
        "NEW_MEDIAN",
        "DELTA",
        "DELTA_PCT",
        "OLD_CV_PCT",
        "NEW_CV_PCT",
        "BASELINE_FILE",
    ]
    output_path.parent.mkdir(parents=True, exist_ok=True)
    matches = 0
    with output_path.open("x", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for row in new:
            prior = old.get(tuple(row[k] for k in keys))
            if prior is None:
                continue
            old_median = float(prior["MEDIAN"])
            new_median = float(row["MEDIAN"])
            delta = new_median - old_median
            delta_pct = 100 * delta / old_median if old_median else float("nan")
            writer.writerow(
                {
                    "DEST": row["DEST"],
                    "METRIC": row["METRIC"],
                    "OLD_MEDIAN": f"{old_median:.6f}",
                    "NEW_MEDIAN": f"{new_median:.6f}",
                    "DELTA": f"{delta:.6f}",
                    "DELTA_PCT": f"{delta_pct:.3f}",
                    "OLD_CV_PCT": prior["CV%"],
                    "NEW_CV_PCT": row["CV%"],
                    "BASELINE_FILE": old_path,
                }
            )
            matches += 1

    if matches == 0:
        print("No matching destination/metric rows", file=sys.stderr)
        return 1
    print(f"Wrote {matches} baseline comparisons to {output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
