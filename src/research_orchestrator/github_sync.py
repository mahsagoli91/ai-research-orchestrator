"""Opt-in, one-way export of explicitly selected local tasks to GitHub."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import urllib.error
import urllib.request

from .github_state import associations, save_association, sync_writer
from .store import ResearchError, read_json, task_id

STATES = ("draft", "ready", "running", "waiting", "review", "approved")
API = "https://api.github.com"
MAX_PAGES = 100
MAX_BYTES = 8_000_000


def need(condition, message):
    if not condition:
        raise ResearchError(message)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def digest(value):
    return hashlib.sha256(canonical(value).encode("ascii")).hexdigest()


def exact(obj, required, optional=()):
    need(isinstance(obj, dict), "Expected a JSON object")
    need(set(required) <= set(obj) <= set(required) | set(optional),
         "Missing or unexpected configuration keys")


def next_cursor(connection, previous):
    info = connection["pageInfo"]
    need(type(info.get("hasNextPage")) is bool, "Invalid project pagination")
    if not info["hasNextPage"]:
        return None
    cursor = info.get("endCursor")
    need(isinstance(cursor, str) and cursor and cursor != previous, "Invalid project pagination")
    return cursor


def config(path):
    c = read_json(path)
    exact(c, ("repository", "allowed_repositories", "allow_public", "tasks"), ("project",))
    pattern = r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}"
    def repo_ok(x):
        return isinstance(x, str) and re.fullmatch(pattern, x) and x.split("/")[1] not in (".", "..")
    need(repo_ok(c["repository"]), "Invalid repository name")
    need(isinstance(c["allowed_repositories"], list) and all(repo_ok(x) for x in c["allowed_repositories"]),
         "Invalid repository allowlist")
    need(c["repository"] in c["allowed_repositories"], "Repository is not explicitly allowed")
    need(type(c["allow_public"]) is bool, "allow_public must be boolean")
    need(isinstance(c["tasks"], dict) and bool(c["tasks"]), "Select at least one task")
    for tid, alias in c["tasks"].items():
        task_id(tid)
        need(isinstance(alias, str) and re.fullmatch(r"[0-9a-f]{32}", alias),
             "Task aliases must be randomly generated lowercase UUID hex strings")
    need(len(set(c["tasks"].values())) == len(c["tasks"]), "Duplicate task aliases")
    if "project" in c:
        p = c["project"]
        exact(p, ("id", "field", "options"))
        need(isinstance(p["id"], str) and re.fullmatch(r"[A-Za-z0-9_=-]{1,200}", p["id"]),
             "Invalid ProjectV2 node ID")
        need(isinstance(p["field"], str) and 0 < len(p["field"]) <= 100,
             "Invalid project field name")
        exact(p["options"], STATES)
        need(all(isinstance(v, str) and 0 < len(v) <= 100 for v in p["options"].values()),
             "Invalid project option name")
        need(len(set(p["options"].values())) == len(STATES), "Project options must be distinct")
    return c


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitHub:
    """Fixed-host, bounded, non-retrying HTTPS transport. Never logs response bodies."""
    def __init__(self, token=None, opener=None):
        self.token = os.environ.get("GITHUB_TOKEN") if token is None else token
        need(isinstance(self.token, str) and bool(self.token) and self.token.isascii()
             and all(33 <= ord(ch) <= 126 for ch in self.token), "Set a valid GITHUB_TOKEN in your environment")
        self.opener = opener or urllib.request.build_opener(NoRedirect())

    def request(self, method, path, payload=None):
        need(path.startswith("/") and not path.startswith("//"), "Invalid API path")
        req = urllib.request.Request(API + path, method=method,
                                     data=None if payload is None else canonical(payload).encode("utf-8"),
                                     headers={"Authorization": "Bearer " + self.token,
                                              "Accept": "application/vnd.github+json",
                                              "Content-Type": "application/json",
                                              "User-Agent": "ai-research-orchestrator",
                                              "X-GitHub-Api-Version": "2022-11-28"})
        try:
            with self.opener.open(req, timeout=30) as res:
                data = res.read(MAX_BYTES + 1)
                need(len(data) <= MAX_BYTES, "GitHub response exceeds safety limit")
                return json.loads(data)
        except urllib.error.HTTPError as exc:
            raise ResearchError(f"GitHub returned HTTP {exc.code}; no automatic retry; generate a fresh plan") from None
        except (OSError, ValueError, http.client.HTTPException):
            raise ResearchError("GitHub request or response failed; remote write may have occurred; generate a fresh plan") from None

    def graphql(self, query, variables):
        response = self.request("POST", "/graphql", {"query": query, "variables": variables})
        need(isinstance(response, dict) and not response.get("errors") and isinstance(response.get("data"), dict),
             "GitHub GraphQL rejected the operation; check project access and schema")
        return response["data"]

    def issues(self, repo):
        rows = []
        for page in range(1, MAX_PAGES + 1):
            batch = self.request("GET", f"/repos/{repo}/issues?state=all&per_page=100&page={page}")
            need(isinstance(batch, list), "Invalid issue list")
            need(all(isinstance(row, dict) and isinstance(row.get("title"), str)
                     and "body" in row and (row["body"] is None or isinstance(row["body"], str))
                     for row in batch), "Incomplete issue inventory")
            rows.extend(x for x in batch if "pull_request" not in x)
            if len(batch) < 100:
                return rows
        raise ResearchError("Issue pagination safety limit reached; refusing incomplete inventory")

    def project(self, p, allow_public):
        query = """query($id:ID!,$after:String) {
          node(id:$id) { __typename ... on ProjectV2 { id public
            fields(first:100,after:$after) { nodes {
              ... on ProjectV2FieldCommon { id name }
              ... on ProjectV2SingleSelectField { options { id name } }
            } pageInfo { hasNextPage endCursor } }
          } } }"""
        matches = []
        after = None
        for _ in range(MAX_PAGES):
            node = self.graphql(query, {"id": p["id"], "after": after}).get("node")
            need(isinstance(node, dict) and node.get("__typename") == "ProjectV2" and node.get("id") == p["id"],
                 "Project not found or not a ProjectV2")
            need(type(node.get("public")) is bool, "Unknown project visibility")
            need(allow_public or not node["public"], "Public project requires allow_public=true")
            fields = node["fields"]
            need(isinstance(fields.get("nodes"), list), "Incomplete project field inventory")
            matches.extend(f for f in fields["nodes"] if f and f.get("name") == p["field"])
            after = next_cursor(fields, after)
            if after is None:
                break
        else:
            raise ResearchError("Project field pagination safety limit reached")
        need(len(matches) == 1 and isinstance(matches[0].get("options"), list),
             "Expected exactly one matching single-select project field")
        field = matches[0]
        options = {}
        for state, name in p["options"].items():
            ids = [o["id"] for o in field["options"] if o["name"] == name]
            need(len(ids) == 1, "Configured project status option missing or ambiguous")
            options[state] = ids[0]
        return {"id": p["id"], "field": field["id"], "options": options, "public": node["public"]}

    def items(self, p):
        query = """query($id:ID!,$field:String!,$after:String) {
          node(id:$id) { ... on ProjectV2 { items(first:100,after:$after,archivedStates:[ARCHIVED,NOT_ARCHIVED]) {
            nodes { id isArchived content { ... on Issue { id } }
              fieldValueByName(name:$field) { ... on ProjectV2ItemFieldSingleSelectValue { optionId } }
            } pageInfo { hasNextPage endCursor } } } } }"""
        rows = []
        after = None
        for _ in range(MAX_PAGES):
            node = self.graphql(query, {"id": p["id"], "field": p["field"], "after": after}).get("node")
            need(isinstance(node, dict) and "items" in node, "Cannot inspect project items")
            items = node["items"]
            need(isinstance(items.get("nodes"), list), "Incomplete project inventory")
            for item in items["nodes"]:
                need(isinstance(item, dict) and "content" in item, "Incomplete project inventory")
                if item["content"] and item["content"].get("id"):
                    need(type(item.get("isArchived")) is bool and isinstance(item.get("id"), str)
                         and "fieldValueByName" in item, "Incomplete project item")
                    value = item["fieldValueByName"]
                    need(value is None or isinstance(value.get("optionId"), str), "Unexpected project field value")
                    rows.append({"id": item["id"], "issue": item["content"]["id"],
                                 "archived": item["isArchived"], "option": value["optionId"] if value else None})
            after = next_cursor(items, after)
            if after is None:
                return rows
        raise ResearchError("Project item pagination safety limit reached")

    def add_item(self, project, issue):
        q = """mutation($project:ID!,$issue:ID!) {
          addProjectV2ItemById(input:{projectId:$project,contentId:$issue}) { item { id } } }"""
        return self.graphql(q, {"project": project, "issue": issue})["addProjectV2ItemById"]["item"]["id"]

    def set_option(self, project, item, field, option):
        q = """mutation($project:ID!,$item:ID!,$field:ID!,$option:String!) {
          updateProjectV2ItemFieldValue(input:{projectId:$project,itemId:$item,fieldId:$field,
            value:{singleSelectOptionId:$option}}) { projectV2Item { id } } }"""
        result = self.graphql(q, {"project": project, "item": item, "field": field, "option": option})
        need(result["updateProjectV2ItemFieldValue"]["projectV2Item"]["id"] == item,
             "Unexpected project mutation result")


def marker(alias):
    return "<!-- aro-managed:" + alias + " -->"


def title(alias):
    return "Research task " + alias


def body(alias, state):
    return marker(alias) + "\n\nLocal workflow status: " + state + "\n\nManaged metadata only. Research details remain local."


def find_issue(rows, alias):
    matches = [r for r in rows if r.get("title") == title(alias) or marker(alias) in (r.get("body") or "")]
    need(len(matches) <= 1, "Duplicate managed issue marker; resolve manually")
    return matches[0] if matches else None


def issue_pair(row):
    number, node_id = row.get("number"), row.get("node_id")
    need("pull_request" not in row and type(number) is int and number > 0
         and isinstance(node_id, str) and node_id.strip(), "Invalid issue identity")
    return number, node_id


def issue_by_identity(rows, number, node_id):
    hits = [r for r in rows if r.get("number") == number or r.get("node_id") == node_id]
    need(len(hits) == 1 and issue_pair(hits[0]) == (number, node_id),
         f"Issue #{number} is missing or its identity disagrees; inspect the destination")
    return hits[0]


def resolve_issue(rows, alias, records):
    marked = find_issue(rows, alias)
    record = records.get(alias)
    if record and record["phase"] == "bound":
        pair = record["number"], record["node_id"]
        bound = issue_by_identity(rows, *pair)
        need(marked is None or issue_pair(marked) == pair,
             "Managed issue identifiers disagree with the stored association")
        return bound
    if marked:
        pair = issue_pair(marked)
        issue_by_identity(rows, *pair)
        check_owner(records, alias, *pair)
    return marked


def check_owner(records, alias, number, node_id):
    need(all(key == alias or (r["number"] != number and r["node_id"] != node_id)
             for key, r in records.items()), "Issue is associated with a different alias")


def find_item(items, issue):
    matches = [r for r in items if r["issue"] == issue]
    need(len(matches) <= 1, "Duplicate project item; resolve manually")
    if not matches:
        return None
    need(not matches[0]["archived"], "Managed project item is archived; resolve manually")
    return matches[0]


def repo_identity(gh, c):
    repo = c["repository"]
    meta = gh.request("GET", f"/repos/{repo}")
    need(meta.get("full_name", "").casefold() == repo.casefold() and type(meta.get("private")) is bool
         and type(meta.get("id")) is int and meta["id"] > 0,
         "Repository identity or visibility could not be verified")
    need(meta.get("visibility") == ("private" if meta["private"] else "public"),
         "Unsupported or inconsistent repository visibility")
    need(c["allow_public"] or meta["private"], "Public repository requires allow_public=true")
    return {"repository_id": meta["id"], "public": not meta["private"]}


def plan(store, c, gh):
    # No private text from the store is used in an API request or plan.
    states = store.sync_states()
    need(set(c["tasks"]) <= set(states), "Unknown configured local task")
    need(all(states[t] in STATES for t in c["tasks"]), "Unsupported local task status")
    repo = c["repository"]
    identity = repo_identity(gh, c)
    records = associations(store, identity["repository_id"])
    rows = gh.issues(repo)
    project = gh.project(c["project"], c["allow_public"]) if "project" in c else None
    items = gh.items(c["project"]) if project else []
    entries = []
    for tid, alias in sorted(c["tasks"].items(), key=lambda x: x[1]):
        state = states[tid]
        current = resolve_issue(rows, alias, records)
        record = records.get(alias) or {}
        phase = record.get("phase", "unknown")
        entry = {"alias": alias, "status": state, "issue": None, "item": None,
                 "association": phase, "attempt": record.get("attempt"),
                 "issue_action": "create" if phase == "ready" else "reconcile", "project_action": "add_and_set" if project else "none"}
        if current:
            need(current.get("state") == "open", "Managed issue is closed; resolve manually")
            need(current.get("title") == title(alias) and current.get("body") in [body(alias, s) for s in STATES],
                 f"Managed issue #{current['number']} was edited; inspect and restore its managed fields")
            entry["issue"] = {k: current[k] for k in ("number", "node_id", "body", "updated_at")}
            entry["issue_action"] = "none" if current["body"] == body(alias, state) else "update"
            if project:
                item = find_item(items, current["node_id"])
                entry["item"] = item
                if item:
                    need(item["option"] is None or item["option"] in project["options"].values(),
                         "Unmapped project status; resolve manually")
                    entry["project_action"] = "none" if item["option"] == project["options"][state] else "set"
        elif entry["issue_action"] == "reconcile":
            entry["project_action"] = "none"
        if current and phase != "bound":
            entry["association_action"] = "adopt"
        entries.append(entry)
    # Include all selected configuration in the approval digest, but not in the displayed plan.
    result = {"repository": repo, **identity, "project": project, "entries": entries}
    result["approval"] = digest({"plan": result, "configuration": c})
    return result


def apply(store, c, gh, approval, config_path=None):
    need(isinstance(approval, str) and re.fullmatch(r"[0-9a-f]{64}", approval),
         "Provide the exact approval digest from a dry run")
    with sync_writer(store):
        return _apply_locked(store, c, gh, approval, config_path)


def _apply_locked(store, c, gh, approval, config_path):
    fresh = plan(store, c, gh)
    need(fresh["approval"] == approval, "Plan changed; inspect a new dry run before applying")
    # Fail closed on any known conflict before the first mutation. Remote operations
    # are not transactional; never retry a failed write automatically.
    need(all(e["issue_action"] != "reconcile" for e in fresh["entries"]),
         "Unresolved issue identity; inspect the destination and run github reconcile")
    repo_id = fresh["repository_id"]
    repo, project = fresh["repository"], fresh["project"]
    completed = []
    local_ids = {alias: tid for tid, alias in c["tasks"].items()}
    expected_repo = {k: fresh[k] for k in ("repository_id", "public")}
    def recheck(e):
        if config_path is not None:
            need(config(config_path) == c, "Configuration changed during apply; generate a fresh plan")
        need(store.sync_states().get(local_ids[e["alias"]]) == e["status"],
             "Local status changed during apply; generate a fresh plan")
        need(repo_identity(gh, c) == expected_repo,
             "Repository identity or visibility changed during apply; generate a fresh plan")
        if project:
            need(gh.project(c["project"], c["allow_public"]) == project,
                 "Project configuration changed during apply; generate a fresh plan")
    for e in fresh["entries"]:
        recheck(e)
        alias, state = e["alias"], e["status"]
        current = e["issue"]
        if e["issue_action"] == "create":
            # Recheck just before creating; GitHub has no conditional create API.
            need(find_issue(gh.issues(repo), alias) is None, "Issue appeared during apply; generate a fresh plan")
            save_association(store, repo_id, alias, "pending", attempt=e["attempt"])
            current = gh.request("POST", f"/repos/{repo}/issues", {"title": title(alias), "body": body(alias, state)})
            number, node_id = issue_pair(current)
            need(current.get("state") == "open"
                 and current.get("title") == title(alias) and current.get("body") == body(alias, state),
                 "Unexpected issue creation result; generate a fresh plan")
            need(repo_identity(gh, c) == expected_repo,
                 "Repository identity changed after creation; inspect the pending attempt")
            save_association(store, repo_id, alias, "bound", number=number, node_id=node_id)
        else:
            inventory = gh.issues(repo)
            issue_by_identity(inventory, *issue_pair(current))
            match = find_issue(inventory, alias)
            need(match is not None and issue_pair(match) == issue_pair(current),
                 "Issue inventory changed during apply; generate a fresh plan")
            latest = gh.request("GET", f"/repos/{repo}/issues/{current['number']}")
            need(issue_pair(latest) == issue_pair(current) and latest.get("state") == "open" and latest.get("title") == title(alias)
                 and all(latest.get(k) == v for k, v in current.items()),
                 "Issue changed during apply; generate a fresh plan")
            if e.get("association_action") == "adopt":
                save_association(store, repo_id, alias, "bound", number=current["number"], node_id=current["node_id"])
            if e["issue_action"] == "update":
                updated = gh.request("PATCH", f"/repos/{repo}/issues/{current['number']}", {"body": body(alias, state)})
                need(issue_pair(updated) == issue_pair(current) and updated.get("body") == body(alias, state)
                     and updated.get("state") == "open" and updated.get("title") == title(alias),
                     "Unexpected issue update result; generate a fresh plan")
        if project:
            recheck(e)
            item = find_item(gh.items(c["project"]), current["node_id"])
            if e["issue_action"] != "create":
                need(item == e["item"], "Project item changed during apply; generate a fresh plan")
            if item is None:
                item_id = gh.add_item(project["id"], current["node_id"])
                item = find_item(gh.items(c["project"]), current["node_id"])
                need(item is not None and item["id"] == item_id,
                     "New project item is not yet visible; generate a fresh plan")
            else:
                item_id = item["id"]
            need(item["option"] is None or item["option"] in project["options"].values(),
                 "Unmapped project status; resolve manually")
            desired = project["options"][state]
            if e["item"] is None:
                need(item["option"] in (None, desired),
                     "New project item has a different status; inspect a fresh plan")
            if item["option"] != desired:
                recheck(e)
                need(find_item(gh.items(c["project"]), current["node_id"]) == item,
                     "Project item changed during apply; generate a fresh plan")
                gh.set_option(project["id"], item_id, project["field"], desired)
        completed.append({"alias": alias, "issue_number": current["number"], "status": state})
    return {"completed": completed, "notice": "Remote writes are not transactional. Generate a new plan to verify convergence."}


def reconcile(store, c, gh, alias, repo_id, *, confirm_absent=False, number=None, node_id=None, attempt=None):
    """Record the operator's local decision. Only read requests go to GitHub."""
    need(alias in c["tasks"].values(), "Select a configured alias")
    need(set(c["tasks"]) <= set(store.sync_states()), "Unknown configured local task")
    with sync_writer(store):
        identity = repo_identity(gh, c)
        need(identity["repository_id"] == repo_id, "Repository ID differs from the inspected destination")
        records = associations(store, repo_id)
        record = records.get(alias) or {}
        pending = record.get("phase") == "pending"
        if confirm_absent or attempt is not None:
            need(attempt == (record.get("attempt") if pending else None),
                 "Supply the current pending attempt from a fresh preview")
        rows = gh.issues(c["repository"])
        found = resolve_issue(rows, alias, records)
        if confirm_absent:
            need(repo_identity(gh, c) == identity, "Repository changed during reconciliation")
            need(number is None and node_id is None, "Choose either absence or an existing issue")
            need(found is None, "An existing issue was found; inspect its identity")
            if record.get("phase") != "ready":
                save_association(store, repo_id, alias, "ready")
            return {"alias": alias, "association": "ready"}
        need(type(number) is int and number > 0 and isinstance(node_id, str) and node_id.strip(),
             "Supply both the inspected issue number and node ID")
        pair = number, node_id
        issue_by_identity(rows, *pair)
        need(found is None or issue_pair(found) == pair, "Issue conflicts with discovered or bound identity")
        check_owner(records, alias, number, node_id)
        remote = gh.request("GET", f"/repos/{c['repository']}/issues/{number}")
        need(issue_pair(remote) == pair and remote.get("state") == "open", "Expected the inspected open issue")
        labels = re.findall(r"<!-- aro-managed:([0-9a-f]{32}) -->", remote.get("body") or "")
        named = re.fullmatch(r"Research task ([0-9a-f]{32})", remote["title"])
        need(all(label == alias for label in labels) and (not named or named[1] == alias),
             "Issue identifies a different alias")
        need(repo_identity(gh, c) == identity, "Repository changed during reconciliation")
        if record.get("phase") != "bound":
            save_association(store, repo_id, alias, "bound", number=number, node_id=node_id)
        return {"alias": alias, "association": "bound", "issue_number": number}


def run(store, args):
    c = config(args.config)
    gh = GitHub()
    try:
        if args.action == "plan":
            return plan(store, c, gh)
        if args.action == "reconcile":
            return reconcile(store, c, gh, args.alias, args.repository_id, confirm_absent=args.confirm_absent,
                             number=args.issue_number, node_id=args.node_id, attempt=args.attempt)
        return apply(store, c, gh, args.approve, args.config)
    except (KeyError, TypeError, AttributeError, IndexError):
        raise ResearchError("Unexpected API or state response; inspect destination and generate a fresh plan") from None
