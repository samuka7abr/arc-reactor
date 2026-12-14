# arc-reactor

Configuração da VPS sempre ligada que roda agentes de IA pelo Orca, e os bots que conversam com ela, em Ansible.

A máquina é uma Netcup VPS (Debian 13) acessível só pela tailnet do Tailscale. Nada aqui expõe porta pública além do SSH por chave.

## Uso

```sh
cp inventory.example.yml inventory.yml                       # IP da tailnet
cp host_vars/orca-vps.example.yml host_vars/orca-vps.yml     # valores da máquina

ansible-playbook site.yml --check --diff    # mostra o que mudaria, não mexe em nada
ansible-playbook site.yml                   # aplica
ansible-playbook site.yml --tags tg_agents  # só uma role
```

O Ansible entra como o usuário da VPS e usa `sudo` só para arquivos de sistema. Rodar de novo não muda nada se a máquina já estiver certa.

### Na própria VPS

Antes de precisar do modo local, rode `ansible-playbook site.yml --tags arc_reactor_self` de uma máquina com `inventory.yml` configurado. A role instala o Ansible e prepara `~/arc-reactor` na VPS.

Na VPS, crie `~/arc-reactor/host_vars/orca-vps.yml` com os valores reais da máquina. Use `host_vars/orca-vps.example.yml` como modelo. O Git ignora o arquivo de valores reais.

```sh
cd ~/arc-reactor
ansible-playbook -i inventory.local.yml site.yml --tags tg_agents
```

O inventário local usa o usuário da sessão e roda o playbook na própria máquina, sem SSH.

## Roles

| Role | O que faz |
| --- | --- |
| `arc_reactor_self` | Instala Ansible e Git via apt na VPS e clona este repositório em `~/arc-reactor`. Preserva o clone existente e deixa as atualizações a cargo do operador. |
| `ssh_hardening` | SSH só por chave; root sem senha. Valida o arquivo com `sshd -t` antes de trocar. |
| `claude_guard` | Ligado por padrão. Instala o hook `PreToolUse` gerenciado em todas as contas do Claude Code na VPS, inclusive em modo bypass. Libera leitura e o ciclo de PR/issue no `gh`. Bloqueia push em main ou com force, aprovação de PR, mudanças em repo/secret/variable/release/workflow/auth, escrita pelo `gh api` além de comentários, escrita no Slack, escrita no Linear além de comentário e mudança de status, e `rm -rf` da home. Restringe `gcloud`, `gsutil` e `bq` a leitura e bloqueia kubectl, terraform e outras nuvens. Para uma pausa de emergência, use `guard off` conforme o [runbook de emergência](EMERGENCIA.md). |
| `gcloud` | Instala o Google Cloud CLI (`gcloud`) pelo repositório apt do Google. O login é manual, na conta pessoal de quem opera a máquina, e nunca entra no repositório: `gcloud auth login --no-launch-browser`. Também instala o `gcp-prom-query [--project P] <endpoint> [chave=valor ...]`, que consulta o Managed Prometheus (só GET: `query`, `query_range`, `series`, `labels`, `label/<nome>/values`, `metadata`) sem expor o token: o script pega o token do `gcloud` e o passa ao `curl` por stdin, então ele nunca aparece na linha de comando. |
| `orca` | `orca serve` headless como serviço do usuário, preso ao IP da tailnet. Cria `~/repos` e o registra no Orca como workspace de pasta para os agentes despachados, com um `CLAUDE.md` que explica onde clonar e como abrir PRs. |
| `backup` | Backup diário com restic para um Hetzner Storage Box às 03:00 (horário de São Paulo). Guarda 7 diários, 4 semanais e 6 mensais. |
| `whisper` | Transcrição de áudio local: whisper.cpp compilado para a CPU da VPS, modelo `large-v3-turbo` (q5_0) e o comando `transcribe <arquivo>`. O áudio não sai da máquina. |
| `tg_agents` | Instala o bot de `bots/tg-agents/`. Depende do `whisper` para áudio. Ignora os chats dos bots do Orca (eles respondem onde foram acordados). |
| `account_watch` | Instala o vigia de contas de `bots/account-watch/` como serviço do usuário. As contas da rotação ficam em `account_watch_accounts` no `host_vars`. Usa os segredos do Telegram do `tg_agents`. |
| `vault_index` | Busca semântica no vault do Obsidian: servidor de embeddings local (llama.cpp compilado para a CPU da VPS, modelo `bge-m3` q8_0, só em `127.0.0.1`) e o indexador com servidor MCP de `bots/vault-index/`, preso ao IP da tailnet. `--tags vault_embed` aplica só o servidor de embeddings. |
| `deepseek` | Comando `deepseek`: Claude Code apontado para a API compatível com Anthropic do DeepSeek (`deepseek-v4-pro`, `deepseek-flash` como modelo rápido), com config própria em `~/.claude-deepseek`. A chave fica só na VPS em `~/.config/deepseek/env` (`DEEPSEEK_API_KEY=...`, modo 600). Também instala o Pi (binário da release, versão fixa com checksum) com o DeepSeek no `~/.pi/agent/auth.json`, que lê a chave do mesmo arquivo; assim o Orca roda agentes e bots com `--agent pi --model deepseek/deepseek-v4-pro`. O Pi não passa pelo `claude_guard`. |
| `pr_review` | Comando `pr-review --review <link do PR>`: roda `/code-review` (Sonnet, na conta do Orca em `~/.config/pr-review/env`) e posta o review com regra fixa: com bloqueio, só comentários; sem bloqueio, aprova com os nits; PR de infra ou do próprio Samuel só recebe comentário; nunca pede mudanças. A última linha diz a reação do Slack (`:github-changes-requested:`, `:github-approved:`, `:white_check_mark:` ou `:warning:`). Quem chama é o bot do Orca "PR Reviewer" desta VPS, a cada mensagem do canal de reviews que traz link de PR. `PR_REVIEW_DRY_RUN=1` só imprime o review. |

