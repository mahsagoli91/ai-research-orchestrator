# Optional GitHub synchronization (v0.2 development)

The local SQLite workspace remains authoritative. This adapter exports selected task statuses to one explicitly allowed GitHub repository and, optionally, a ProjectV2 board. It does not import tasks, move files, send prompts, execute commands, close issues, merge PRs, or synchronize manuscript content. Existing v0.1 workspaces require no migration.

## Privacy and setup

Use a dedicated test repository and project first. A private repository and private board are recommended. Public destinations require an explicit configuration opt-in; even opaque task counts, status and timing can reveal activity. GitHub receives the repository, selected board and field, random aliases, workflow status and normal API metadata. Local IDs, titles, objectives, prompts, agent names, blockers, paths, evidence, dates, and review notes are never exported by this adapter.

Create a local configuration file inside the ignored workspace directory (not in a public source tree). Generate a distinct opaque alias for each task using:

~~~sh
python -c "import uuid; print(uuid.uuid4().hex)"
~~~

Copy the synthetic example from examples/github-sync.json, replace the repository and allowlist with the exact destination, set local task IDs, and replace the example alias with newly generated random aliases. Keep aliases stable and unique across workspaces that use the same destination. Do not derive aliases from personal or research identifiers. Never commit the configuration. The explicit repository allowlist is not a substitute for token permissions.

For optional Projects integration, create a dedicated single-select field (e.g. Research status) with six distinct options matching the config. Use the project's GraphQL node ID (not the project number) and field name. GitHub documents how to obtain IDs and manage items in [Using the API to manage Projects](https://docs.github.com/en/issues/planning-and-tracking-with-projects/automating-your-project/using-the-api-to-manage-projects). Remove the entire project object for Issues-only use. Do not reuse a field managed by another automation.

Set GITHUB_TOKEN in your shell using your credential manager or a secure prompt. Never pass a token in a CLI argument or commit it. Select the narrowest permissions that support the chosen repository and project: issue read/write and repository metadata read, plus project read/write for ProjectV2. GitHub token capabilities vary by owner and token type; classic PATs for Projects may need project scope, with additional repo access for private issues. Prefer a short-lived token limited to the test destination if supported. Do not give a broad token to an untrusted agent. No credential is stored by the tool.

## Plan, inspect, apply

~~~sh
research --root /path/to/workspace github plan --config /path/to/workspace/.research/github-sync.json
~~~

The plan makes authenticated read requests (including GraphQL queries via HTTP POST); it never makes a remote mutation. It inventories all pages of issues and project items up to safety limits. Inspect the destination, visibility, aliases, exact planned status changes, and SHA-256 approval digest. It omits private local text. The project option IDs are shown; compare with your dedicated field.

~~~sh
research --root /path/to/workspace github apply --config /path/to/workspace/.research/github-sync.json --approve PASTE_EXACT_DIGEST
~~~

The apply command re-plans, rejects stale digests and known conflicts before writing, then performs the approved operations. No unattended or scheduled write mode exists. After successful convergence an unchanged re-plan should show issue_action and project_action as none. A digest is an explicit confirmation mechanism, not authentication or a signature; keep credentials and configuration under human control.

Managed issues use a fixed title and a body containing only an opaque marker and local workflow status. An issue with manual title/body edits, a closed issue, or duplicate markers causes a conflict; resolve it manually before re-planning. The tool recognizes either its exact title or marker. Do not remove both or change an alias: loss of both identifiers can make an old issue undiscoverable and cause a duplicate. Keep a private backup of the stable alias mapping. Other issue metadata is not modified. The dedicated project field is local-authoritative: an existing mapped option can be replaced after review; unknown options and archived items block synchronization. Membership is added when absent. No item removal or issue deletion is implemented. New issue/project creation and setting fields are separate GitHub operations.

Before each task and project mutation phase the adapter rechecks local status, repository identity/visibility and project configuration. If a board automation assigns an unmapped status to a new item, the adapter stops rather than overriding it. Only task IDs and states are read from the local store for export. Remote operations are not atomic. A network failure may occur after a write succeeded. Do not blindly retry or assume rollback. Inspect GitHub and generate a fresh plan; stable markers and membership checks avoid duplicate writes in normal sequential use. Use one writer per destination: concurrent writers and manual edits between checks and writes cannot be made fully safe with these APIs. GitHub project automations may change fields or item state independently. No automatic retry or bulk overwrite is performed.

## Limits

GitHub.com only; no Enterprise Server/custom API endpoint. One repository per config, one optional ProjectV2 board, one dedicated single-select field, one-way status export. Repeat with separate configurations for other explicitly authorized destinations. There is no live integration test or production deployment in the automated test suite; the API transport and behavior are tested with synthetic mocked responses. The user must validate permissions and live schema in a disposable repository/board before real research use. No independent security review has been performed.
