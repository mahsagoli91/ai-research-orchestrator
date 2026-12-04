# v0.2 maintainer audit and release gates

Scope: public repository only; v0.2 development head db6912b and released main 995cb35. This is an AI-assisted source review, not an independent penetration test or assurance certification. Existing tests were run by the owner on a Mac (69 passed, synthetic demo passed); GitHub branch push CI reported success before these changes. Final revision results must be checked separately.

## Findings and changes

- Packaging: deprecated TOML license table, outdated README and incomplete source distribution. Use SPDX MIT expression with setuptools >=77; retain license and notice; include synthetic examples, documentation and tests in sdist. Preserve release PR metadata and security/pilot documentation.
- Release process: manual upload used an account-wide credential. Add manually dispatched, tag-validated, environment-gated OIDC publishing, isolated from build jobs and PR CI. Pin action revisions. The package owner's settings must be configured separately.
- Sync data minimization: the previous implementation called full status(), which reads handoff fields and review decisions unnecessarily. Export now queries only ID and status.
- Sync races: recheck local status and repository identity/visibility before each task and project phase; recheck new item and reject unmapped status set by board automation. Recheck item before setting its field. No transaction spans remote APIs. Use one writer per destination.
- Credential screening: detect PyPI tokens and .pypirc, and flag .env.* directories; ignore .pypirc in Git. Reject malformed token strings without echoing them.
- Core store: transactions, prompt revision and review gates retained. Labels are not authenticated; local storage is not encrypted, and user-controlled database access defeats workflow restrictions. No changes to approval semantics.
- ResearchProof: review fingerprints detect changed claim/evidence, but evidence changes between actual review and recording can still be misrepresented; concurrent writers are not supported. No mathematical correctness or reviewer authenticity assurance. Ledger review labels are case-sensitive; no migration in this revision.

## Required before release

- [ ] Final PR CI matrix and packaging job pass.
- [ ] Independent human or separately tasked reviewer checks code, provenance, API schema, permissions, and pinned third-party actions.
- [ ] Live synthetic Issues and ProjectV2 test in separately authorized disposable destinations; verify dry run, apply, re-plan, manual conflict and failure recovery.
- [ ] Owner configures pypi environment and Trusted Publisher; review deployment protection settings.
- [ ] Review release artifacts for secrets and distribution content. Approve merge and create reviewed version tag.
- [ ] Verify published version and install in clean environment.

Residual limitations: no two-way synchronization, no encrypted/authenticated ledger, no transactional remote writes, no guarantee against hostile local processes, no proof automation, and no production integration test. Do not use private research workspaces for live tests until the owner separately authorizes that use.