## Bots

| Bot | O que faz |
| --- | --- |
| `bots/tg-agents/` | Bot do Telegram que acompanha os agentes do Orca. Mantém um painel fixado, editado no lugar, e só toca quando um agente precisa de você, termina uma execução longa, para com problema (a última mensagem diz que foi negado ou que não conseguiu, mesmo numa execução curta) ou termina uma execução curta perguntando algo ou deixando coisa pra você. Cada aviso é um resumo curto em português num formato fixo (decisão, esperando você, travou, terminou com pendência pra você ou só acompanhamento), escrito pelo Claude Sonnet via `claude -p` sem ferramentas, na conta do perfil do Claude que o Orca usa; se o resumo falhar o aviso sai com o texto bruto. Responder ao aviso com texto ou áudio manda a mensagem para o agente (áudio é transcrito na VPS); se o Orca já fechou o terminal do agente (só Claude), a resposta o retoma num terminal novo; se só um agente está esperando, nem precisa de reply; os botões escolhem a opção de uma pergunta aberta; `/pausa 60` silencia por uma hora. `/agente <prompt>` dispara um agente Claude novo (chat) em `~/repos`; responder à confirmação fala com ele. `/guard_off [30m]`, `/guard_on` e `/guard_status` controlam o guard (aparecem no menu `/` do Telegram). |
| `bots/account-watch/` | Vigia das contas do Claude. A cada minuto lê o uso de cada conta da rotação (o mesmo endpoint da barra de status do Orca). Quando a conta que o Orca usa chega ao limite, seleciona a conta da rotação com mais folga (`orca account select`); o Orca passa o próximo turno de cada chat para ela, sem perder a conversa. Os chats que pararam com erro depois disso recebem uma mensagem para continuar de onde pararam. Se todas estão no limite, avisa uma vez no Telegram e espera a primeira voltar. Só cuida de chats; não mexe numa conta fora da lista nem decide nada sobre as tarefas. `account-watch --once --dry-run` mostra o que faria. |

## Busca no vault

O `vault-index.service` mantém um índice do vault do Obsidian (que chega pelo Syncthing) em `~/.cache/vault-index/index.db`. Cada nota é quebrada por heading e indexada duas vezes: por embedding (`bge-m3`, local) e por palavra (FTS5, sem acento). A busca junta as duas listas; notas de `05-archive/` pesam metade. Uma nota alterada entra no índice uns 30 s depois de o Syncthing gravá-la, e uma varredura por hora pega o que escapar. O índice não vai para o backup: `vault-index sync --full` o recria a partir do vault (cerca de 2 h nesta CPU).

- Na VPS: `vault-search "consulta"`, `vault-index related "Nota"`, `vault-index stats`.
- Agentes: MCP `vault` (`search_vault`, `related_notes`, `read_note`) em `http://<ip-da-tailnet>:8765/mcp`. O playbook o registra em toda conta do Claude Code da VPS (a padrão e cada perfil do Orca) e no Codex.
- No notebook, registrar uma vez por conta:

  ```sh
  claude mcp add --scope user --transport http vault http://<ip-da-tailnet>:8765/mcp
  codex mcp add vault --url http://<ip-da-tailnet>:8765/mcp
  ```

## Segredos

Nenhum segredo nem valor da máquina fica no repositório. `inventory.yml` e `host_vars/*.yml` são ignorados pelo git; os `*.example*` mostram o formato.

Estes ficam só na VPS e o playbook para se algum estiver faltando:

| Arquivo na VPS | Modo | Conteúdo |
| --- | --- | --- |
| `/root/.config/restic/password` | 0600 | Senha do repositório restic. Guarde uma cópia num gerenciador de senhas: sem ela o backup não abre. |
| `/root/.ssh/storagebox_ed25519` | 0600 | Chave SSH autorizada no Storage Box. |
| `~/.config/telegram/bots.env` | 0600 | Tokens dos bots e ID do dono; formato em `bots/tg-agents/bots.env.example`. |

## Ainda manual

Estas partes da máquina ainda não estão no playbook:

- Tailscale (instalação e login).
- Orca: instalar em `~/.local/bin/orca`, parear o notebook e o celular, contas do Claude.
- Syncthing do vault do Obsidian.
- Docker, Rust, `gh` e demais ferramentas.
