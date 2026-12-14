#!/usr/bin/env python3
"""PR review bot.

Polls one Slack channel with Samuel's user token. When a message mentions him and carries a
GitHub PR link, it reacts with :eyes:, runs Claude Code's /code-review on the PR (read-only,
one Orca Claude account), and posts the review itself:

- any blocking finding  -> COMMENT review (never REQUEST_CHANGES)
- only nits / nothing   -> APPROVE, nits as comments
- infra PR or own PR    -> COMMENT only, never APPROVE

Slack reactions: :eyes: when it starts, then :github-changes-requested: (blocking finding),
:github-approved: (approved), :white_check_mark: (no blockers, comment only) or :warning:.

The agent never posts: this program does, with fixed rules, so the claude_guard ban on
approvals inside agents stays in place.

Config (~/.config/pr-review/env, never in git):
  SLACK_USER_TOKEN   xoxp-... (channels:history, groups:history, reactions:write)
  PR_REVIEW_CHANNEL  channel id
  PR_REVIEW_ACCOUNT  Orca Claude account id (~/.config/orca/claude-profiles/<id>)
Optional: PR_REVIEW_MODEL (sonnet), PR_REVIEW_LEVEL (high), PR_REVIEW_POLL (60),
  PR_REVIEW_DRY_RUN=1 (log the review instead of posting / reacting).
Test one PR without Slack: PR_REVIEW_DRY_RUN=1 PR_REVIEW_ACCOUNT=<id> pr-review --review <url>
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request

HOME = os.path.expanduser("~")
TOKEN = os.environ.get("SLACK_USER_TOKEN", "")
CHANNEL = os.environ.get("PR_REVIEW_CHANNEL", "")
ACCOUNT = os.environ.get("PR_REVIEW_ACCOUNT", "")
MODEL = os.environ.get("PR_REVIEW_MODEL", "sonnet")
LEVEL = os.environ.get("PR_REVIEW_LEVEL", "high")
POLL = int(os.environ.get("PR_REVIEW_POLL", "60"))
DRY = os.environ.get("PR_REVIEW_DRY_RUN") == "1"
PROFILES = os.path.expanduser(os.environ.get("ORCA_CLAUDE_PROFILES", "~/.config/orca/claude-profiles"))
CLAUDE = os.environ.get("CLAUDE_BIN", os.path.join(HOME, ".local/bin/claude"))
STATE_DIR = os.path.join(HOME, ".local/state/pr-review")
WORK = os.path.join(HOME, "pr-review")
REVIEW_TIMEOUT = 45 * 60

PR_RE = re.compile(r"https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)")
INFRA_RE = re.compile(r"(\.tf$|\.tfvars$|\.hcl$|(^|/)atlantis\.ya?ml$|^eng/infra/|(^|/)terraform/)")
INFRA_REPOS = {"terraform"}

def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------- Slack ----------

def slack(method, **params):
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(f"https://slack.com/api/{method}", data=data,
                                 headers={"Authorization": f"Bearer {TOKEN}"})
    for _ in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                body = json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(int(e.headers.get("Retry-After", "30")))
                continue
            raise
        return body
    return {"ok": False, "error": "rate_limited"}


def react(ts, name):
    if DRY:
        log(f"[dry] react :{name}: on {ts}")
        return
    r = slack("reactions.add", channel=CHANNEL, timestamp=ts, name=name)
    if not r.get("ok") and r.get("error") != "already_reacted":
        log("reactions.add failed:", r.get("error"))


def unreact(ts, name):
    if DRY:
        return
    slack("reactions.remove", channel=CHANNEL, timestamp=ts, name=name)


# ---------- Telegram (failures only) ----------

def notify(text):
    bot, chat = os.environ.get("SAMUEL_AGENTS_BOT"), os.environ.get("TELEGRAM_OWNER_ID")
    if not bot or not chat or DRY:
        log("notify:", text)
        return
    try:
        data = urllib.parse.urlencode({"chat_id": chat, "text": text, "disable_web_page_preview": "true"}).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{bot}/sendMessage", data=data, timeout=20)
    except Exception as e:  # noqa: BLE001
        log("telegram failed:", e)


# ---------- state ----------

def load_state():
    try:
        with open(os.path.join(STATE_DIR, "state.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(st):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = os.path.join(STATE_DIR, "state.json.tmp")
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, os.path.join(STATE_DIR, "state.json"))


# ---------- GitHub ----------

def run(cmd, cwd=None, timeout=600, env=None):
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)
    if p.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd[:4])}: {p.stderr.strip()[-400:]}")
    return p.stdout


def gh_json(*args):
    return json.loads(run(["gh", *args]))


def checkout(owner, repo, num):
    base = os.path.join(WORK, "repos", owner, repo)
    if not os.path.isdir(os.path.join(base, ".git")):
        os.makedirs(os.path.dirname(base), exist_ok=True)
        run(["gh", "repo", "clone", f"{owner}/{repo}", base, "--", "--filter=blob:none"], timeout=1800)
    run(["git", "fetch", "--quiet", "origin", f"pull/{num}/head"], cwd=base, timeout=900)
    wt = os.path.join(WORK, "wt", f"{owner}-{repo}-{num}")
    if os.path.isdir(wt):
        subprocess.run(["git", "worktree", "remove", "--force", wt], cwd=base, capture_output=True)
        shutil.rmtree(wt, ignore_errors=True)
    run(["git", "worktree", "add", "--detach", wt, "FETCH_HEAD"], cwd=base)
    return base, wt


def cleanup(base, wt):
    subprocess.run(["git", "worktree", "remove", "--force", wt], cwd=base, capture_output=True)
    shutil.rmtree(wt, ignore_errors=True)


def parse_findings(result):
    """/code-review in -p mode is a local command: `result` is a JSON list of findings,
    usually in a ```json fence, each with file, line, summary, failure_scenario, severity
    (important | pre_existing | nit)."""
    m = re.search(r"```(?:json)?\s*(.*?)```", result or "", re.S)
    raw = json.loads(m.group(1) if m else (result or "[]"))
    if isinstance(raw, dict):
        raw = raw.get("findings", [])
    out = []
    for f in raw:
        body = f.get("summary", "").strip()
        if f.get("failure_scenario"):
            body += f"\n\nScenario: {f['failure_scenario'].strip()}"
        try:
            line = int(f.get("line") or 0)
        except (TypeError, ValueError):
            line = 0
        out.append({"file": f.get("file", ""), "line": line, "body": body,
                    "severity": "blocking" if f.get("severity") == "important" else "nit"})
    return out


def claude_review(url, wt):
    env = dict(os.environ)
    for k in ("SLACK_USER_TOKEN", "SAMUEL_AGENTS_BOT", "SAMUEL_TASKS_BOT", "ANTHROPIC_API_KEY"):
        env.pop(k, None)
    env["CLAUDE_CONFIG_DIR"] = os.path.join(PROFILES, ACCOUNT, "home")
    # No --comment / --fix: /code-review only reports. Posting stays with this program.
    cmd = [CLAUDE, "-p", f"/code-review {LEVEL} {url}",
           "--model", MODEL,
           "--output-format", "json",
           "--permission-mode", "bypassPermissions",
           "--disallowedTools", "Bash(gh pr review:*)", "Bash(gh pr comment:*)", "Bash(gh pr merge:*)",
           "Bash(git push:*)",
           "--no-session-persistence"]
    p = subprocess.run(cmd, cwd=wt, capture_output=True, text=True, timeout=REVIEW_TIMEOUT, env=env)
    try:
        out = json.loads(p.stdout)
    except ValueError:
        raise RuntimeError(f"claude exit {p.returncode}: {(p.stderr or p.stdout).strip()[-400:]}")
    if out.get("is_error") or out.get("subtype") != "success":
        raise RuntimeError(f"claude: {str(out.get('result'))[:400]}")
    try:
        findings = parse_findings(out.get("result"))
    except ValueError:
        raise RuntimeError(f"unreadable /code-review result: {str(out.get('result'))[:300]}")
    return {"summary": "", "findings": findings}


def post_review(owner, repo, num, head, event, summary, findings, files):
    blocking = [f for f in findings if f["severity"] == "blocking"]
    nits = [f for f in findings if f["severity"] != "blocking"]
    head_line = {"APPROVE": "LGTM, no blockers found.", "COMMENT": "Found blocking issues, see the comments."}[event]
    if event == "COMMENT" and not blocking:
        head_line = "No blockers found; comments only (infra or own PR, so no approval)."
    body = [f"{head_line} {summary}".strip()]
    inline, loose = [], []
    for f in blocking + nits:
        tag = "**blocking:**" if f["severity"] == "blocking" else "nit:"
        text = f"{tag} {f['body']}"
        if f.get("line") and f["file"] in files:
            inline.append({"path": f["file"], "line": int(f["line"]), "side": "RIGHT", "body": text})
        else:
            loose.append(f"- `{f['file']}`: {text}")
    payload = {"commit_id": head, "event": event, "body": "\n".join(body), "comments": inline}

    def send(p):
        if DRY:
            log("[dry] review", json.dumps(p, indent=1)[:4000])
            return
        subprocess.run(["gh", "api", "--method", "POST", f"repos/{owner}/{repo}/pulls/{num}/reviews",
                        "--input", "-"], input=json.dumps(p), capture_output=True, text=True,
                       timeout=120, check=True)

    try:
        p = dict(payload)
        if loose:
            p["body"] += "\n\n" + "\n".join(loose)
        send(p)
    except subprocess.CalledProcessError as e:
        # Usually a line outside the diff: fall back to everything in the body.
        log("inline review failed, retrying in body:", (e.stderr or "")[-300:])
        lines = loose + [f"- `{c['path']}:{c['line']}`: {c['body']}" for c in inline]
        send({"commit_id": head, "event": event, "body": payload["body"] + "\n\n" + "\n".join(lines),
              "comments": []})


def review(url, owner, repo, num, me_gh):
    pr = gh_json("pr", "view", url, "--json", "state,author,headRefOid,files")
    if pr["state"] != "OPEN":
        log(f"skip {url}: {pr['state']}")
        return "skip"
    files = {f["path"] for f in pr.get("files", [])}
    infra = repo in INFRA_REPOS or any(INFRA_RE.search(f) for f in files)
    own = pr["author"]["login"].lower() == me_gh.lower()
    base, wt = checkout(owner, repo, num)
    try:
        res = claude_review(url, wt)
    finally:
        cleanup(base, wt)
    findings = res.get("findings", [])
    blocking = any(f["severity"] == "blocking" for f in findings)
    event = "COMMENT" if (blocking or infra or own) else "APPROVE"
    post_review(owner, repo, num, pr["headRefOid"], event, res.get("summary", ""), findings, files)
    log(f"{url}: {event} ({len(findings)} findings, infra={infra}, own={own})")
    if blocking:
        return "blocking"
    return "approved" if event == "APPROVE" else "clean"


# ---------- main loop ----------

def final_reaction(outcomes):
    """One reaction for the whole message, worst outcome wins."""
    if "failed" in outcomes:
        return "warning"
    if "blocking" in outcomes:
        return "github-changes-requested"
    if outcomes and all(o in ("approved", "skip") for o in outcomes) and "approved" in outcomes:
        return "github-approved"
    return "white_check_mark"


def main():
    missing = [k for k, v in {"SLACK_USER_TOKEN": TOKEN, "PR_REVIEW_CHANNEL": CHANNEL,
                              "PR_REVIEW_ACCOUNT": ACCOUNT}.items() if not v]
    if missing:
        sys.exit(f"pr-review: missing {', '.join(missing)} in ~/.config/pr-review/env")
    auth = slack("auth.test")
    if not auth.get("ok"):
        sys.exit(f"pr-review: slack auth.test failed: {auth.get('error')}")
    me = auth["user_id"]
    me_gh = run(["gh", "api", "user", "--jq", ".login"]).strip()
    mention = f"<@{me}>"
    st = load_state()
    st.setdefault("oldest", f"{time.time():.6f}")  # first start: no backlog
    st.setdefault("done", [])
    save_state(st)
    log(f"watching {CHANNEL} for {mention} as gh {me_gh}, model {MODEL}, level {LEVEL}, dry={DRY}")

    while True:
        try:
            r = slack("conversations.history", channel=CHANNEL, oldest=st["oldest"], limit=100)
            if not r.get("ok"):
                log("conversations.history:", r.get("error"))
            msgs = sorted(r.get("messages", []), key=lambda m: float(m["ts"]))
            for m in msgs:
                ts = m["ts"]
                text = m.get("text", "")
                if m.get("user") != me and mention in text:
                    prs = list(dict.fromkeys(PR_RE.findall(text)))
                    todo = [p for p in prs if f"{ts}:{'/'.join(p)}" not in st["done"]]
                    if todo:
                        react(ts, "eyes")
                        outcomes = []
                        for owner, repo, num in todo:
                            url = f"https://github.com/{owner}/{repo}/pull/{num}"
                            try:
                                outcomes.append(review(url, owner, repo, num, me_gh))
                            except Exception as e:  # noqa: BLE001
                                outcomes.append("failed")
                                log(f"review failed {url}: {e}")
                                notify(f"pr-review falhou em {url}: {str(e)[:300]}")
                            st["done"] = (st["done"] + [f"{ts}:{owner}/{repo}/{num}"])[-500:]
                            save_state(st)
                        react(ts, final_reaction(outcomes))
                st["oldest"] = ts
                save_state(st)
        except Exception as e:  # noqa: BLE001
            log("loop error:", e)
        time.sleep(POLL)


def review_one(url):
    """`pr-review --review <url>`: review one PR without Slack (honours PR_REVIEW_DRY_RUN)."""
    m = PR_RE.search(url)
    if not m or not ACCOUNT:
        sys.exit("usage: PR_REVIEW_ACCOUNT=<id> pr-review --review https://github.com/o/r/pull/N")
    me_gh = run(["gh", "api", "user", "--jq", ".login"]).strip()
    print(review(m.group(0), *m.groups(), me_gh))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--review":
        review_one(sys.argv[2])
    else:
        main()
