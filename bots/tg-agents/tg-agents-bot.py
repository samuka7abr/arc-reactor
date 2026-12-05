#!/usr/bin/env python3
"""Telegram bot that reports Orca agent sessions on this host and relays replies.

- Polls `orca agent list` and notifies on: new agent (silent), waiting/blocked
  (with the open question and its options as buttons), done (last message).
- A reply to a notification is typed into that agent's terminal (or sent to
  the chat agent). A button press picks that option in the open question.
- Only accepts messages from TELEGRAM_OWNER_ID in a private chat.
"""
import html
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

TOKEN = os.environ["SAMUEL_AGENTS_BOT"].strip().strip("\"'")
OWNER = int(os.environ["TELEGRAM_OWNER_ID"])
ORCA = os.environ.get("ORCA_BIN", os.path.expanduser("~/.local/bin/orca"))
POLL_SECONDS = float(os.environ.get("TG_AGENTS_POLL", "4"))
STATE_DIR = os.path.expanduser("~/.local/state/tg-agents")
API = f"https://api.telegram.org/bot{TOKEN}"

os.makedirs(STATE_DIR, exist_ok=True)
db_lock = threading.Lock()
db = sqlite3.connect(os.path.join(STATE_DIR, "state.sqlite"), check_same_thread=False)
db.executescript(
    """
    create table if not exists msgs (msg_id integer primary key, session text, kind text, pane text, created real);
    create table if not exists kv (k text primary key, v text);
    """
)


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


# ---------- Telegram ----------

def tg(method, http_timeout=40, **params):
    data = json.dumps(params).encode()
    req = urllib.request.Request(f"{API}/{method}", data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=http_timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:300]
        log("telegram error", method, e.code, body)
        return {"ok": False}
    except Exception as e:  # network blips
        log("telegram error", method, repr(e))
        return {"ok": False}


def send(text, reply_markup=None, silent=False, reply_to=None):
    params = {"chat_id": OWNER, "text": text[:4000], "parse_mode": "HTML",
              "disable_web_page_preview": True, "disable_notification": silent}
    if reply_markup:
        params["reply_markup"] = reply_markup
    if reply_to:
        params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    r = tg("sendMessage", **params)
    return r.get("result", {}).get("message_id") if r.get("ok") else None


def remember(msg_id, agent):
    if not msg_id:
        return
    with db_lock:
        db.execute("insert or replace into msgs values (?,?,?,?,?)",
                   (msg_id, agent["orcaSessionId"], agent.get("kind"), agent.get("paneKey") or "", time.time()))
        db.execute("delete from msgs where created < ?", (time.time() - 14 * 86400,))
        db.commit()


def lookup(msg_id):
    with db_lock:
        row = db.execute("select session, kind, pane from msgs where msg_id=?", (msg_id,)).fetchone()
    return row


# ---------- Orca ----------

def orca(*args, timeout=30):
    env = dict(os.environ, XDG_RUNTIME_DIR=f"/run/user/{os.getuid()}")
    p = subprocess.run([ORCA, *args, "--json"], capture_output=True, text=True, timeout=timeout, env=env)
    try:
        out = json.loads(p.stdout or "{}")
    except json.JSONDecodeError:
        out = {}
    if p.returncode != 0 and not out.get("result"):
        raise RuntimeError((p.stderr or p.stdout).strip()[:300])
    return out.get("result", {})


def list_agents():
    return orca("agent", "list").get("agents", [])


def terminal_for(pane):
    if not pane or ":" not in pane:
        return None
    tab, leaf = pane.split(":", 1)
    for t in orca("terminal", "list").get("terminals", []):
        if t.get("tabId") == tab and t.get("leafId") == leaf:
            return t
    return None


def screen(handle):
    env = dict(os.environ, XDG_RUNTIME_DIR=f"/run/user/{os.getuid()}")
    p = subprocess.run([ORCA, "terminal", "read", "--terminal", handle], capture_output=True, text=True, timeout=30, env=env)
    text = p.stdout
    # drop the header block (handle:, status:, cursor lines)
    parts = text.split("\n\n", 1)
    return parts[1] if len(parts) == 2 and parts[0].startswith("handle:") else text


OPT_RE = re.compile(r"^\s*(?:❯\s*)?(\d+)\.\s+(.+?)\s*$")
SEP_RE = re.compile(r"^[─━-]{20,}$")


