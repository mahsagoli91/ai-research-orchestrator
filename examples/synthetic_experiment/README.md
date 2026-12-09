# Synthetic Monte Carlo experiment

A tiny, self-contained example of the whole ResearchProof loop: a seeded experiment
writes an artefact, a ledger states what that artefact shows, a second party reviews
it, and the review stops counting if the artefact changes.

**Everything here is synthetic.** The numbers come from `random.Random(7)`, not from
measurement. Do not cite `0.787` as an empirical result - it is a demonstration
that the ledger mechanics work, and the estimate is only an estimate of `pi/4`.

## Files

| File | What it is |
| --- | --- |
| `run_experiment.py` | Standard-library-only script: 4000 seeded draws in the unit square, counting how many land inside the quarter disc. |
| `manifest.json` | The parameters and the exact command. No timestamp and no interpreter version, so it is a function of the inputs alone. |
| `evidence/draws.csv` | One row per draw: `index,x,y,inside_quarter_disc`, coordinates at six decimals. |
| `evidence/summary.json` | Derived statistics at six decimals. |
| `claims.json` | Schema-1 ledger with two claims and four recorded reviews. |
| `HANDOFF.md` | The producer-to-reviewer handoff and the independent review record. |

## Reproduce it

```console
$ python examples/synthetic_experiment/run_experiment.py
python 3.12.3 on linux; synthetic run, 0.011s
3148/4000 draws inside the quarter disc -> pi/4 = 0.787000
Next: researchproof audit examples/synthetic_experiment/claims.json --require-human

$ researchproof audit examples/synthetic_experiment/claims.json --require-human
current-pass            C1: Over the 4000 seeded draws ...
current-pass            C2: evidence/draws.csv and evidence/summary.json agree: ...
Current-pass means a recorded passing review matches the current files, not that a claim is proven.
```

`audit` exits `0` only when every claim is `current-pass`; a claim whose evidence
bytes no longer match its reviews is reported `stale` and the command exits `1`.

## Why the artefacts are byte-stable

The ledger's reviews store a hash of the claim and of each evidence file, so any
change in the bytes - a trailing newline, a reordered column, a different Python
version's float repr - turns `current-pass` into `stale`. To keep the committed
reviews valid, `run_experiment.py`:

- seeds an explicit `random.Random(seed)` instead of the module-level RNG;
- rounds every written float to six decimals;
- writes with `\n` line endings and no trace of the run's wall-clock time;
- prints the interpreter version and elapsed time to **stdout** rather than writing
  them into `manifest.json`.

`tests/test_synthetic_experiment.py` re-runs the script and asserts the output is
byte-identical to the committed files, which is what keeps the reviews current.

## What this proves, and what it does not

`current-pass` means "a review with a passing decision matches these exact bytes".
It does not mean the claim is true: the arithmetic in these claims was re-derived
by hand and by `tests/test_synthetic_experiment.py`, and the two reviews in
`claims.json` include one labelled **simulated** human approval. Replace that with
a real reviewer's `researchproof record --kind human` before treating
`--require-human` as meaningful in your own work.
