# Release verification — 0.1.0

Local verification on Linux, Python 3.13.5:

- 48 unittest cases passed from source and from a clean virtual environment installed from the built wheel: 33 orchestration/privacy tests and 15 original ResearchProof tests.
- Built a pure-Python wheel using setuptools; installed it in a clean environment with no runtime dependency downloads. The `research` entry point returned `0.1.0`.
- End-to-end synthetic demo passed: task creation, prompt saving, interrupted-agent handoff, session recovery, rejection of premature approval, review and approval, and invalidation of evidence review after file change.
- Source staging screened for configured privacy patterns and selected private identifiers. No actual research workspace or private repository history was copied.

The source was published on GitHub. Hosted CI for Linux, macOS and Windows on Python 3.10 and 3.12 can be checked in the [Actions tab](https://github.com/mahsagoli91/ai-research-orchestrator/actions). Consult the run for the exact commit being released rather than treating these historical local results as current CI status. The local checks are not an independent security audit, a mathematical proof audit, or a guarantee of correctness. The owner’s December 4, 2026 terminal log confirms that v0.1.0 wheel and sdist passed Twine checks, were uploaded to PyPI, and v0.1.0 was installed from PyPI in a fresh virtual environment. The same log confirms 69/69 tests and the synthetic demo passed on the pre-audit v0.2 development branch. These historical results do not attest to the post-audit revision. See [audit and release gates](docs/audit-v0.2.md).
