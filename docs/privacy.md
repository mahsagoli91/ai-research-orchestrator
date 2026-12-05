# Privacy and security

The toolkit uses local files, SQLite and Python's standard library. The core commands never contact an AI provider or GitHub and do not run recorded commands. The optional v0.2 GitHub adapter makes authenticated requests only when invoked and exports selected opaque aliases and statuses; see [GitHub synchronization](github-sync.md). No encryption at rest is implemented. Files are created with restrictive permissions where supported; pre-existing directory permissions, system backups, shell history, other users with access, and Windows ACLs remain the operator's responsibility. The software assumes a trusted local filesystem and does not defend against malicious processes racing file checks or modifying the database.

Treat prompts, task metadata, command logs, review notes, evidence and exported reports as potentially sensitive. Avoid passing sensitive values as command-line arguments because they may be visible in shell history or process lists. Store protected institutional material in authorized systems only. Use Git protections and actual review procedures; neither the database nor the ResearchProof ledger provides authenticated signatures.

## Workspace initialization

Treat all payloads under `.research/` as private, including the database, its journals, local sync configuration and arbitrary notes. On initialization the CLI creates or repairs the nested ignore file before opening the database. It retains the bytes of existing rules and appends a catch-all when protection is incomplete. The appended rule takes precedence over earlier exceptions. A sufficient catch-all may still allow the top-level `.gitignore` itself. Move material intended for sharing outside the private workspace.

In a Git checkout, initialization also checks the containing worktree’s default index, scoped to this workspace. A warning means workspace files are already staged or committed. Review them locally with `git ls-files -- .research/` from the workspace root. Initialization leaves the index and history untouched and omits filenames from its warning. A missing Git executable or unreadable index produces a separate warning. Initialization also works outside Git. Forced adds, previously published history and later edits to ignore rules require separate attention.

## Public release checklist

1. Create a new repository, with a fresh Git history. Do not fork or make a private research repository public.
2. Copy only reviewed generic source code and fictional examples. Exclude databases, local configuration, prompts, manuscripts, private URLs and research data.
3. Keep a private list of names, internal project identifiers and forbidden strings outside the release directory. Run `research privacy-scan STAGING --terms-file /path/to/private-list.txt`. Resolve every finding. Never publish the denylist itself.
4. Independently inspect all tracked files, binary assets, dependencies and licenses. Use a dedicated secret scanner and check the Git history before pushing. Review contribution rights and institutional IP requirements.
5. Test installation and demos in a fresh environment. Review the README for unsupported claims and explicitly identify synthetic examples.
6. Publish only after the owner approves. Do not fabricate user counts, reviews, external contributions, benchmarks or endorsements.

The heuristic flags common credential patterns (including PyPI tokens and configuration files), email addresses, user-directory paths, suspicious filenames, symlinks, binary or oversized files and optional custom strings. It can miss encoded secrets, names, proprietary material, non-UTF-8 content, and context-sensitive private data. It excludes specified development directories and Git history, reporting those exclusions. Findings are not a certification; zero findings means only that no configured patterns were found in scanned text. The scanner masks paths matching a configured sensitive pattern. Other filenames and local I/O diagnostics can still be sensitive. Treat scanner output accordingly.

Report vulnerabilities privately to the repository maintainer via a private channel once one is designated; never disclose a working credential in a public issue. Until a security contact is designated, avoid submitting sensitive details.
