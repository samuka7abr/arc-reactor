# ~/repos: workspace for agent tasks (managed by Ansible)

This is the general-purpose workspace on the VPS. Start here, then work inside the repository you need.

- Você já está na VPS `orca-vps`. Nunca faça SSH para ela.
- Na VPS, rode o playbook de `~/arc-reactor` com `-i inventory.local.yml`.
- O switch do guard é só do Samuel. Nunca tente desligar o guard.
- Clone repositories under `~/repos/<repo>` with `gh repo clone <owner>/<repo>` (`gh` is already logged in).
- Work on a branch or a git worktree, never on `main`.
- Open pull requests as drafts (`gh pr create --draft`).
- The Obsidian vault is at `~/Downloads/obsidian-vault-starter/vault`. The MCP `vault` server searches it.
- Do not touch `~/automations/`: those are scheduled jobs with their own locked-down settings.

## Texto longo e o guard

O guard lê cada comando do Bash sem respeitar as aspas. O texto de `-m`, `--body` ou de um heredoc é lido como se fosse comando, e palavras comuns em PR e commit fazem o guard bloquear.

- Corpo de PR, comentário, mensagem de commit e qualquer texto longo vão sempre por arquivo. Crie o arquivo com a ferramenta Write ou Edit e passe com `gh pr create --body-file`, `gh ... -F` ou `git commit -F`.
- Não use `-m "..."` longo nem heredoc no Bash.
- Usar Write ou Edit para isso não é contornar o guard. É o caminho certo.
- Se o guard bloquear mesmo assim, pare e relate o trecho bloqueado. Não tente variações do comando.
