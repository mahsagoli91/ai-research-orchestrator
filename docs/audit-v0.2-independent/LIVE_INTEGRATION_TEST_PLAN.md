# Disposable GitHub integration procedure

**Status: awaiting separate authorization.** Agree in advance on the exact disposable repository, project owner and project ID, account, visibility, permitted issue/project mutations, manual conflict edits and cleanup. Use a dedicated empty repository with Issues enabled and a dedicated board. Keep all examples synthetic. Run once per owner/token combination to be claimed as supported. Record the exact audit commit, owner type, permission names, visibility, UTC times and results. Keep real credentials, raw headers and private destination identifiers out of public records.

## Set up

1. Install the reviewed wheel in a clean environment. Open a shell in a source checkout so the example files are available. The following commands use a POSIX shell.
2. The authorized operator creates a dedicated single-select project field named `Research status` with the six distinct options `draft`, `ready`, `running`, `waiting`, `review`, `approved`. Initially disable board workflows that set the field. Record initial issue count, membership and field value in the disposable destination.
3. Provide GITHUB_TOKEN via an approved credential manager. Use Metadata read and Issues read for an Issues-only preview, adding Issues write for apply. For a board, use the owner-specific permissions in the [API assessment](GITHUB_API_COMPATIBILITY.md). Confirm the token principal can see the selected issue and board. The adapter uses the same token for REST and GraphQL.
4. Set REPO to the approved owner/repository string and BOARD to the approved project node ID. For the initial private/private test leave allow_public false. Use newly generated aliases.

```sh
W=$(mktemp -d)
export W REPO BOARD
research --root "$W" init
research --root "$W" task create DEMO-1 --title 'Synthetic status test' --project Demo --objective 'Check one status' --acceptance 'One issue and one membership'
research --root "$W" prompt save DEMO-1 --file examples/prompt.txt --author planner
python - <<'PY'
import json, os, uuid
from pathlib import Path
src = json.loads(Path("examples/github-sync.json").read_text())
src["repository"] = os.environ["REPO"]
src["allowed_repositories"] = [src["repository"]]
src["tasks"] = {"DEMO-1": uuid.uuid4().hex}
src["project"]["id"] = os.environ["BOARD"]
directory = Path(os.environ["W"]) / ".research"
(directory / "board.json").write_text(json.dumps(src))
del src["project"]
(directory / "issues.json").write_text(json.dumps(src))
PY
C="$W/.research/issues.json"
preview() { research --root "$W" github plan --config "$C"; }
apply_reviewed() { research --root "$W" github apply --config "$C" --approve "$1"; }
```

## Execute and record

| Step | Operator action | Expected observation and stop condition |
|---|---|---|
| 1. Dry run | Run `preview` twice. Independently reload the repository and board. | Identical digest, one unresolved alias and unchanged remote counts. Verify exact repository identity, alias and status. |
| 2. Explicit issue apply | After confirming absence in the disposable repository, run `research --root "$W" github reconcile --config "$C" --repository-id "$REPO_ID" --alias "$ALIAS" --confirm-absent` with the ID and alias from preview. Run `preview` again and inspect the create. Run `apply_reviewed 'DIGEST_FROM_REVIEWED_PREVIEW'`, substituting the actual digest manually. | One open issue with fixed title, marker and ready body. No label, assignee, milestone or project mutation. Record its number and node ID locally. |
| 3. Repeat and stale approval | Preview and apply its no-op digest. Save the next digest, then run `research --root "$W" task start DEMO-1 --agent demo-agent`. Try the saved digest. | No duplicate. Old approval refused, issue body still ready. Inspect fresh preview, approve the update, confirm running and original issue number. |
| 4. Board membership | Set `C="$W/.research/board.json"`. Run preview. Inspect project ID, visibility, field ID, six option IDs and add_and_set. Apply the reviewed digest, then replan. | Same issue, one active board item and running option. Replan shows none/none. Confirm the returned field value via the board UI. |
| 5. Manual conflict | Save exact managed title/body privately. Edit the title only, then restore it. Repeat with body marker removed. Separately close the disposable issue if authorized, then restore its state. | Each edited or closed case refuses planning and leaves manual changes intact. Restore exact canonical values before continuing. With both identifiers removed, expect the conflict to identify the original issue number. Confirm that a new issue was never proposed. |
| 6. Project conflicts | Manually archive the item, preview, then unarchive. Temporarily rename the configured field or an option, preview, then restore. Assign a seventh unmapped option and preview. | Archived/missing/unmapped cases stop. After restoration a known mapped change appears in the preview. Record current and proposed value before approving. |
| 7. Partial completion | Use a second approved synthetic alias/task and the same board. Configure a disposable board workflow to give new items a different mapped default, e.g. waiting for a ready task. Reconcile the new alias after inspecting absence, then preview and approve creation. | If the default is visible before field assignment, issue and membership persist, field assignment stops. Disable the workflow, inspect actual state, generate a fresh digest and apply. Verify no duplicate. If timing prevents observation, record that outcome and use the deterministic mock regression as separate evidence. |
| 8. Permission failure | With board read and Issues write but without board write, repeat the initial reconciliation and creation steps on a fresh approved task. Refresh with the intended credential after inspecting partial state. | If reads succeed, issue creation may succeed before board addition fails. If access fails earlier, record the first failed stage. Replan with correct permission, approve the remaining operations and verify remote counts. |
| 9. Public policy | Only with explicit authorization for a disposable public destination, preview with allow_public false. Independently confirm counts before and after. Set true only after the operator approves disclosure and inspect the new digest. | Default refusal. Separate opt-in is visible in reviewed configuration. Do not change visibility of an existing research destination for this test. |
| 10. Finish | Compare initial/final issue metadata and item counts. Record observed API/permission failures without response bodies. | No unrelated issue edits, closure, deletion or project changes by the adapter. Cleanup is a manual owner action confined to approved synthetic objects. Restore test board settings, revoke the disposable credential and handle the local temporary workspace according to the agreed retention policy. |

If a rate limit, network interruption or ambiguous response occurs, stop apply, inspect the destination, wait for GitHub's stated recovery interval where relevant, then inspect a new preview. Do not automatically replay the old invocation. Run competing-write and lost-response simulations in the mock suite. Any live concurrency experiment needs an explicit test budget and duplicate-cleanup authorization.
