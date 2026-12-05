# Release readiness

**CONDITIONAL APPROVAL — SPECIFIED GATES REMAIN**

This recommendation applies to the corrected audit candidate. PR #5 at 3fc9364 is not ready to merge as submitted. v0.2 is not ready to publish today.

| Gate | Evidence | Disposition |
|---|---|---|
| Local workflow and evidence integrity | 122 tests and demo on macOS/Python 3.10 and 3.12. Reviewed legacy schema-1 fixtures. | Local gate passed. Reviewers must still examine the changes to evidence identity, concurrency and approvals. |
| Issue association (A12) | Durable issue binding, pending intent and same-workspace exclusion passed synthetic crash and contention tests. A separate-workspace race produced two issues. | Corrected within one authoritative workspace. Require independent review of recovery and a disposable live exercise. |
| Wheel and sdist | Isolated builds, strict metadata validation, installed-only tests, rebuilt wheel payload match and v0.1.0 public-index installation | Local packaging gate passed. Inspect the actual release artifact at the intended tag. |
| API contract | Five REST operations checked, four GraphQL documents validated against published SDL | Static compatibility established. Real authorization, visibility, defaults and recovery need a disposable live run. |
| CI | All seven jobs passed on the predecessor `f5f095f` in both push and PR runs. See the current PR checks for revision 3. | Obtain a complete matrix for the exact integrated commit. |
| Workspace Git privacy (A13) | Temporary repository tests cover ordinary staging, rule precedence, committed and staged payloads, and preservation of index and workspace data. | Corrected for initialization. Operators must review previously tracked files and any published history. |
| Publishing | Patched action pin, checked upstream SHAs, linted workflows, local tag and artifact guard tests | Verify PyPI registration and protected environment settings. Successful OIDC publication remains unobserved. |
| Privacy | Public baseline Git history and source snapshots screened. Opaque alias/status export preserves local research text in the tested requests. | Owner must accept activity metadata exposure, unauthenticated labels, local storage assumptions and single-writer operation. |
| Independent approval | Audit changes are proposals. The author of the fixes has not signed off on behalf of the owner. | Independent review and explicit researcher/maintainer approval outstanding. |

Keep 0.2.0a1. After review, integrate the corrections into the development branch, rerun its checks, complete the [disposable live test](LIVE_INTEGRATION_TEST_PLAN.md) and inspect the final tagged build. Detailed operator actions appear in [BLOCKERS.md](BLOCKERS.md).
