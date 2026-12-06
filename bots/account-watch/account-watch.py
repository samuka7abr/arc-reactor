#!/usr/bin/env python3
"""Keeps Orca's Claude agents running across account usage limits.

Every minute it reads the usage of the Claude accounts it rotates (the same endpoint
Orca's status bar uses). When the account Orca launches with is spent, it selects the
rotated account with the most room (`orca account select`). Orca then runs every chat
agent's next turn on that account, keeping the conversation. Chats whose last turn
ended in an error after the account ran out get a message telling them to continue.

It decides nothing about the work itself; an orchestrator session does that.
When every rotated account is spent it waits for the earliest reset and says so once
on Telegram. It never touches an account outside its list: if someone selects one by
hand, it only watches.

Usage: account-watch [--once] [--dry-run]
  --dry-run  print what it would do; no account switch, no message to agents or Telegram.
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ACCOUNTS = [a.strip() for a in os.environ.get("ACCOUNT_WATCH_ACCOUNTS", "").split(",") if a.strip()]
POLL_SECONDS = float(os.environ.get("ACCOUNT_WATCH_POLL", "60"))
FULL_PERCENT = float(os.environ.get("ACCOUNT_WATCH_FULL", "99"))  # at or above: the window is spent
# A chat that ended in an error this long before the watcher saw the account spent still counts:
# the limit stops the agent first, the next poll sees it.
GRACE_SECONDS = float(os.environ.get("ACCOUNT_WATCH_GRACE", "600"))
# After a switch, keep looking for stopped chats this long (a chat can stop a little after the switch).
RESUME_WINDOW_SECONDS = float(os.environ.get("ACCOUNT_WATCH_RESUME_WINDOW", "1800"))
ORCA = os.environ.get("ORCA_BIN", os.path.expanduser("~/.local/bin/orca"))
CLAUDE = os.environ.get("CLAUDE_BIN", os.path.expanduser("~/.local/bin/claude"))
PROFILES = os.path.expanduser(os.environ.get("ORCA_CLAUDE_PROFILES", "~/.config/orca/claude-profiles"))
STATE_FILE = os.path.expanduser(os.environ.get("ACCOUNT_WATCH_STATE", "~/.local/state/account-watch/state.json"))
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
USAGE_HEADERS = {"anthropic-beta": "oauth-2025-04-20", "User-Agent": "claude-code/2.1.0"}
WINDOWS = ("five_hour", "seven_day")
CONTINUE_TEXT = (
    "A conta do Claude bateu o limite de uso e já foi trocada; sua resposta anterior foi interrompida. "
    "Antes de seguir, confira o estado real (git status, git log, PRs já abertas), não refaça o que já "
    "está feito e continue de onde parou, no mesmo brief."
)


def log(*parts):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *parts, flush=True)


def short(account):
    return (account or "?")[:8]


# ---------- usage ----------

def read_token(account):
    """The account's OAuth access token, or None when missing or expired."""
    path = os.path.join(PROFILES, account, "home", ".credentials.json")
    try:
        with open(path) as f:
            oauth = json.load(f)["claudeAiOauth"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    expires = oauth.get("expiresAt")
    if isinstance(expires, (int, float)) and expires / 1000 < time.time() + 60:
        return None
    return oauth.get("accessToken") or None


_last_wake = {}


def wake_login(account):
    """Renew an idle account's expired token with the smallest possible Claude call.

    Nothing refreshes the login of an account no agent is using, and `claude auth status`
    doesn't either. One Haiku reply with no tools renews it (about 8 h). At most once an hour."""
    if time.time() - _last_wake.get(account, 0) < 3600:
        return
    _last_wake[account] = time.time()
    env = {k: v for k, v in os.environ.items() if not k.startswith("ORCA_")}
    env["CLAUDE_CONFIG_DIR"] = os.path.join(PROFILES, account, "home")
    try:
        p = subprocess.run([CLAUDE, "-p", "--model", "haiku", "--tools", "", "--no-session-persistence", "responda só: ok"],
                           capture_output=True, text=True, timeout=90, env=env, cwd="/tmp")
        log("login renewed" if p.returncode == 0 else "login renew failed", short(account), (p.stderr or "")[-120:].strip())
    except (OSError, subprocess.TimeoutExpired) as e:
        log("login renew failed", short(account), type(e).__name__)


def fetch_usage(account):
    """{window: (percent, resets_at_epoch)} for the account, or None when it can't be read."""
    token = read_token(account)
    if not token:
        wake_login(account)
        token = read_token(account)
    if not token:
        return None
    req = urllib.request.Request(USAGE_URL, headers={"Authorization": f"Bearer {token}", **USAGE_HEADERS})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.load(r)
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        log("usage", short(account), "unreadable:", type(e).__name__, str(e)[:120])
        return None
    out = {}
    for w in WINDOWS:
        v = data.get(w)
        if isinstance(v, dict) and isinstance(v.get("utilization"), (int, float)):
            out[w] = (float(v["utilization"]), parse_time(v.get("resets_at")))
    return out


def parse_time(value):
    if not value:
        return None
    try:
        from datetime import datetime
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def spent(usage):
    """True when any window is at the limit. Unknown usage is not spent."""
    return bool(usage) and any(p >= FULL_PERCENT for p, _ in usage.values())


def load(usage):
    """Highest window percentage; used to pick the account with the most room."""
    return max((p for p, _ in usage.values()), default=0.0) if usage else 101.0


def reset_at(usage):
    """When a spent account has room again: the latest reset among its spent windows."""
    times = [t for p, t in usage.values() if p >= FULL_PERCENT and t]
    return max(times) if times else None


def pick(accounts, usages):
    """The rotated account with the most room, or None when all are spent.

    Accounts whose usage can't be read come last: better than waiting, worse than a known one."""
    known = [a for a in accounts if usages.get(a) and not spent(usages[a])]
    if known:
        return min(known, key=lambda a: (load(usages[a]), accounts.index(a)))
    unknown = [a for a in accounts if usages.get(a) is None]
    return unknown[0] if unknown else None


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
        raise RuntimeError(f"orca {args[0]} {args[1] if len(args) > 1 else ''}: "
                           f"{err.get('code') or 'error'}: {(err.get('message') or p.stderr or '').strip()[:200]}")
    return out.get("result", {})


def active_account():
    return orca("account", "list", "--agent", "claude").get("activeAccountId")


def select_account(account):
    orca("account", "select", "--agent", "claude", "--account", account)


def stopped_chats(since):
    """Claude chats whose last entry is an error and that changed at or after `since`."""
    out = []
    for a in orca("agent", "list").get("agents", []):
        if a.get("kind") != "chat" or a.get("agent") != "claude" or a.get("state") == "working":
            continue
        if (a.get("updatedAt") or 0) / 1000 < since:
            continue
        sid = a.get("orcaSessionId")
        try:
            entries = orca("agent", "read", sid, "--limit", "3").get("entries", [])
        except RuntimeError as e:
            log("read", sid[:8], e)
            continue
        if entries and entries[-1].get("kind") == "error":
            out.append((sid, a.get("title") or a.get("workspace") or ""))
    return out


def tell_agent(session):
    orca("agent", "send", session, CONTINUE_TEXT)


# ---------- Telegram ----------

def telegram(text):
    token = os.environ.get("SAMUEL_AGENTS_BOT", "").strip().strip("\"'")
    owner = os.environ.get("TELEGRAM_OWNER_ID", "").strip()
    if not token or not owner:
        log("telegram not configured:", text)
        return
    body = urllib.parse.urlencode({"chat_id": owner, "text": text[:4000]}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=body, timeout=15).read()
    except (urllib.error.URLError, TimeoutError) as e:
        log("telegram failed:", type(e).__name__)


def hhmm(epoch):
    return time.strftime("%d/%m %H:%M", time.localtime(epoch)) if epoch else "?"


def describe(usage):
    if not usage:
        return "uso ilegível"
    names = {"five_hour": "5h", "seven_day": "semana"}
    return ", ".join(f"{names[w]} {p:.0f}%" for w, (p, _) in usage.items())


# ---------- state ----------

def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


# ---------- one pass ----------

def step(state, now, dry_run=False, io=None):
    """One poll. `io` overrides the side-effecting calls (tests); returns the actions taken."""
    io = io or {}
    usage_of = io.get("usage", fetch_usage)
    get_active = io.get("active", active_account)
    do_select = io.get("select", select_account)
    find_stopped = io.get("stopped", stopped_chats)
    do_tell = io.get("tell", tell_agent)
    notify = io.get("notify", telegram)
    actions = []

    usages = {a: usage_of(a) for a in ACCOUNTS}
    active = get_active()
    log("usage", "; ".join(f"{short(a)}{'*' if a == active else ''}: {describe(usages[a])}" for a in ACCOUNTS))
    if active not in ACCOUNTS:
        log("active account", short(active), "is outside the rotation; only watching")
        return actions

    if spent(usages[active]):
        state.setdefault("event_at", now)  # when the current shortage started
        target = pick([a for a in ACCOUNTS if a != active], usages)
        if target:
            actions.append(("select", target))
            if not dry_run:
                do_select(target)
            state["switched_at"] = now
            state.pop("all_spent_notice", None)
            notify(f"🔁 Conta Claude {short(active)} no limite ({describe(usages[active])}, volta {hhmm(reset_at(usages[active]))}). "
                   f"Troquei para {short(target)} ({describe(usages[target])}).") if not dry_run else None
            active = target
        else:
            resets = [reset_at(usages[a]) for a in ACCOUNTS if usages.get(a)]
            first = min((t for t in resets if t), default=None)
            if state.get("all_spent_notice") != first:
                actions.append(("notify-all-spent", first))
                if not dry_run:
                    notify(f"⏸️ As contas Claude da rotação estão no limite. A primeira volta {hhmm(first)}; "
                           "os agentes ficam parados até lá e eu retomo sozinho.")
                state["all_spent_notice"] = first
            return actions
    elif "event_at" in state and "switched_at" not in state:
        # The active account came back on its own (reset) after all were spent.
        state["switched_at"] = now
        state.pop("all_spent_notice", None)

    # Resume chats the limit stopped, for a while after the account has room again.
    if "event_at" in state and "switched_at" in state:
        if now - state["switched_at"] > RESUME_WINDOW_SECONDS:
            for k in ("event_at", "switched_at", "resumed"):
                state.pop(k, None)
            return actions
        resumed = state.setdefault("resumed", [])
        for sid, title in find_stopped(state["event_at"] - GRACE_SECONDS):
            if sid in resumed:
                continue
            actions.append(("continue", sid))
            if not dry_run:
                try:
                    do_tell(sid)
                except RuntimeError as e:
                    log("continue", sid[:8], "failed:", e)
                    continue
            resumed.append(sid)
            log("continued", sid[:8], title[:60])
    return actions


def main():
    once = "--once" in sys.argv
    dry_run = "--dry-run" in sys.argv
    if len(ACCOUNTS) < 2:
        sys.exit("ACCOUNT_WATCH_ACCOUNTS needs at least two Orca account ids, comma separated")
    state = load_state()
    while True:
        try:
            actions = step(state, time.time(), dry_run=dry_run)
            if actions:
                log("actions", actions)
            if not dry_run:
                save_state(state)
        except Exception as e:  # keep watching; one bad poll must not stop the agents' safety net
            log("poll failed:", type(e).__name__, str(e)[:200])
        if once:
            return
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
