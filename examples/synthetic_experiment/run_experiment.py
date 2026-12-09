"""Synthetic, seeded Monte Carlo estimate of pi/4 (standard library only).

This run is entirely synthetic: every draw comes from ``random.Random(seed)`` and no
data set is read. It exists to show the smallest complete ResearchProof loop - a
parameter manifest, a committed artefact, and a claim ledger that can be audited
later by somebody who does not trust the producer.

Writes, relative to ``--out`` (default: this directory):

``manifest.json``
    the parameters and the exact command, with no timestamps and no interpreter
    version, so the file is a function of the inputs alone.
``evidence/draws.csv``
    one row per draw, coordinates rounded to six decimals.
``evidence/summary.json``
    the derived statistics, also rounded to six decimals.

The outputs are byte-deterministic for a given ``--seed`` and ``--draws``. The
interpreter version and elapsed time are printed to stdout rather than written, so
the audited bytes do not move between machines or Python patch releases.
"""
from __future__ import annotations

import argparse
import csv
import json
import random
import sys
import time
from pathlib import Path

DRAWS = 4000
SEED = 7
ALGORITHM = "quarter-disc Monte Carlo: draw x,y in [0,1); inside if x*x+y*y <= 1"
COMMAND = "python examples/synthetic_experiment/run_experiment.py --draws 4000 --seed 7"


def run(draws: int, seed: int) -> tuple[list[tuple[int, float, float, int]], dict]:
    """Return the rounded draw rows and the summary for these parameters."""
    if draws < 1:
        raise ValueError("--draws must be a positive integer")
    rng = random.Random(seed)
    rows = []
    inside = 0
    for index in range(draws):
        x = round(rng.random(), 6)
        y = round(rng.random(), 6)
        hit = 1 if x * x + y * y <= 1 else 0
        inside += hit
        rows.append((index, x, y, hit))
    estimate = round(inside / draws, 6)
    summary = {
        "draws": draws,
        "seed": seed,
        "inside_quarter_disc": inside,
        "estimate_pi_over_4": estimate,
        "estimate_pi": round(estimate * 4, 6),
        # Standard error of a binomial proportion, with p = pi/4.
        "standard_error": round((0.7853981633974483 * (1 - 0.7853981633974483) / draws) ** 0.5, 6),
        "absolute_error_to_pi_over_4": round(abs(estimate - 0.7853981633974483), 6),
    }
    return rows, summary


def write(out: Path, rows, summary, draws: int, seed: int) -> None:
    evidence = out / "evidence"
    evidence.mkdir(parents=True, exist_ok=True)
    manifest = {
        "experiment": "synthetic-monte-carlo-pi",
        "synthetic": True,
        "algorithm": ALGORITHM,
        "seed": seed,
        "draws": draws,
        "command": COMMAND,
        "requires": "Python >= 3.10, standard library only",
        "outputs": ["evidence/draws.csv", "evidence/summary.json"],
    }
    (out / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
    )
    with (evidence / "draws.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(["index", "x", "y", "inside_quarter_disc"])
        for row in rows:
            writer.writerow([row[0], f"{row[1]:.6f}", f"{row[2]:.6f}", row[3]])
    (evidence / "summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Synthetic seeded Monte Carlo experiment.")
    parser.add_argument("--draws", type=int, default=DRAWS)
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--out", type=Path, default=Path(__file__).resolve().parent)
    args = parser.parse_args(argv)
    started = time.perf_counter()
    try:
        rows, summary = run(args.draws, args.seed)
    except ValueError as error:
        print(f"run_experiment: {error}", file=sys.stderr)
        return 2
    write(args.out, rows, summary, args.draws, args.seed)
    elapsed = time.perf_counter() - started
    inside = summary["inside_quarter_disc"]
    print(f"python {sys.version.split()[0]} on {sys.platform}; synthetic run, {elapsed:.3f}s")
    print(f"{inside}/{args.draws} draws inside the quarter disc -> pi/4 = {summary['estimate_pi_over_4']:.6f}")
    print("Next: researchproof audit examples/synthetic_experiment/claims.json --require-human")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