def parse_menu(scr):
    """Return (question_text, [(n, label)], type_something_n) for an open AskUserQuestion menu."""
    lines = scr.rstrip().splitlines()
    end = None
    for i in range(len(lines) - 1, -1, -1):
        if "Enter to select" in lines[i]:
            end = i
            break
    if end is None:
        return None
    start = 0
    for i in range(end, -1, -1):
        if lines[i].lstrip().startswith(("☐", "☒", "✔")):
            start = i
            break
    block = lines[start:end]
    opts, question, type_n = [], [], None
    for ln in block:
        if SEP_RE.match(ln.strip()):
            continue
        m = OPT_RE.match(ln)
        if m:
            n, label = int(m.group(1)), m.group(2)
            if label.lower().startswith("type something"):
                type_n = n
            elif label.lower().startswith("chat about this"):
                continue
            else:
                opts.append((n, label))
        elif not opts:
            question.append(ln.strip())
    q = "\n".join(x for x in question if x)
    return (q, opts, type_n) if opts else None


def tail_screen(scr, n=18):
    lines = [l for l in scr.rstrip().splitlines() if not SEP_RE.match(l.strip())]
    return "\n".join(lines[-n:])


# ---------- formatting ----------

def esc(s):
    return html.escape(s or "", quote=False)


def header(a, icon):
    title = a.get("title") or "(sem título)"
    return f"{icon} <b>{esc(a.get('workspace') or a.get('repo') or '?')}</b> · {esc(title)}"


# ---------- watcher ----------

class Watcher:
    def __init__(self):
        self.states = {}       # session -> state
        self.menu_sig = {}     # session -> signature of last notified menu/screen
        self.first = True

    def tick(self):
        agents = list_agents()
        seen = set()
        for a in agents:
            sid = a["orcaSessionId"]
            seen.add(sid)
            st = a.get("state")
            prev = self.states.get(sid)
            self.states[sid] = st
            if self.first:
                continue
            if prev is None:
                remember(send(header(a, "▶️") + f"\n<i>{esc(a.get('agent'))} começou</i>", silent=True), a)
            if st in ("waiting", "blocked"):
                self.notify_waiting(a, prev)
            elif st == "done" and prev != "done":
                self.menu_sig.pop(sid, None)
                msg = a.get("lastAssistantMessage") or "(sem mensagem final)"
                if len(msg) > 3000:
                    msg = msg[:3000] + "…"
                remember(send(header(a, "✅") + "\n\n" + esc(msg) + "\n\n<i>Responda para continuar.</i>"), a)
            elif st == "working":
                self.menu_sig.pop(sid, None)
        for sid in list(self.states):
            if sid not in seen:
                self.states.pop(sid, None)
                self.menu_sig.pop(sid, None)
        self.first = False

    def notify_waiting(self, a, prev):
        sid = a["orcaSessionId"]
        menu, scr = None, ""
        if a.get("kind") == "terminal":
            t = terminal_for(a.get("paneKey"))
            if t:
                scr = screen(t["handle"])
                menu = parse_menu(scr)
        sig = repr(menu) if menu else (a.get("lastAssistantMessage") or tail_screen(scr, 6))
        if self.menu_sig.get(sid) == sig and prev in ("waiting", "blocked"):
            return
        self.menu_sig[sid] = sig
        if menu:
            q, opts, type_n = menu
            short = sid.split("-")[0]
            kb = {"inline_keyboard": [[{"text": f"{n}. {label}"[:60], "callback_data": f"o:{short}:{n}"}] for n, label in opts]}
            extra = "\n\n<i>Toque numa opção" + (" ou responda com texto." if type_n else ".") + "</i>"
            remember(send(header(a, "⏸️") + "\n\n" + esc(q) + extra, reply_markup=kb), a)
        else:
            body = a.get("lastAssistantMessage") or tail_screen(scr)
            remember(send(header(a, "⏸️") + " <b>precisa de você</b>\n\n<pre>" + esc(body[-3000:]) + "</pre>\n<i>Responda para mandar ao agente.</i>"), a)

    def run(self):
        while True:
            try:
                self.tick()
            except Exception as e:
                log("watch error", repr(e))
            time.sleep(POLL_SECONDS)


# ---------- inbound ----------

