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

## Roles

| Role | O que faz |
| --- | --- |
| `ssh_hardening` | SSH só por chave; root sem senha. Valida o arquivo com `sshd -t` antes de trocar. |
| `claude_guard` | Instala o `claude-guard` como hook `PreToolUse` gerenciado, valendo para toda conta do Claude Code na máquina, inclusive em modo bypass. Bloqueia o que agentes não devem fazer sozinhos: push em main ou com force, `gh pr merge`, PR que não é draft, escrita no Slack, kubectl/terraform/nuvens, `rm -rf` da home. |
| `orca` | `orca serve` headless como serviço do usuário, preso ao IP da tailnet. |
| `backup` | Backup diário com restic para um Hetzner Storage Box às 03:00 (horário de São Paulo). Guarda 7 diários, 4 semanais e 6 mensais. |
| `whisper` | Transcrição de áudio local: whisper.cpp compilado para a CPU da VPS, modelo `large-v3-turbo` (q5_0) e o comando `transcribe <arquivo>`. O áudio não sai da máquina. |
| `tg_agents` | Instala o bot de `bots/tg-agents/`. Depende do `whisper` para áudio. |

## Bots

| Bot | O que faz |
| --- | --- |
| `bots/tg-agents/` | Bot do Telegram que acompanha os agentes do Orca. Mantém um painel fixado, editado no lugar, e só toca quando um agente precisa de você ou termina uma execução longa. Responder ao aviso com texto ou áudio manda a mensagem para o agente (áudio é transcrito na VPS); se só um agente está esperando, nem precisa de reply; os botões escolhem a opção de uma pergunta aberta; `/pausa 60` silencia por uma hora. |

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
