# ~/repos: workspace for agent tasks (managed by Ansible)

This is the general-purpose workspace on the VPS. Start here, then work inside the repository you need.

- Clone repositories under `~/repos/<repo>` with `gh repo clone <owner>/<repo>` (`gh` is already logged in).
- Work on a branch or a git worktree, never on `main`.
- Open pull requests as drafts (`gh pr create --draft`). The guard blocks non-draft PRs and pushes to `main`.
- The Obsidian vault is at `~/Downloads/obsidian-vault-starter/vault`. The MCP `vault` server searches it.
- Do not touch `~/automations/`: those are scheduled jobs with their own locked-down settings.
