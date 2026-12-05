#!/usr/bin/env python3
"""Telegram bot that reports Orca agent sessions on this host and relays replies.

- Keeps one pinned board message, edited in place, with one line per agent.
- Pings only when an agent needs you (waiting/blocked, with the open question
  and its options as buttons), when a long run finishes (>= DONE_MIN_SECONDS),
  and when a short run stops because its last message says it got stuck.
- A reply to a ping is typed into that agent's terminal (or sent to the chat
  agent). If Orca already closed that terminal, the agent is resumed in a new
  one (Claude only) and the reply becomes its next message. A button press
  picks that option in the open question.
- /pausa <min> makes every ping silent for a while.
- Only accepts messages from TELEGRAM_OWNER_ID in a private chat.
"""
import glob
import html
import json
import os
import pathlib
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
WAITING_SETTLE_SECONDS = float(os.environ.get("TG_AGENTS_WAIT_SETTLE", "10"))
DONE_MIN_SECONDS = float(os.environ.get("TG_AGENTS_DONE_MIN", "300"))
BOARD_MIN_INTERVAL = float(os.environ.get("TG_AGENTS_BOARD_EVERY", "8"))
BOARD_HIDE_DONE_AFTER = float(os.environ.get("TG_AGENTS_HIDE_DONE", str(2 * 3600)))
STATE_DIR = os.path.expanduser("~/.local/state/tg-agents")
TRANSCRIBE = os.environ.get("TRANSCRIBE_BIN", "/usr/local/bin/transcribe")
RESUME_READY_SECONDS = float(os.environ.get("TG_AGENTS_RESUME_WAIT", "45"))
IDENTITIES_DB = os.path.expanduser("~/.config/orca/agent-hooks/agent-identities.db")
CLAUDE_PROJECTS = os.path.expanduser("~/.claude/projects")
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
        if "not modified" not in body:
            log("telegram error", method, e.code, body)
        return {"ok": False, "description": body}
    except Exception as e:  # network blips
        log("telegram error", method, repr(e))
        return {"ok": False}


def kv_get(k, default=None):
    with db_lock:
        r = db.execute("select v from kv where k=?", (k,)).fetchone()
    return r[0] if r else default


def kv_set(k, v):
    with db_lock:
        db.execute("insert or replace into kv values (?, ?)", (k, str(v)))
        db.commit()


def paused():
    return time.time() < float(kv_get("pause_until", "0"))


def send(text, reply_markup=None, silent=False, reply_to=None):
    params = {"chat_id": OWNER, "text": text[:4000], "parse_mode": "HTML",
              "disable_web_page_preview": True, "disable_notification": silent or paused()}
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
    if out.get("ok") is False or (p.returncode != 0 and not out.get("result")):
        err = out.get("error") or {}
        raise OrcaError(err.get("code") or "orca_error",
                        (err.get("message") or p.stderr or p.stdout or "").strip()[:300])
    return out.get("result", {})


class OrcaError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(f"{code}: {message}")
        self.code = code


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
    """Return (question_text, [(n, label, description)], type_something_n) for an open AskUserQuestion menu."""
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
    in_option = False
    for ln in block:
        if SEP_RE.match(ln.strip()):
            in_option = False
            continue
        m = OPT_RE.match(ln)
        if m:
            n, label = int(m.group(1)), m.group(2)
            in_option = False
            if label.lower().startswith("type something"):
                type_n = n
            elif label.lower().startswith("chat about this"):
                continue
            else:
                opts.append([n, label, ""])
                in_option = True
        elif not opts:
            question.append(ln.strip())
        elif in_option and ln.strip():
            opts[-1][2] = (opts[-1][2] + " " + ln.strip()).strip()
    q = "\n".join(x for x in question if x)
    return (q, [tuple(o) for o in opts], type_n) if opts else None


