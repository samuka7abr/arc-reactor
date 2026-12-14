#!/usr/bin/env python3
"""pr-review: review one GitHub PR and post the review with fixed rules.

    pr-review --review https://github.com/<owner>/<repo>/pull/<n>

Runs Claude Code's /code-review on the PR (read-only, Sonnet on one Orca Claude account) and
posts the review itself:

- any blocking finding  -> COMMENT review (never REQUEST_CHANGES)
- only nits / nothing   -> APPROVE, nits as comments
- infra PR or own PR    -> COMMENT only, never APPROVE

The Orca bot "PR Reviewer" calls this for every message with a PR link in the review channel,
then reacts with the emoji printed on the last line (`reaction: <name>`). Posting happens here,
not in the agent, so the claude_guard ban on approvals by agents stays in place.

Config (~/.config/pr-review/env, read by this program, never in git):
  PR_REVIEW_ACCOUNT  Orca Claude account id (~/.config/orca/claude-profiles/<id>)
Optional: PR_REVIEW_MODEL (sonnet), PR_REVIEW_LEVEL (high), PR_REVIEW_DRY_RUN=1 (print the
  review instead of posting).
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time

HOME = os.path.expanduser("~")


def _load_env(path=os.path.join(HOME, ".config/pr-review/env")):
    try:
        with open(path) as f:
            for line in f:
                k, sep, v = line.strip().partition("=")
                if sep and k.isidentifier() and not k.startswith("#"):
                    os.environ.setdefault(k, v.strip().strip("'\""))
    except OSError:
        pass


_load_env()
ACCOUNT = os.environ.get("PR_REVIEW_ACCOUNT", "")
MODEL = os.environ.get("PR_REVIEW_MODEL", "sonnet")
LEVEL = os.environ.get("PR_REVIEW_LEVEL", "high")
DRY = os.environ.get("PR_REVIEW_DRY_RUN") == "1"
PROFILES = os.path.expanduser(os.environ.get("ORCA_CLAUDE_PROFILES", "~/.config/orca/claude-profiles"))
CLAUDE = os.environ.get("CLAUDE_BIN", os.path.join(HOME, ".local/bin/claude"))
WORK = os.path.join(HOME, "pr-review")
REVIEW_TIMEOUT = 45 * 60

PR_RE = re.compile(r"https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)")
INFRA_RE = re.compile(r"(\.tf$|\.tfvars$|\.hcl$|(^|/)atlantis\.ya?ml$|^eng/infra/|(^|/)terraform/)")
INFRA_REPOS = {"terraform"}

def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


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


def final_reaction(outcomes):
    """Slack reaction for the outcomes of one message, worst outcome wins."""
    if "failed" in outcomes:
        return "warning"
    if "blocking" in outcomes:
        return "github-changes-requested"
    if outcomes and all(o in ("approved", "skip") for o in outcomes) and "approved" in outcomes:
        return "github-approved"
    return "white_check_mark"


def main():
    if len(sys.argv) != 3 or sys.argv[1] != "--review" or not PR_RE.search(sys.argv[2]):
        sys.exit("usage: pr-review --review https://github.com/<owner>/<repo>/pull/<n>")
    if not ACCOUNT:
        sys.exit("pr-review: set PR_REVIEW_ACCOUNT in ~/.config/pr-review/env")
    m = PR_RE.search(sys.argv[2])
    me_gh = run(["gh", "api", "user", "--jq", ".login"]).strip()
    try:
        outcome = review(m.group(0), *m.groups(), me_gh)
    except Exception as e:  # noqa: BLE001
        print(f"error: {e}")
        print("reaction: warning")
        sys.exit(1)
    print(f"outcome: {outcome}")
    print(f"reaction: {final_reaction([outcome])}")


if __name__ == "__main__":
    main()
