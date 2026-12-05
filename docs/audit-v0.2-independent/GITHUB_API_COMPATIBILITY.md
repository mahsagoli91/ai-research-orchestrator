# GitHub API compatibility

**Five REST operations match the versioned OpenAPI description. All four actual GraphQL documents parse and validate against GitHub's public schema.** Runtime authorization, organization policy, board automation and consistency remain unverified. Inspection used public specification downloads on 2026-12-04. There were no authenticated adapter calls to any real issue or project.

## REST

The adapter uses `https://api.github.com`, a bearer header, JSON request bodies, GitHub's JSON media type and version `2022-11-28`. GitHub lists that version as supported through 2028-03-10. Verified methods, request fields and success responses against GitHub's version-specific OpenAPI document at commit `1a0299db2bb18ac99a6321d1211d9da8664a9dba`. [Version support](https://docs.github.com/en/rest/about-the-rest-api/api-versions) · [Versioned OpenAPI source](https://github.com/github/rest-api-description/blob/1a0299db2bb18ac99a6321d1211d9da8664a9dba/descriptions/api.github.com/api.github.com.2022-11-28.json)

| Operation | Request and response consumed | Permission and behavior |
|---|---|---|
| GET /repos/{owner}/{repo} | 200. Compare full_name, positive numeric id, private and visibility. | Repository Metadata read. A transfer/rename, mismatch or refused redirect requires a new destination review. Internal visibility is unsupported. |
| GET /repos/{owner}/{repo}/issues | 200 array. state=all, per_page=100, increasing page. Consume title/body, number, node_id, state, updated_at. | Issues read. Skip PR objects by pull_request key. The 100-page safety limit fails closed even at an exactly full final page. |
| GET /repos/{owner}/{repo}/issues/{issue_number} | 200 issue. Revalidate the numbered issue and planned snapshot. | Issues read. Closed or altered managed records stop apply. |
| POST /repos/{owner}/{repo}/issues | title and body only, expected 201 issue. Check returned number, node_id, state and managed fields. | Issues write. A successful remote creation can outlive a lost response. |
| PATCH /repos/{owner}/{repo}/issues/{issue_number} | body only, expected 200 issue. Check returned identity and managed fields. | Issues write. No state, milestone, assignee or label is sent. |

Requests never construct a new host from pagination links or response URLs. The HTTP library treats 2xx responses as successful transport. Application checks validate expected data, with bounded reads and no automatic retry. HTTP status errors including 301, 401, 403, 404, 422, 429 and service errors require inspection and a new plan. Some GitHub rate-limit responses use 403. There is no backoff scheduler or remote transaction. [Repositories](https://docs.github.com/en/rest/repos/repos#get-a-repository) · [Issues](https://docs.github.com/en/rest/issues/issues) · [Rate limits](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api)

## GraphQL

Downloaded `schema.docs.graphql`, SHA-256 `2d1e72e608b866a977e522db4e6f3d2fe7950af9f4a5def843939757718a1277`. Extracted the string constants directly from the Python AST. Four parsed documents returned zero operation-validation errors. graphql-core 3.3.2's separate schema self-check flagged eight inherited deprecation mismatches in unrelated GitHub types. The operation pass used the downloaded schema as authoritative with `assume_valid=True`. All standard **operation** rules remained enabled. No query was sent to GitHub GraphQL. [GitHub's public schema](https://docs.github.com/en/graphql/overview/public-schema) · [Schema download](https://docs.github.com/public/fpt/schema.docs.graphql)

| Document | Schema elements checked | Operational interpretation |
|---|---|---|
| Project and field discovery | Query.node(id: ID!), __typename, ProjectV2.id/public, fields(first, after), nodes, ProjectV2FieldCommon.id/name, ProjectV2SingleSelectField.options.id/name and PageInfo.hasNextPage/endCursor | Resolves by project node ID. Exactly one matching named single-select field and one option per configured state. Missing, duplicate or renamed entries block planning. |
| Item discovery | ProjectV2.items(first, after, archivedStates), enum values ARCHIVED and NOT_ARCHIVED, ProjectV2Item.id/isArchived/content, Issue.id, fieldValueByName(name: String!), ProjectV2ItemFieldSingleSelectValue.optionId, PageInfo | Associates content node ID with REST node_id. Missing value means unset. Archived matches block writes. Other content types and redacted content do not supply a usable Issue ID. |
| Add membership | addProjectV2ItemById, AddProjectV2ItemByIdInput.projectId/contentId (ID!), payload.item.id | GitHub documents that adding existing content can return the existing item. The adapter rereads membership and checks the returned ID before setting a field. |
| Set status | updateProjectV2ItemFieldValue, UpdateProjectV2ItemFieldValueInput.projectId/itemId/fieldId (ID!), value: ProjectV2FieldValue, singleSelectOptionId: String, payload.projectV2Item.id | Option ID variable is String!, independent of the project's node ID type. Only the configured field is written. An unexpected result ID stops apply. |

Queries and mutations all use HTTP POST to /graphql. Nonempty GraphQL errors abort even when data is present. Pagination is bounded and checks the next cursor. Reads can lag writes, data can be redacted by access policy, and project automation can set a different option. An absent item on the immediate reread or a newly observed different option requires a fresh preview. Schema conformance alone cannot predict those results. [Projects API guide](https://docs.github.com/en/issues/planning-and-tracking-with-projects/automating-your-project/using-the-api-to-manage-projects) · [Objects](https://docs.github.com/en/graphql/reference/objects) · [Mutations](https://docs.github.com/en/graphql/reference/mutations) · [Input objects](https://docs.github.com/en/graphql/reference/input-objects)

To repeat structural validation, install graphql-core in an audit-only environment, download the schema above to the current directory and run this from the checkout.

```python
import ast
from pathlib import Path
from graphql import build_schema, parse, validate

schema = build_schema(Path("schema.docs.graphql").read_text(), assume_valid=True)
source = Path("src/research_orchestrator/github_sync.py").read_text()
operations = [n.value for n in ast.walk(ast.parse(source))
              if isinstance(n, ast.Constant) and isinstance(n.value, str)
              and n.value.startswith(("query(", "mutation("))]
assert len(operations) == 4
for operation in operations:
    errors = validate(schema, parse(operation))
    assert not errors, [error.message for error in errors]
```

## Credentials and owner-specific permissions

| Destination | Plan | Apply |
|---|---|---|
| Issues only | Selected repository Metadata read and Issues read | Same repository with Issues write |
| Organization board | Access to selected repository and board, plus organization Projects read for a scoped app installation | Organization Projects write and repository Issues write. Installation must cover the correct owner/repository. |
| Personal board | GitHub's documented classic-token route uses read:project plus access to the selected repository | project scope plus issue access. For a classic token use public_repo for public issue writes or repo where private repository access is required. |

The Projects GraphQL guide documents the classic read/write scopes and installation tokens. The organization permission names also appear in GitHub's Projects endpoint documentation. The adapter creates neither projects nor repository links and calls no settings mutation. The PAT limitations page explicitly lists user-owned Projects as a fine-grained PAT gap. Applicable permissions are constrained by the actor's actual access, token owner, SSO and organization policy. The table describes documented requirements and the organization-app inference. The exact working minimum for this set of GraphQL calls, including user-owned app-token combinations, needs a disposable live test. A workflow's default repository token does not establish board access. [Projects authentication](https://docs.github.com/en/issues/planning-and-tracking-with-projects/automating-your-project/using-the-api-to-manage-projects#authentication) · [Organization project-item permissions](https://docs.github.com/en/rest/projects/items) · [Fine-grained PAT limitations](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens#fine-grained-personal-access-tokens-limitations) · [Classic scopes](https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/scopes-for-oauth-apps)


## Durable association follow-up

Reconciliation uses the existing repository metadata, issue list and numbered issue GET. The numeric repository ID scopes each alias. Both issue number and opaque node ID must agree before binding. Bound issue detection searches the complete repository inventory independently of the title and marker. Refused redirects, missing bindings, and changed node IDs require investigation. No additional GitHub permission or outbound research field was introduced. The documented issue POST accepts a title and body without a client-supplied uniqueness constraint. The synthetic two-workspace race produced two successful creates. Runtime behavior still awaits the authorized disposable integration run. [Create an issue](https://docs.github.com/en/rest/issues/issues#create-an-issue)
