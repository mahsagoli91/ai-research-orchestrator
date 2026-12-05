# Independent technical and release audit

**Decision for the reviewed code: hold PR #5 and publication.** Its publishing workflow used an affected PyPA action. A separate audit branch addresses this and twelve other findings. The revised candidate still needs maintainer review, complete hosted CI and a disposable live synchronization exercise.

The baseline is public PR #5 at `3fc936426c43a02c3be5c49ce7d8b619a305a42f`. Fetched main was `995cb355ad66a4442df3521c50b3cca8a98e02f8`. The checkout began clean. Branch `audit/v0.2-release-review` starts at the PR head. The first round of implementation and regression tests is at `7d63402576d8fb68a4a54190935748154a9eb9c2`. Subsequent audit documentation belongs to the same branch. The original prompt is the supplied attachment, revision 1, SHA-256 `ef7523a8c7ff1cc2ad1a4bd96b8386ac2e31c927c441646f992c64dcb9620303`. Codex performed the source review and implemented the proposed corrections. Human acceptance remains open.

## What failed and why it matters

See the [findings register](FINDINGS_REGISTER.md) for original line references, regression names, severity and disposition. The following observations describe the expected behavior, actual evidence, practical effect and limits of each correction.

### Critical

**A01.** A publisher should run with a supported trust bundle. Comparing the pinned commit with its official upstream tag identified v1.13.0. PyPA lists that version in its affected range for a revoked CA in a trust chain used by its publishing stack. The proposed pin resolves to the patched v1.14.3 commit. This is an affected dependency in an OIDC-enabled job. There is no evidence of a compromised upload. The job itself has never been exercised by this audit. [Upstream advisory](https://github.com/pypa/gh-action-pypi-publish/security/advisories/GHSA-5xjx-3w67-w9x9)

### High

**A02.** Source configuration, a successful metadata check and a printed version allowed the workflow to proceed without comparing each distribution's internal identity to the selected release. The publish job consumed a named artifact without independently checking the selected package bytes against the ones entering tests. Inspection established these missing controls. A local run of the new workflow steps accepted the expected wheel and sdist. Adding a harmless third file made both inventory validation and the publish checksum check fail. The build job remains trusted. An administrator or compromised build runner is outside this check.

**A04.** Two callers loaded one valid ledger. The first recorded a failing decision. Recording a pass from the older snapshot removed the failure and left only the pass. Atomic replacement protected the JSON file from partial writes while permitting the lost update. The new writer lock plus a snapshot comparison preserves the first review. A failed disk replacement now leaves caller memory and disk in agreement. A reviewer must reload and reconsider a changed ledger. External editors, abrupt process exit with a lock present and evidence edited outside the lock remain operational considerations.

**A13. Workspace ignore rules and tracked state.** At PR #6 head `f5f095f100ef13a1890d519086897895b62d4134`, initialization in a new Git repository accepted an empty `.research/.gitignore`. Git listed the new database as untracked and accepted an ordinary `git add` of it. A second initialization returned success without mentioning the indexed database. This confirms an accidental-disclosure path using synthetic data. No disclosure of actual research data was observed.

The correction installs the workspace catch-all before opening SQLite, including on reinitialization. Existing rule bytes are preserved. A later allow rule for a payload requires a final protective rule. A local index query warns about tracked payloads without exposing their names. The database, other workspace files, index entries and history remain under the user's control. The scope is the containing worktree's default index. Forced adds, historical commits and subsequent manual rule changes remain outside this check.

### Medium

**A03.** A tag could resolve to a different version-compatible main ancestor than the commit the owner reviewed. Ancestry checks the branch relationship. The revised workflow also compares an independently supplied 40-character SHA against the peeled tag. Local verification using the existing v0.1.0 tag succeeded with its real SHA and refused a mismatch. Whoever approves the environment must still verify where the supplied SHA came from.

**A05.** In the original control flow, a planned membership addition could also overwrite a status supplied by board automation, even if the newly observed value was a valid mapped option. A synthetic default of `waiting` for a `ready` task now survives the first apply. A second preview displays the actual value and proposes the change. The earlier issue creation and membership addition persist. The change also makes the field assignment visible in the original preview.

**A06.** An incomplete synthetic issue row passed the original inventory reader. It supplied neither identifier and could therefore appear unrelated. The existing-issue path re-read the numbered issue without rediscovering duplicate markers. A successful PATCH response body was discarded. The revised code checks critical inventory fields and pagination types, rediscovery, through-transport result identity/status and explicit repository visibility. Missing or conflicting visibility now stops export, including enterprise-internal visibility. These checks reduce ambiguity over the specific object inspected. GitHub reads and writes remain separate requests.

**A07.** The baseline CLI read its allowlist and mapping once. An edit to that file during a multi-step apply could neither revoke nor change the old in-memory decision. The revised CLI compares the validated file with the approved snapshot during rechecks. The changed-configuration fixture stopped without a write. A subsequent edit can still race the network call.

**A08.** The baseline reserved the final database path before installing the schema and created its ignore file afterwards. A reserved empty file prevented retry, and repeating init after losing the ignore file left it missing. In a four-initializer synthetic fixture exactly one initializer now installs the schema and the other callers reuse it. A version-42 database and its rows survived refusal. A nonempty, partially initialized legacy database requires inspection and backup before recovery. The later A13 follow-up covers incomplete custom ignore rules.

**A09.** Check two names for the same regular evidence file in one claim. The original ledger passed validation because only the strings were compared. The revised reader rejects the duplicate physical identity and the ledger's own identity. Portable filename checks now reject ambiguous Windows device, stream and trailing-dot/space syntax on every platform. Schema-1 fingerprints and reviewer keys are unchanged. A hard link outside the tree with only one in-tree name cannot be attributed to an origin by inspecting its path.

**A10.** An empty synthetic SQLite journal produced no finding outside the workspace directory. A synthetic token-shaped filename could pass unnoticed, and a content finding could expose that name in output. Matching paths now yield a redacted location and rule. Several common SQLite sidecars are also ignored by Git. Encodings, arbitrary identifiers, unknown secrets and Git overrides remain outside these heuristics.

**A12.** The revision-2 follow-up began at PR #6 head `72bbb05a1a84198704bab2c30794cc0fa6d2db24`. The original adapter proposed a duplicate when both editable identifiers disappeared. The revised adapter binds a repository ID and alias to a verified issue number and node ID. Once bound, changing either text identifier produces a conflict at the original issue number. An unknown alias in a legacy workspace needs either approved canonical adoption, explicit identification of the original issue, or an operator's confirmation of absence.

The workspace commits a pending creation attempt before POST. A lost response, process interruption or failure to persist the returned identity leaves that attempt visible to the next session. Each confirmed retry has a new locally generated attempt ID bound to its preview digest. A subprocess test exercised lock contention and abrupt exit. A separate two-workspace experiment interleaved two authorized clients between the final inventory read and creation: both created an issue. This establishes the residual cross-workspace race under the documented API contract. A12 is corrected for cooperating writers in one authoritative workspace. Independent review and live verification are outstanding. [Operating and recovery instructions](../github-sync.md)

### Low

**A11.** A report horizon larger than the datetime range raised an uncaught overflow on an ordinary task. The new CLI subprocess fixture gets exit 2 and an actionable diagnostic. Negative horizons continue to be rejected. Ordinary deadline and stale calculations retain their original boundary comparisons.

## Workflow and evidence checks

| Area | Evidence and interpretation |
|---|---|
| State and transactions | Read all store methods and SQL. Values are parameterized, foreign keys enabled, and state plus events share a transaction. A deliberate exception after updating a row rolled back the change. Readers also acquire an immediate transaction, which serializes access and can delay reports on a busy workspace. |
| Specification and handoff | IDs are bounded and parameterized. UTF-8 prompts are decoded from bytes. Revision changes clear active handoff/owner pointers and preserve history. Waiting needs a blocker, review requires a declared clean tree, and only the running owner label can hand off. The program cannot inspect an actual manuscript, checkout or session. |
| Review and approval | Tests exercise multiple implementing agents, stale handoffs, conflicting current decisions, supersession, premature approval and reopening. All implementing handoff labels within a revision are excluded from reviewing it after trim/casefold. An alias can impersonate another person. No code path found in normal CLI use approved a task without a current pass. |
| Calendar | UTC-aware timestamps, past and upcoming deadlines, waiting-only follow-ups, stale cutoffs and exclusion of approved work were reviewed. A due date is a timestamp, not a scheduled notification. |
| ResearchProof | SHA-256 covers claim ID, exact statement, sorted evidence names, and each file's contents. Missing evidence blocks passing. Fail takes priority, then inconclusive, then optional human-pass gate. Per-kind/per-label ledger order governs supersession. Changing back to identical evidence restores old matching reviews. Case variants are distinct. |
| Evidence boundaries | Schema-1 ledgers written by the published v0.1.0 tool were read and extended by the candidate and read back by v0.1.0. Evidence hashing streams blocks. Ledger JSON and local prompts have no size quota. Special evidence files are classified as missing. Independent human interpretation, transitive dependencies, concurrent evidence edits and hostile filesystems remain outside the fingerprint guarantee. |

## Researcher and maintainer experience

The README demo recovers a waiting task under a second implementing label, asks for separate review and approval, then exposes retained history. Local CLI JSON is usable across model providers without sending a prompt to one. Documentation now names the development branch and explains where the synthetic examples ship. Opaque board entries support workload counts and stage tracking. A collaborator needs an authorized local mapping to identify the research question. A separately reviewed optional sanitized label could help collaborator navigation, with an exact preview and migration plan before changing the export contract.

The store, proof ledger and network adapter have separate responsibilities and no runtime dependency on a model or hosted service. The long synchronization routine and dictionaries shared between plan and apply make preconditions difficult to inspect. Longer-term candidates are a versioned plan representation, durable recovery identities and a schema-compatibility CI check. Contribution and security policies request synthetic examples and a private reporting channel. Maintainers should verify the rights described in NOTICE and nominate a reachable private reporting contact. No external adoption, security certification or legal provenance verification was established.

## Evidence and disposition

[Tests](TEST_REPORT.md) · [REST and GraphQL verification](GITHUB_API_COMPATIBILITY.md) · [Security and privacy](SECURITY_AND_PRIVACY_REPORT.md) · [Packaging and publishing](PACKAGING_AND_RELEASE_REPORT.md) · [Live test procedure](LIVE_INTEGRATION_TEST_PLAN.md) · [Changes](CHANGELOG_AUDIT.md) · [Open gates](BLOCKERS.md) · [Release decision](RELEASE_READINESS.md)
