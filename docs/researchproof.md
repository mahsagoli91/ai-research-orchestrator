# ResearchProof

A small, local Python toolkit for tracking research claims, supporting artifacts, and review freshness. Intended for computational science, operations research, mathematical manuscripts, and human/AI-assisted review workflows.

**ResearchProof is not a proof checker, a statistical validator, or an AI review service.** It records decisions supplied by reviewers and detects whether those decisions still match the current claim and evidence. No data is sent to an external service. This is an early prototype (0.1.0), not a production security or compliance tool.

## Quick start

Requires Python 3.10 or later. There are no runtime dependencies. Install the combined toolkit first (or set PYTHONPATH=src for development):

```sh
python -m researchproof audit examples/researchproof/claims.json
```

The example starts unreviewed (exit code 1). Inspect `examples/researchproof/evidence/observations.csv` yourself: the synthetic values 3, 4, and 5 sum to 12. **Only after doing the review**, record your own decision with your own reviewer identifier:

```sh
python -m researchproof record examples/researchproof/claims.json C1 \
  --reviewer "your-reviewer-id" --kind human --decision pass \
  --note "Manually checked the sum of the three synthetic observations."
python -m researchproof audit examples/researchproof/claims.json --require-human
```

Change one observation in the CSV and run the audit again. It reports `stale` and returns exit code 1. Restore the original file to restore the prior matching review. For a separate project, create your own ledger instead of modifying the example. Optional installation: `python -m pip install .` (local build tooling may need to be installed first), then use `researchproof` in place of `python -m researchproof`.

## Ledger structure

Save `claims.json` at the project root. All evidence paths are relative to the ledger directory. Use explicit files (for example, a LaTeX proof, a source script, a dataset, a results table or a human review report). Each material dependency must be listed; transitive dependencies are not automatically discovered.

```json
{
  "schema": 1,
  "claims": [
    {
      "id": "T1",
      "statement": "The stated theorem holds under the listed assumptions.",
      "evidence": ["proofs/theorem1.tex", "code/check_cases.py"],
      "reviews": []
    }
  ]
}
```

`record` appends a timestamped review with SHA-256 fingerprints of the statement, evidence list and each evidence file. The `audit` command compares those fingerprints to the current files. It uses only matching reviews; among matching reviews, the latest recorded decision by the same reviewer identifier and kind supersedes older ones. An old review can become current again if exactly the same content is restored. Record a new review when assumptions change, even if that change was not captured by the listed evidence.

| Status | Meaning |
|---|---|
| `unreviewed` | No recorded review |
| `missing` | At least one evidence file is missing or not a regular file |
| `stale` | Previous decisions no longer match the claim/evidence |
| `failed` | A current reviewer recorded a failing decision |
| `inconclusive` | A current reviewer recorded an inconclusive decision, with no current failure |
| `human-review-required` | All current decisions pass but the optional human gate is unmet |
| `current-pass` | Current recorded decisions pass and the requested gate is met; not a guarantee of truth |

```sh
python -m researchproof audit claims.json --require-human --format json
```

Exit codes: 0 = every claim has a matching passing review under the chosen policy; 1 = one or more claims require attention; 2 = invalid input or I/O error. The machine-readable JSON includes current fingerprints, review notes and the count of stale reviews.

## GitHub CI integration

Run the same audit on every relevant manuscript or code change. Adapt the following command for your own repository (the included CI only runs software tests):

```yaml
- name: Audit research evidence
  run: python -m researchproof audit claims.json --require-human
```

If using GitHub Actions, install the toolkit from a trusted, pinned source before running the command. Do not upload sensitive ledgers or research data to public CI logs. Review failures can block merges using branch protections; configure those yourself.

## Limitations and privacy

- Reviewer identities and kinds are user-supplied labels, not authenticated signatures. Independent review is a human workflow, not enforced by this program.
- The ledger and its history are mutable. Use Git history, protected branches and independent review to manage integrity; SHA-256 alone does not authenticate a review or prevent tampering.
- Review inputs should be stable between inspection and recording. The tool does not run commands or reproduce experiments. Cooperating record commands take an exclusive sibling lock and reject a stale ledger snapshot. If a writer is interrupted, first confirm it has exited and inspect the ledger before removing the leftover `.<ledger-name>.researchproof-lock` file. External editors and evidence writers do not take this lock. Use a trusted local filesystem.
- Only explicit local files are supported. Use a regular ledger and portable evidence filenames. The reader rejects symlink evidence, Windows device or stream names, repeated references to the same evidence file and evidence referring to the ledger itself. Reviewer labels remain case-sensitive. Keep ledgers, review notes and evidence private whenever required.
- A matching review does not guarantee correctness, novelty, reproducibility, or publication readiness.

## Development

```sh
python -m unittest discover -s tests -v
```

See [CONTRIBUTING.md](../CONTRIBUTING.md) for contribution guidelines. See [ROADMAP.md](../ROADMAP.md) for planned features. The project is intended for release under the MIT license; see [LICENSE](../LICENSE). No usage, adoption, or endorsements are claimed.
