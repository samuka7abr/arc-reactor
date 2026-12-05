# arc-reactor

Configuração da VPS sempre ligada que roda agentes de IA pelo Orca, e os bots que conversam com ela.

A máquina é uma Netcup VPS (Debian 13) acessível só pela tailnet do Tailscale. Nada aqui expõe porta pública além do SSH por chave.

## O que tem aqui

| Caminho | Onde fica na VPS | O que faz |
| --- | --- | --- |
| `vps/ssh/00-hardening.conf` | `/etc/ssh/sshd_config.d/` | SSH só por chave; root sem senha. |
| `vps/claude/managed-settings.json` | `/etc/claude-code/` | Liga o `claude-guard` como hook `PreToolUse` para toda conta do Claude Code na máquina, inclusive em modo bypass. |
| `vps/claude/claude-guard` | `/usr/local/bin/` | Bloqueia o que agentes não devem fazer sozinhos: push em main ou com force, `gh pr merge`, PR que não é draft, escrita no Slack, kubectl/terraform/nuvens, `rm -rf` da home. |
| `vps/orca/orca.service.tmpl` | `~/.config/systemd/user/orca.service` | `orca serve` headless, preso ao IP da tailnet. |
| `vps/backup/` | `/usr/local/sbin/`, `/etc/systemd/system/`, `/etc/`, `/root/.ssh/config` | Backup diário com restic para um Hetzner Storage Box às 03:00 (horário de São Paulo). Guarda 7 diários, 4 semanais e 6 mensais. |
| `bots/tg-agents/` | `~/.local/bin/tg-agents-bot`, `~/.config/systemd/user/` | Bot do Telegram que acompanha os agentes do Orca. Mantém um painel fixado, editado no lugar, e só toca quando um agente precisa de você ou termina uma execução longa. Responder ao aviso manda o texto para o agente; os botões escolhem a opção de uma pergunta aberta; `/pausa 60` silencia por uma hora. |

## Segredos

Nenhum segredo fica no repositório. Cada arquivo `*.example` mostra o formato do arquivo real e onde ele fica na VPS:

- `config.env.example`: valores da máquina (IP da tailnet, Storage Box) usados para gerar os `*.tmpl`.
- `bots/tg-agents/bots.env.example`: tokens dos bots e o ID do dono no Telegram.
- `vps/backup/restic.env.example`: repositório e arquivo de senha do restic.

## Gerar um `*.tmpl`

```sh
cp config.env.example config.env   # preencha
set -a; . ./config.env; set +a
envsubst '${TAILNET_IP}' < vps/orca/orca.service.tmpl > orca.service
envsubst '${STORAGEBOX_HOST} ${STORAGEBOX_USER}' < vps/backup/storagebox.ssh_config.tmpl > storagebox.ssh_config
```
