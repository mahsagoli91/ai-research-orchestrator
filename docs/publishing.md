# Publishing with GitHub Trusted Publishing

v0.1.0 was uploaded manually. The new workflow is intentionally manual and separate from CI. It cannot publish on a PR, ordinary push, or fork. No long-lived PyPI token is needed.

## Owner setup (not done by the workflow)

1. In this GitHub repository, Settings → Environments, create an environment named **pypi**. Restrict deployments to the main branch. Require a reviewer and disable administrator bypass if available. For meaningful independent approval choose a second trusted maintainer; do not enable prevent self-review if that would leave no eligible reviewer.
2. On PyPI, open the existing ai-research-orchestrator project → Manage → Publishing → Add a new publisher. Choose GitHub Actions and enter owner `mahsagoli91`, repository `ai-research-orchestrator`, workflow `publish.yml`, environment `pypi`. Confirm the exact identifiers before saving. Do not add a pending publisher for an already-existing project.
3. Keep the old account-wide token revoked. Protect main and release tags using repository rules if available. Do not grant package publishing to arbitrary workflows.

## Release procedure

- Review and merge the intended version changes after all required tests, independent review, and disposable live API validation.
- Confirm the version in pyproject.toml and research_orchestrator/__init__.py matches. For development alpha builds use the matching prerelease tag, e.g. v0.2.0a1. Do not reuse a published version.
- Create the reviewed tag from main and verify the GitHub release. Select prerelease for alpha releases.
- Under Actions → Publish to PyPI → Run workflow, select main, enter the existing tag and paste the full commit SHA from the independent review. The tag must resolve to that exact SHA. The workflow checks tag syntax, ancestry from main, project name and version; builds wheel and sdist, checks both archive identities and the installed CLI version, tests the installed wheel, and records a checksum covering both distributions before testing. Inspect the artifact and logs before approving the pypi environment.
- The isolated publishing job checks the downloaded files against the build checksum and exchanges GitHub OIDC identity for short-lived PyPI credentials. It does not check out or execute project source. Verify the package and install in a new environment after success.

No publisher registration, protected environment, tag, publication or live run is created by this PR. See [PyPI documentation](https://docs.pypi.org/trusted-publishers/using-a-publisher/) and [Python Packaging User Guide](https://packaging.python.org/en/latest/guides/publishing-package-distribution-releases-using-github-actions-ci-cd-workflows/).
