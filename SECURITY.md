# Security policy

## Supported versions

The 0.1.x series and v0.2 development builds are alpha software for evaluation, not a security-certified product. No long-term support commitment has been made.

## Reporting a vulnerability

If GitHub private vulnerability reporting is available, use the repository Security tab to submit a private report. Otherwise, request a private reporting channel from the maintainer without disclosing technical details publicly. Do not post credentials, exploitable details, protected records, or private workspace contents in issues, PRs or discussions. Use a minimal synthetic reproduction, affected version, expected behavior and observed behavior. No response-time guarantee is made.

## Threat model and limits

The software stores prompts, reviews and handoffs locally in SQLite; it does not encrypt them or authenticate reviewer identities. Anyone with filesystem access may read or modify the state. A recorded command or prompt is untrusted input and is not executed automatically. The opt-in GitHub adapter exports task aliases and status, which can still reveal activity. Use a dedicated least-privilege token and test destination. The workspace records issue identities and pending creates locally. Its OS lock serializes cooperating writers sharing that workspace. Separate workspaces can still race, and remote writes can complete before a response is lost. The privacy scanner is heuristic and does not inspect Git history or guarantee that data is safe to publish. Use approved institutional storage, access controls, backups and independent review where appropriate. See [privacy guidance](docs/privacy.md).
