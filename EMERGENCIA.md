# Emergência do guard do Claude

Só o Samuel aciona o switch do guard. Numa urgência, siga esta ordem.

1. No bot do Telegram, mande `/guard off 30m`.
2. Sem Telegram, entre na VPS por SSH ou abra um terminal do Orca no ambiente `netcup`. Rode `sudo guard off 30m`.
3. Como último recurso, rode na VPS o comando abaixo. Ele remove o hook gerenciado até a reinstalação.

   ```sh
   cd ~/arc-reactor && git pull && ansible-playbook -i inventory.local.yml site.yml --tags claude_guard -e claude_guard_enabled=false
   ```

Nos passos 1 e 2, o guard volta sozinho ao fim do prazo. Para religar antes, mande `/guard on` no Telegram ou rode `sudo guard on` na VPS. Se você usou o passo 3, reinstale o hook.

```sh
cd ~/arc-reactor
ansible-playbook -i inventory.local.yml site.yml --tags claude_guard -e claude_guard_enabled=true
```

O log das pausas pelo switch fica em `/var/log/claude-guard/break-glass.log`. Consulte-o na VPS com `sudo tail -n 20 /var/log/claude-guard/break-glass.log`.

O Codex não passa pelo hook do Claude.
