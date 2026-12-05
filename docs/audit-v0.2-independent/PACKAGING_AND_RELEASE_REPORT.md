# Packaging and publishing

The 0.2.0a1 wheel and source distribution build, pass strict Twine checks and support a clean installed-package test. Retain the alpha version until the integration and release gates close. A public-index install of 0.1.0 also succeeded. No upload or release dispatch was part of the audit.

## Distribution evidence

| Check | Observed result |
|---|---|
| Isolated build | `python -m build` built a source archive, then the pure-Python wheel from that archive. Fresh backend environment with setuptools >=77. No license deprecation or build warning appeared in the captured log. |
| Wheel | 16 regular archive members in the original audit candidate. Two import packages, two console entry points, LICENSE and NOTICE plus distribution metadata. No tests, examples, Git history, sqlite state or external runtime requirement. |
| Metadata | Metadata-Version 2.4, Name ai-research-orchestrator, Version 0.2.0a1, Requires-Python >=3.10, License-Expression MIT, License-File LICENSE and NOTICE.md. The bundled ResearchProof module retains its original 0.1.0 version marker. |
| Source archive | MANIFEST includes public Markdown documentation, templates, examples, evidence CSV, tests, license, notice and agent protocol. Source checkout or sdist supplies the demo files. GitHub workflow files are repository tooling. |
| Strict validation | Twine 7.0.0 passed both files. A separate pip wheel build using the sdist produced a wheel with the same member names and uncompressed member contents. This compares payloads, not byte-for-byte archive reproducibility. |
| Fresh environment | Installed only the wheel using --no-index, moved to a temporary consumer directory without src, cleared PYTHONPATH and used isolated Python mode. Both import paths resolved inside the virtual environment. Full suite, both entry points and synthetic demo succeeded. |
| Released version | pip --isolated using the public PyPI simple index installed exactly 0.1.0 in a separate empty venv. The CLI reported 0.1.0. A synthetic schema-1 workspace and proof ledger remained usable by the candidate. |

The MIT license and provenance notice ship with the wheel. NOTICE attributes the bundled module and identifies the examples as synthetic and development as AI-assisted. Institutional rights and the history behind those statements still require owner verification. The build-system requirement and build/twine tooling permit future versions. There is no claim of a fully hermetic build. [PyPA license metadata](https://packaging.python.org/en/latest/specifications/license-expression/) · [Released distribution](https://pypi.org/project/ai-research-orchestrator/0.1.0/)

## Workflow verification

Checked workflow syntax using actionlint 1.7.12. Independently resolved each action's named upstream Git tag with `git ls-remote`, including peeled annotated tags. Checked the public advisory list of each of these repositories on 2026-12-04.

| Action | Upstream tag | Commit |
|---|---|---|
| actions/checkout | v4.2.2 | 11bd71901bbe5b1630ceea73d27597364c9af683 |
| actions/setup-python | v5.6.0 | a26af69be951a213d495a4c3e4e4022e16d87065 |
| actions/upload-artifact | v4.6.2 | ea165f8d65b6e75b540449e92b4886f43607fa02 |
| actions/download-artifact | v4.3.0 | d3f86a106a0bac45b974a628896c90dbdf5c8093 |
| pypa/gh-action-pypi-publish, original | v1.13.0 | ed0c53931b1dc9bd32cbe73a98c7f6766f8a527e |
| pypa/gh-action-pypi-publish, candidate | v1.14.3 | 7245906fb61fa33a13554f9d5fb856fe61758086 |

All original pins resolved to the claimed releases. The original PyPA publish pin is within an upstream critical advisory range. The proposed revision is the patched signed release. The public download-artifact advisory listed versions below 4.1.3 as affected, outside the pinned 4.3.0. This assessment covers the advisories checked and commit identities, not every transitive component. [PyPA advisory](https://github.com/pypa/gh-action-pypi-publish/security/advisories/GHSA-5xjx-3w67-w9x9) · [Patched release](https://github.com/pypa/gh-action-pypi-publish/releases/tag/v1.14.3) · [Download action advisory](https://github.com/actions/download-artifact/security/advisories/GHSA-cxww-7g56-2vh6)

The tests workflow runs on push and pull_request with repository contents read and checkout credential persistence disabled. The publishing workflow accepts only manual dispatch. Both jobs also check the owner/repository and refs/heads/main. Inputs enter the shell through environment variables. The tag must match the version grammar, exist, peel to the independently supplied commit and be an ancestor of the checked-out main revision. A local throwaway checkout accepted the existing v0.1.0 commit and rejected a different SHA. These guards apply to the reviewed workflow file. Protection against someone replacing the workflow on another ref depends on the environment's deployment rules and account governance.

The build job reads repository contents. It compares source and archive metadata and installed CLI version with the tag, tests the installed distribution and uploads exactly the two expected files. The new checksum binds their names and bytes before the test phase. The publish job lacks checkout and build steps. It verifies the downloaded files against the build job's output before invoking the action. Local execution of the extracted workflow steps accepted the genuine files and rejected an added third file. A compromised build job can still produce consistent files and hashes. Publication concurrency serializes runs. PyPI file immutability prevents replacing an existing upload, and a failed upload can leave one file visible. Inspect the index and compare digests before any maintainer-directed recovery. [Workflow dispatch](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#workflow_dispatch) · [Artifact transfer](https://docs.github.com/en/actions/concepts/workflows-and-actions/workflow-artifacts) · [PyPI file reuse](https://pypi.org/help/#file-name-reuse)

Only the `pypi` environment job requests id-token: write. The expected publisher tuple is owner `mahsagoli91`, repository `ai-research-orchestrator`, workflow `publish.yml`, environment `pypi`. Registration was reported by the maintainer. Environment branch restrictions, allowed reviewers, bypass policy, tag protections and the registration itself were not inspected. There is no observed successful OIDC exchange or upload for this workflow. Before first use the owner should compare these settings and the build artifact with the reviewed release. A successful first authorized publish is a post-deployment observation. [PyPI Trusted Publishing](https://docs.pypi.org/trusted-publishers/using-a-publisher/) · [PyPA workflow guide](https://packaging.python.org/en/latest/guides/publishing-package-distribution-releases-using-github-actions-ci-cd-workflows/)


## A12 follow-up distribution

The isolated build at implementation commit `a502e7c205a91ae0bb1707df98e6ce789d194bcd` produced a 17-file wheel and a 59-file source distribution for 0.2.0a1. Both passed `twine check --strict`. The wheel included `research_orchestrator/github_state.py`. In a fresh environment outside the checkout, both packages resolved to installed paths, all 113 tests and the synthetic demo passed, and the installed CLI exposed `github reconcile`. The source archive included all ten audit reports and the regression tests. An independent wheel build from that sdist produced identical uncompressed member contents. [Reproduction commands](TEST_REPORT.md) · [Final-head CI](https://github.com/mahsagoli91/ai-research-orchestrator/pull/6/checks)

## A13 follow-up distribution

A clean export of the candidate built a 0.2.0a1 wheel (17 files) and sdist (59 files). Both passed strict Twine validation. Neither archive contained workspace state or Git metadata. A fresh environment installed the wheel with `--no-index`. Outside the source tree, both packages resolved inside that environment, both entry points ran, all 122 tests passed and the synthetic demo completed. A separate build from the sdist reproduced every wheel member’s name and uncompressed bytes. [Reproduction commands](TEST_REPORT.md)