def deliver_text(session, kind, pane, text):
    if kind == "chat":
        orca("agent", "send", f"orca_session_id:{session}", "--text", text)
        return "enviado"
    t = terminal_for(pane)
    if not t:
        return "terminal do agente não está aberto"
    handle = t["handle"]
    menu = parse_menu(screen(handle))
    if menu:
        _, _, type_n = menu
        if type_n is None:
            return "o agente está numa pergunta sem opção de texto; use os botões"
        orca("terminal", "send", "--terminal", handle, "--text", str(type_n))
        time.sleep(0.6)
    orca("terminal", "send", "--terminal", handle, "--text", text, "--enter")
    return "enviado"


def session_by_short(short):
    for a in list_agents():
        if a["orcaSessionId"].startswith(short):
            return a
    return None


def handle_update(u, watcher):
    if "callback_query" in u:
        cq = u["callback_query"]
        if cq.get("from", {}).get("id") != OWNER:
            return
        try:
            _, short, n = cq["data"].split(":")
            a = session_by_short(short)
            t = terminal_for(a.get("paneKey")) if a else None
            if not t:
                tg("answerCallbackQuery", callback_query_id=cq["id"], text="Agente não encontrado")
                return
            menu = parse_menu(screen(t["handle"]))
            if not menu or int(n) not in [o[0] for o in menu[1]]:
                tg("answerCallbackQuery", callback_query_id=cq["id"], text="Essa pergunta não está mais aberta")
                return
            orca("terminal", "send", "--terminal", t["handle"], "--text", n)
            label = dict(menu[1]).get(int(n), n)
            tg("answerCallbackQuery", callback_query_id=cq["id"], text=f"Escolhido: {label}"[:190])
            m = cq.get("message", {})
            tg("editMessageReplyMarkup", chat_id=OWNER, message_id=m.get("message_id"), reply_markup={"inline_keyboard": []})
            send(f"→ <b>{esc(label)}</b>", silent=True, reply_to=m.get("message_id"))
            watcher.menu_sig.pop(a["orcaSessionId"], None)
        except Exception as e:
            log("callback error", repr(e))
            tg("answerCallbackQuery", callback_query_id=cq["id"], text="Erro, veja o log")
        return

    m = u.get("message")
    if not m or m.get("from", {}).get("id") != OWNER or m.get("chat", {}).get("type") != "private":
        return
    text = (m.get("text") or "").strip()
    if text in ("/start", "/help"):
        send("Eu aviso sobre os agentes do Orca nesta VPS.\n• Responda um aviso para mandar texto ao agente.\n• Toque nos botões para escolher opções.\n• /agentes lista o que está rodando.")
        return
    if text == "/agentes":
        rows = [f"• {esc(a.get('workspace'))} · {esc(a.get('title') or '?')} — <b>{a.get('state')}</b>" for a in list_agents()]
        send("\n".join(rows) or "Nenhum agente.")
        return
    rt = m.get("reply_to_message")
    if not rt:
        send("Responda (reply) a um aviso para mandar ao agente.", silent=True)
        return
    if not text:
        send("Por enquanto só texto. Áudio chega junto com o bot de tarefas.", silent=True)
        return
    row = lookup(rt["message_id"])
    if not row:
        send("Não sei de qual agente é esse aviso.", silent=True)
        return
    try:
        res = deliver_text(*row, text)
        watcher.menu_sig.pop(row[0], None)
    except Exception as e:
        res = f"erro: {e}"
    send(f"<i>{esc(res)}</i>", silent=True, reply_to=m["message_id"])


def inbound(watcher):
    offset = None
    with db_lock:
        r = db.execute("select v from kv where k='offset'").fetchone()
    if r:
        offset = int(r[0])
    while True:
        params = {"timeout": 30, "allowed_updates": ["message", "callback_query"]}
        if offset:
            params["offset"] = offset
        res = tg("getUpdates", http_timeout=45, **params)
        if not res.get("ok"):
            time.sleep(5)
            continue
        for u in res.get("result", []):
            offset = u["update_id"] + 1
            with db_lock:
                db.execute("insert or replace into kv values ('offset', ?)", (str(offset),))
                db.commit()
            try:
                handle_update(u, watcher)
            except Exception as e:
                log("update error", repr(e))


def main():
    w = Watcher()
    threading.Thread(target=w.run, daemon=True).start()
    log("tg-agents-bot up")
    inbound(w)


if __name__ == "__main__":
    main()