def question_context(session):
    """Text the agent wrote right before its open question (same turn), if any."""
    try:
        entries = orca("agent", "read", f"orca_session_id:{session}", "--limit", "8").get("entries", [])
    except Exception as e:
        log("context error", repr(e))
        return ""
    texts, first = [], True
    for e in reversed(entries):
        if e.get("role") != "assistant":
            break
        tools = [t.get("name") for t in (e.get("tools") or [])]
        if not first and "AskUserQuestion" in tools:
            break
        if (e.get("text") or "").strip():
            texts.append(e["text"].strip())
            if len(texts) == 2:
                break
        first = False
    return "\n\n".join(reversed(texts))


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

STATE_ICON = {"waiting": "⏸️", "blocked": "⏸️", "working": "🔄", "done": "✅"}
STATE_ORDER = {"waiting": 0, "blocked": 0, "working": 1, "done": 2}


def clip(s, n):
    s = (s or "").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def hhmm(ts):
    return time.strftime("%H:%M", time.localtime(ts))


def minutes(sec):
    m = int(sec // 60)
    return f"{m} min" if m < 60 else f"{m // 60}h{m % 60:02d}"


# Phrases (English and Portuguese) that say an agent stopped because it got stuck.
# Only the start of its final message is searched: that is where it states the outcome.
STUCK_HEAD_CHARS = 600
STUCK_RES = [re.compile(p, re.I) for p in (
    r"permission.{0,40}denied|denied.{0,40}permission",  # also "permission denied"
    r"(?:been|was|were) denied|denied (?:my|the|by)",
    r"don.?t ask|dontask",                               # permission mode that denies tool calls
    r"blocked by",                                       # claude-guard hook says "blocked"
    r"\bI (?:couldn.?t|could not)\b",
    r"\bI (?:can.?t|cannot) proceed\b",
    r"\bunable to\b",
    r"\bn[ãa]o consegui\b",
    r"\bn[ãa]o foi poss[íi]vel\b",
    r"\bbloquead",
    r"\bnegad",
    r"\bsem permiss[ãa]o\b",
)]


def looks_stuck(msg):
    """True when the start of an agent's final message says it could not do the job."""
    head = (msg or "").strip()[:STUCK_HEAD_CHARS]
    return any(rx.search(head) for rx in STUCK_RES)


def done_text(a, run_seconds, stuck):
    """Ping text for a stopped agent: ✅ for a normal finish, ⚠️ when it says it got stuck."""
    msg = clip(a.get("lastAssistantMessage") or "(sem mensagem final)", 700)
    took = f" <i>({minutes(run_seconds)})</i>" if run_seconds is not None and run_seconds >= 60 else ""
    head = header(a, "⚠️") + " — <b>parou com problema</b>" if stuck else header(a, "✅")
    return head + took + "\n\n" + esc(msg) + "\n\n<i>Responda para continuar.</i>"


class Watcher:
    def __init__(self):
        self.states = {}       # session -> state
        self.since = {}        # session -> when it entered its current state
        self.run_start = {}    # session -> when its current run started (done/new -> working)
        self.agents = {}       # session -> last agent record
        self.menu_sig = {}     # session -> signature of last notified menu/screen
        self.quiet_until = {}  # session -> no waiting pings until (we are typing into it)
        self.engaged = set()   # sessions you just answered: always report their next stop
        self.stuck_sent = {}   # session -> final message already pinged as stuck
        self.resuming = set()  # session ids and pane keys of agents being resumed: no pings meanwhile
        self.first = True
        self.board_text = None
        self.board_at = 0.0

    def tick(self):
        now = time.time()
        agents = list_agents()
        seen = set()
        for a in agents:
            sid = a["orcaSessionId"]
            seen.add(sid)
            self.agents[sid] = a
            st = a.get("state")
            prev = self.states.get(sid)
            if st != prev:
                self.states[sid] = st
                self.since[sid] = now
                if st == "working" and prev in (None, "done"):
                    self.run_start[sid] = now
            if self.first or sid in self.resuming or a.get("paneKey") in self.resuming:
                continue
            if st in ("waiting", "blocked"):
                self.notify_waiting(a, prev)
            elif st == "done" and prev != "done":
                self.menu_sig.pop(sid, None)
                started = self.run_start.pop(sid, None)
                engaged = sid in self.engaged
                self.engaged.discard(sid)
                self.notify_done(a, started, engaged, now)
            elif st == "working":
                self.menu_sig.pop(sid, None)
        for sid in list(self.states):
            if sid not in seen:
                for d in (self.states, self.since, self.run_start, self.agents, self.menu_sig,
                          self.quiet_until, self.stuck_sent):
                    d.pop(sid, None)
        self.first = False
        self.update_board(now)

    def board(self, now=None):
        now = now or time.time()
        rows = []
        for sid, a in self.agents.items():
            st = self.states.get(sid)
            if st == "done" and now - self.since.get(sid, now) > BOARD_HIDE_DONE_AFTER:
                continue
            rows.append((STATE_ORDER.get(st, 3), -self.since.get(sid, now), sid, a, st))
        rows.sort()
        need = sum(1 for r in rows if r[0] == 0)
        work = sum(1 for r in rows if r[0] == 1)
        head = f"📋 <b>Agentes</b> · {need} precisam de você · {work} trabalhando"
        lines = []
        for _, _, sid, a, st in rows:
            ws = clip(a.get("workspace") or a.get("repo") or "?", 18)
            title = clip(a.get("title") or "(sem título)", 38)
            lines.append(f"{STATE_ICON.get(st, '•')} <b>{esc(ws)}</b> · {esc(title)} <i>{hhmm(self.since.get(sid, now))}</i>")
        body, shown = [], 0
        for ln in lines:
            if len(head) + sum(len(x) + 1 for x in body) + len(ln) > 3800:
                break
            body.append(ln)
            shown += 1
        if shown < len(lines):
            body.append(f"<i>+{len(lines) - shown} agentes</i>")
        pause = f"\n🔕 pausado até {hhmm(float(kv_get('pause_until', '0')))}" if paused() else ""
        return head + pause + "\n\n" + ("\n".join(body) if body else "<i>Nenhum agente.</i>")

    def update_board(self, now, force=False):
        text = self.board(now)
        if text == self.board_text and not force:
            return
        if not force and now - self.board_at < BOARD_MIN_INTERVAL:
            return
        board_id = kv_get("board_id")
        ok = False
        if board_id:
            r = tg("editMessageText", chat_id=OWNER, message_id=int(board_id), text=text,
                   parse_mode="HTML", disable_web_page_preview=True)
            ok = r.get("ok") or "not modified" in r.get("description", "")
        if not ok:
            if board_id:
                tg("unpinChatMessage", chat_id=OWNER, message_id=int(board_id))
            r = tg("sendMessage", chat_id=OWNER, text=text, parse_mode="HTML",
                   disable_web_page_preview=True, disable_notification=True)
            if r.get("ok"):
                mid = r["result"]["message_id"]
                kv_set("board_id", mid)
                tg("pinChatMessage", chat_id=OWNER, message_id=mid, disable_notification=True)
                ok = True
        if ok:
            self.board_text, self.board_at = text, now

    def notify_done(self, a, started, engaged, now):
        """Ping when an agent stops: long runs and answered agents always, short runs only if stuck."""
        sid = a["orcaSessionId"]
        msg = a.get("lastAssistantMessage")
        stuck = looks_stuck(msg)
        long_run = started is not None and now - started >= DONE_MIN_SECONDS
        # A flapping state must not ping twice for the same stuck message.
        if not (engaged or long_run or (stuck and self.stuck_sent.get(sid) != msg)):
            return
        if stuck:
            self.stuck_sent[sid] = msg
        remember(send(done_text(a, None if started is None else now - started, stuck)), a)

    def notify_waiting(self, a, prev):
        sid = a["orcaSessionId"]
        if time.time() < self.quiet_until.get(sid, 0):
            return
        menu, scr = None, ""
        if a.get("kind") == "terminal":
            t = terminal_for(a.get("paneKey"))
            if t:
                scr = screen(t["handle"])
                menu = parse_menu(scr)
        if not menu:
            # Orca can flash "waiting" between a tool result and the next step.
            # Without an open question, ping only if the agent is visibly idle
            # and has stayed waiting for a couple of polls.
            if "esc to interrupt" in scr:
                return
            if time.time() - self.since.get(sid, time.time()) < WAITING_SETTLE_SECONDS:
                return
        sig = repr(menu) if menu else (a.get("lastAssistantMessage") or tail_screen(scr, 6))
        if self.menu_sig.get(sid) == sig and prev in ("waiting", "blocked"):
            return
        self.menu_sig[sid] = sig
        if menu:
            q, opts, type_n = menu
            short = sid.split("-")[0]
            kb = {"inline_keyboard": [[{"text": f"{n}. {label}"[:60], "callback_data": f"o:{short}:{n}"}] for n, label, _ in opts]}
            ctx = question_context(sid)
            parts = [header(a, "⏸️")]
            if ctx:
                parts.append(esc(clip(ctx, 1500)))
            q = re.sub(r"^[☐☒✔]\s*\S.*\n", "", q)  # drop the tab chip line ("☐ Ambiente")
            opt_lines = "\n".join(f"<b>{n}.</b> {esc(label)}" + (f" — <i>{esc(clip(desc, 200))}</i>" if desc else "")
                                  for n, label, desc in opts)
            parts.append(f"<b>{esc(clip(q, 600))}</b>\n{opt_lines}")
            parts.append("<i>Toque numa opção" + (" ou responda com texto para pedir detalhes ou dar outra resposta." if type_n else ".") + "</i>")
            remember(send("\n\n".join(parts)[:4000], reply_markup=kb), a)
        else:
            msg = a.get("lastAssistantMessage")
            body = esc(clip(msg, 600)) if msg else "<pre>" + esc(tail_screen(scr, 8)[-800:]) + "</pre>"
            remember(send(header(a, "⏸️") + "\n" + body + "\n<i>Responda para mandar ao agente.</i>"), a)

    def answered(self, sid):
        """You just sent this agent something: let the typing settle, then report its next stop."""
        self.menu_sig.pop(sid, None)
        self.quiet_until[sid] = time.time() + 10
        self.engaged.add(sid)

    def run(self):
        while True:
            try:
                self.tick()
            except Exception as e:
                log("watch error", repr(e))
            time.sleep(POLL_SECONDS)


# ---------- inbound ----------

def deliver_text(session, kind, pane, text, watcher=None):
    if kind == "chat":
        orca("agent", "send", f"orca_session_id:{session}", "--text", text)
        return "enviado"
    t = live_terminal(session, pane)
    if not t:
        return resume_agent(session, text, watcher)
    handle = t["handle"]
    scr = screen(handle)
    menu = parse_menu(scr)
    if menu:
        # Orca refuses text+Enter in one send while a question is open: pick
        # "Type something", type the text, then press Enter in a separate send.
        # Its digit only moves the cursor there; once focused, a digit is typed as text.
        _, _, type_n = menu
        if type_n is None:
            return "o agente está numa pergunta sem opção de texto; use os botões"
        focused = re.search(rf"^\s*❯\s*{type_n}\.", scr, re.M)
        type_text(handle, text, select=None if focused else str(type_n))
        return "enviado"
    try:
        orca("terminal", "send", "--terminal", handle, "--text", text, "--enter")
    except OrcaError as e:
        if e.code != "agent_prompt_blocked":
            raise
        type_text(handle, text)
    return "enviado"


def type_text(handle, text, select=None):
    if select:
        orca("terminal", "send", "--terminal", handle, "--text", select)
        time.sleep(0.5)
    flat = " ".join(text.split())  # a raw newline would submit early
    orca("terminal", "send", "--terminal", handle, "--text", flat)
    time.sleep(0.4)
    orca("terminal", "send", "--terminal", handle, "--enter")


# ---------- resume a closed agent ----------

UUID_RE = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.I)
# Footer hints only Claude's input screen prints (a shell prompt can also start with "❯").
CLAUDE_FOOTER_HINTS = ("? for shortcuts", "bypass permissions on", "accept edits on", "plan mode on", "to cycle)")
CLAUDE_DIALOG_HINTS = ("Enter to select", "Enter to confirm")  # a question or dialog is open
CLAUDE_BUSY_HINTS = ("esc to interrupt",) + CLAUDE_DIALOG_HINTS


