# Handoff: synthetic Monte Carlo experiment (example)

Synthetic example. The agents named below are roles in a demonstration, not real
collaborators, and the numbers are simulated.

## Producer -> reviewer

**Task:** estimate `pi/4` with a quarter-disc Monte Carlo, leave enough behind that a
stranger can reproduce and challenge the result.

**Starting state:** empty. This example does not touch `src/`.

**What the producer did**

1. Fixed the parameters - `seed=7`, `draws=4000`, `x,y ~ U[0,1)`, inside when
   `x*x + y*y <= 1` - and wrote them, with the exact command, into `manifest.json`.
2. Ran `python examples/synthetic_experiment/run_experiment.py` and committed
   `evidence/draws.csv` (4000 rows) and `evidence/summary.json`.
3. Wrote two claims in `claims.json`: the estimate and its distance from the true
   `pi/4` (C1), and the agreement between the CSV flags and the summary counts (C2).

**Commands actually run**

```console
$ python examples/synthetic_experiment/run_experiment.py      # 3148/4000; pi/4 = 0.787000
$ python -m unittest discover -s tests -v                     # see the PR for the result
```

**Known limits**

- `0.787` is one sample, 0.0016 above the true `0.785398` and well inside one
  standard error (0.006491). It is not evidence of anything except reproducibility.
- The draw coordinates are rounded to six decimals in the CSV, while the `inside`
  flag is computed from the unrounded values. For these 4000 rows the rounded
  coordinates give the same flag every time; a row hugging the boundary could in
  principle disagree, which is why C2 is a claim about *these* rows, not about the
  method.

## Independent review

**Reviewer:** `handoff-reviewer` (AI), recorded with `researchproof record --kind ai`.

- C1: re-read `evidence/draws.csv`, recounted the flags (3148), recomputed
  `3148/4000` and the standard error. Decision: pass.
- C2: counted `inside_quarter_disc == 1` in the CSV and recomputed `x*x + y*y` for
  all 4000 rows from the rounded coordinates - 0 disagreements. Decision: pass.

The second review, `example-approver` (`--kind human`), is **simulated** and its note
says so; it exists to exercise `--require-human` in the example. A real deployment
records that decision against its own approved reviewer.

## Next action

Change one byte in `evidence/draws.csv` and re-run the audit: both claims flip to
`stale` and the command exits `1`. That is the property this example exists to show.
