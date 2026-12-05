# Optional GitHub synchronization (v0.2 development)

The local SQLite workspace remains authoritative. This adapter exports selected task statuses to one explicitly allowed GitHub repository and, optionally, a ProjectV2 board. It does not import tasks, move files, send prompts, execute commands, close issues, merge PRs, or synchronize manuscript content. Existing v0.1 workspaces require no migration.

## Privacy and setup

Use a dedicated test repository and project first. A private repository and private board are recommended. Internal repository visibility is unsupported. Public destinations require an explicit configuration opt-in; even opaque task counts, status and timing can reveal activity. GitHub receives the repository, selected board and field, random aliases, workflow status and normal API metadata. Local IDs, titles, objectives, prompts, agent names, blockers, paths, evidence, dates, and review notes are never exported by this adapter.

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

## Establish or recover an issue association

The workspace records the numeric repository ID, alias, issue number and GitHub node ID in `.research/state.sqlite3`. A first reconciliation or approved adoption adds one table to an existing schema-1 database. The configuration format stays the same. Back up the workspace database and alias configuration together. Use the updated adapter for every writer.

| Preview | What to do |
|---|---|
| `association_action: adopt` | Inspect the issue number, node ID and managed content. Approval binds this unique canonical issue locally, including issues created by older versions. An approved update can then change its status. |
| `issue_action: reconcile`, association `unknown` | Check the destination, including closed issues and old records. An old issue may have lost its title and marker. Identify the issue explicitly, or confirm absence only if you have established that a new issue is intended. |
| `issue_action: reconcile`, association `pending` | An earlier create may have succeeded. Inspect the destination and allow for delayed visibility. A canonical match can be adopted through a fresh preview. An edited issue can be bound by number and node ID. Leave the attempt pending while the outcome is unknown. |
| Association `bound` with an edit or identity conflict | Inspect the stored issue number. Restore its intended canonical fields if appropriate. A missing issue, changed node ID, closed issue, duplicate marker or competing association blocks synchronization. The tool retains the binding. |

Use the `repository_id` and `alias` from the preview. For explicit binding, verify the issue number and its `node_id` independently from the destination's REST issue resource. These commands update local state and use only GitHub read operations.

~~~sh
research --root "$W" github reconcile --config "$C" --repository-id "$REPO_ID" --alias "$ALIAS" --issue-number "$NUMBER" --node-id "$NODE_ID"
~~~

When you have confirmed there is no existing issue, record that decision. For a pending create, also supply `--attempt` with the current preview's attempt ID. Reconciliation issues a fresh creation approval context. Run plan again, inspect the create and apply its new digest.

~~~sh
research --root "$W" github reconcile --config "$C" --repository-id "$REPO_ID" --alias "$ALIAS" --confirm-absent
~~~

Here `W` is the workspace and `C` is its sync configuration. If one selected alias requires reconciliation, apply stops the whole batch before its first remote mutation. Confirmed manual issue edits remain intact until an operator resolves them. A board preview of `add_and_set` includes membership and status assignment. A different newly observed default requires fresh approval.

## Concurrent writers and recovery

Apply and reconcile take an OS lock on `.research/github-sync.lock` across validation and writes. The operating system releases it on process exit. Leave the file in place. Short SQLite transactions commit creation intent before the issue POST, then commit the verified binding before project work. A crash at either boundary leaves a recoverable pending attempt or an established association. Earlier successful remote writes persist after a later failure.

Use one authoritative workspace per destination and alias. Two machines with copied workspaces can both observe absence and create an issue. Older clients, manual edits, restored backups and unrelated tools also bypass the workspace lock. GitHub's issue creation endpoint offers no documented conditional-create or idempotency key. A mistaken confirmation of absence can create a duplicate. If the identity cannot be verified, stop at reconciliation. [GitHub issue creation](https://docs.github.com/en/rest/issues/issues#create-an-issue)

## Limits

GitHub.com only; no Enterprise Server/custom API endpoint. One repository per config, one optional ProjectV2 board, one dedicated single-select field, one-way status export. Repeat with separate configurations for other explicitly authorized destinations. There is no live integration test or production deployment in the automated test suite; the API transport and behavior are tested with synthetic mocked responses. The user must validate permissions and live schema in a disposable repository/board before real research use. See the [release audit](audit-v0.2-independent/RELEASE_READINESS.md) for schema validation and outstanding integration gates.