def live_terminal(session, pane):
    """The agent's open terminal: its alert's pane, else the one it was resumed into."""
    for p in (pane, kv_get(f"resumed:{session}")):
        t = terminal_for(p)
        if t:
            return t
    for a in list_agents():  # resumed some other way (e.g. by hand): same Orca session, new pane
        if a["orcaSessionId"] == session:
            t = terminal_for(a.get("paneKey"))
            if t:
                return t
    return None


def provider_links(session):
    """[(agent, provider_session_id)] Orca linked to this Orca session, newest first. Read-only."""
    try:
        con = sqlite3.connect(pathlib.Path(IDENTITIES_DB).as_uri() + "?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return []
    try:
        return con.execute("select agent, provider_session_id from provider_links "
                           "where orca_session_id=? order by rowid desc", (session,)).fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()


def claude_transcript(provider_id):
    """Path of Claude's transcript for a provider session id (newest if several projects have it)."""
    if not UUID_RE.match(provider_id or ""):
        return None
    files = glob.glob(os.path.join(glob.escape(CLAUDE_PROJECTS), "*", provider_id + ".jsonl"))
    return max(files, key=os.path.getmtime) if files else None


def transcript_info(path):
    """(cwd, title) from a Claude transcript; either may be None.

    `claude --resume` only finds a session from the project it was started in, and the
    project folder name is the start directory with every non-alphanumeric turned into "-".
    So prefer the cwd that matches the folder; Bash `cd`s can leave later entries elsewhere.
    """
    cwds, title = [], None
    with open(path, errors="replace") as f:
        for line in f:
            if '"cwd"' not in line and '"aiTitle"' not in line:
                continue
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(e, dict):
                continue
            if isinstance(e.get("cwd"), str) and e["cwd"]:
                cwds.append(e["cwd"])
            if isinstance(e.get("aiTitle"), str) and e["aiTitle"].strip():
                title = e["aiTitle"].strip()
    slug = os.path.basename(os.path.dirname(path))
    start = [c for c in cwds if re.sub(r"[^a-zA-Z0-9]", "-", c) == slug]
    return (start or cwds or [None])[-1], title


def claude_ready(scr):
    """True when Claude sits idle at its input prompt: no run, question or dialog on screen."""
    if any(h in scr for h in CLAUDE_BUSY_HINTS):
        return False
    tail = [l for l in scr.splitlines() if l.strip() and not SEP_RE.match(l.strip())][-6:]
    return any(h in l for l in tail for h in CLAUDE_FOOTER_HINTS)


def resume_agent(session, text, watcher=None):
    """Open a terminal that resumes a closed agent and send it `text`; returns the reply for Samuel."""
    links = provider_links(session)
    claude_ids = [pid for agent, pid in links if agent == "claude"]
    if not claude_ids:
        if links:
            return f"retomar agente do {links[0][0]} ainda não é suportado"
        return "terminal do agente não está aberto e não achei a sessão dele no Orca para retomar"
    found = [(claude_transcript(pid), pid) for pid in claude_ids]
    found = [(path, pid) for path, pid in found if path]
    if not found:
        return "terminal do agente não está aberto e a transcrição do Claude não foi encontrada"
    path, pid = max(found, key=lambda f: os.path.getmtime(f[0]))
    cwd, title = transcript_info(path)
    if not cwd:
        return "terminal do agente não está aberto e a transcrição não diz em qual pasta ele rodava"
    if not os.path.isdir(cwd):
        return f"terminal do agente não está aberto e a pasta {cwd} não existe mais"
    muted = [session]
    if watcher:
        watcher.resuming.add(session)
    try:
        try:
            res = orca("terminal", "create", "--worktree", f"path:{cwd}", "--title",
                       (title or "retomado").lstrip("-")[:60],
                       "--command", f"claude --resume {pid} --dangerously-skip-permissions", timeout=60)
        except OrcaError as e:
            if e.code == "selector_not_found":
                return f"a pasta {cwd} não está registrada como workspace no Orca; abra o terminal do agente à mão"
            raise
        term = res.get("terminal") or {}
        handle = term.get("handle")
        if not handle:
            return "o Orca não devolveu o terminal novo"
        new_pane = pane_key(term) or next((pane_key(t) for t in orca("terminal", "list").get("terminals", [])
                                           if t.get("handle") == handle), None)
        if new_pane:
            muted.append(new_pane)
            if watcher:
                watcher.resuming.add(new_pane)
        log("resume", session, "->", handle, new_pane)
        last, ok, deadline = "", 0, time.time() + RESUME_READY_SECONDS
        while ok < 2 and time.time() < deadline:  # ready on two polls in a row: the TUI is mounted
            time.sleep(1)
            try:
                last = screen(handle)
            except Exception as e:
                log("resume screen error", repr(e))
                continue
            if "No conversation found" in last:
                return "abri um terminal, mas o Claude não achou a conversa para retomar"
            ok = ok + 1 if claude_ready(last) else 0
        if ok < 2:
            hint = " (ele abriu uma pergunta no terminal)" if any(h in last for h in CLAUDE_DIALOG_HINTS) else ""
            return f"abri o terminal do agente, mas o Claude não ficou pronto a tempo{hint}; a mensagem não foi enviada"
        type_text(handle, text)
        # After a long idle gap Claude asks (summary or full session?) before it runs the first message.
        note = ""
        for _ in range(4):
            time.sleep(1)
            try:
                last = screen(handle)
            except Exception as e:
                log("resume screen error", repr(e))
                continue
            if "esc to interrupt" in last:
                break
            if any(h in last for h in CLAUDE_DIALOG_HINTS):
                note = "; o Claude abriu uma pergunta antes de rodar (por exemplo, retomar por resumo): responda no terminal"
                break
        if new_pane:
            kv_set(f"resumed:{session}", new_pane)  # replies to the old alerts reach the new terminal
            for _ in range(5):
                new = next((a["orcaSessionId"] for a in list_agents() if a.get("paneKey") == new_pane), None)
                if new:
                    if new != session and watcher:
                        watcher.answered(new)  # Orca gave the resumed run a new session id
                    break
                time.sleep(1)
        return "agente retomado e mensagem enviada" + note
    finally:
        if watcher:
            watcher.resuming.difference_update(muted)


def pane_key(term):
    return f"{term['tabId']}:{term['leafId']}" if term.get("tabId") and term.get("leafId") else None


def transcribe_voice(m):
    """Download a Telegram voice/audio message and transcribe it locally with whisper.cpp."""
    f = m.get("voice") or m.get("audio")
    info = tg("getFile", file_id=f["file_id"])
    if not info.get("ok"):
        raise RuntimeError("getFile failed")
    url = f"https://api.telegram.org/file/bot{TOKEN}/{info['result']['file_path']}"
    tg("sendChatAction", chat_id=OWNER, action="typing")
    # Keep the last day of audio under ~/.cache (outside the backup) to debug transcriptions.
    keep = os.path.expanduser("~/.cache/tg-agents/audio")
    os.makedirs(keep, mode=0o700, exist_ok=True)
    for old in os.listdir(keep):
        if time.time() - os.path.getmtime(os.path.join(keep, old)) > 86400:
            os.remove(os.path.join(keep, old))
    path = os.path.join(keep, time.strftime("%Y%m%d-%H%M%S") + os.path.splitext(info["result"]["file_path"])[1])
    with urllib.request.urlopen(url, timeout=60) as r, open(path, "wb") as out:
        out.write(r.read())
    p = subprocess.run([TRANSCRIBE, path], capture_output=True, text=True, timeout=900)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip()[-300:])
    return p.stdout.strip()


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
        if cq.get("data") == "noop":
            tg("answerCallbackQuery", callback_query_id=cq["id"])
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
            label = {o[0]: o[1] for o in menu[1]}.get(int(n), n)
            tg("answerCallbackQuery", callback_query_id=cq["id"], text=f"Escolhido: {label}"[:190])
            m = cq.get("message", {})
            tg("editMessageReplyMarkup", chat_id=OWNER, message_id=m.get("message_id"),
               reply_markup={"inline_keyboard": [[{"text": f"✓ {label}"[:60], "callback_data": "noop"}]]})
            watcher.answered(a["orcaSessionId"])
        except Exception as e:
            log("callback error", repr(e))
            tg("answerCallbackQuery", callback_query_id=cq["id"], text="Erro, veja o log")
        return

    m = u.get("message")
    if not m or m.get("from", {}).get("id") != OWNER or m.get("chat", {}).get("type") != "private":
        return
    text = (m.get("text") or "").strip()
    if text in ("/start", "/help"):
        send("Eu acompanho os agentes do Orca nesta VPS.\n"
             "• O painel fixado no topo mostra todos, editado no lugar.\n"
             "• Só toco quando um agente precisa de você, termina uma execução longa ou para com problema.\n"
             "• Responda um aviso com texto ou áudio para mandar ao agente; os botões escolhem opções.\n"
             "• /pausa 60 silencia por 60 min; /pausa 0 volta ao normal.\n"
             "• /painel recria o painel.")
        return
    if text in ("/painel", "/agentes"):
        kv_set("board_id", "")
        watcher.update_board(time.time(), force=True)
        return
    if text.startswith("/pausa"):
        parts = text.split()
        mins = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 60
        kv_set("pause_until", time.time() + mins * 60)
        watcher.update_board(time.time(), force=True)
        tg("setMessageReaction", chat_id=OWNER, message_id=m["message_id"], reaction=[{"type": "emoji", "emoji": "👍"}])
        return
    if not text and (m.get("voice") or m.get("audio")):
        try:
            text = transcribe_voice(m)
        except Exception as e:
            log("transcribe error", repr(e))
            send("<i>Não consegui transcrever esse áudio.</i>", silent=True, reply_to=m["message_id"])
            return
        if not text:
            send("<i>Não entendi nada nesse áudio.</i>", silent=True, reply_to=m["message_id"])
            return
        send(f"📝 <i>{esc(clip(text, 3500))}</i>", silent=True, reply_to=m["message_id"])
    if not text:
        send("Mande texto ou áudio.", silent=True)
        return
    rt = m.get("reply_to_message")
    if rt:
        row = lookup(rt["message_id"])
        if not row:
            send("Não sei de qual agente é esse aviso.", silent=True)
            return
    else:
        # No reply: route to the only agent waiting on you, if there is exactly one.
        waiting = [a for a in list_agents() if a.get("state") in ("waiting", "blocked")]
        if len(waiting) != 1:
            send("Mais de um agente está esperando você; responda (reply) ao aviso do agente certo."
                 if waiting else "Nenhum agente está esperando você. Responda (reply) a um aviso para falar com um agente.",
                 silent=True)
            return
        a = waiting[0]
        row = (a["orcaSessionId"], a.get("kind"), a.get("paneKey") or "")
    try:
        res = deliver_text(*row, text, watcher=watcher)
        watcher.answered(row[0])
    except OrcaError as e:
        log("deliver error", repr(e))
        res = f"o Orca recusou ({e.code})"
    except Exception as e:
        res = f"erro: {e}"
    if res == "enviado":
        tg("setMessageReaction", chat_id=OWNER, message_id=m["message_id"], reaction=[{"type": "emoji", "emoji": "👍"}])
    else:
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
