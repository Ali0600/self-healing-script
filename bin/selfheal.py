#!/usr/bin/env python3
"""selfheal — generic self-healing pipeline for web-scraper repos.

When a repo's scheduled scrape fails in GitHub Actions, the workflow opens an
issue labeled `scrape-failure`. This orchestrator (run by launchd every 30 min)
finds such issues, runs a headless Claude Code session in a dedicated clone to
fix the broken extraction logic, independently re-verifies the fix against the
live site, and opens a PR that closes the issue. Every outcome — success or
any failure — is announced via an issue comment, a macOS notification, and the
log. Nothing is ever pushed to the default branch.

Python 3.9 stdlib only (runs on the stock macOS /usr/bin/python3).

Subcommands:
    poll                     one tick: scan repos, heal at most one issue
    heal --repo NAME         heal now (optionally --issue N, --force)
    doctor [--fast]          preflight: auth, config, clones, verify harness
    status                   show open issues / attempts / pending PRs
    set-token [--clear]      store the long-lived `claude setup-token` credential
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import fnmatch
import getpass
import json
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.json"
PROMPT_TEMPLATE = ROOT / "prompts" / "heal.md"
LOG_DIR = ROOT / "logs"
WORK_DIR = ROOT / "work"
STATE_DIR = ROOT / "state"
LOCK_PATH = STATE_DIR / "poller.lock"
CLAUDE_AUTH_MARKER = STATE_DIR / "claude-auth-ok"
LAST_FAILURE_PATH = STATE_DIR / "last-failure.json"

# A tick that fails the same way every 30 min must not notify every 30 min — a block the
# user has read twice is a block they start skipping. Re-announce an unchanged failure at
# most this often; a CHANGED failure always notifies immediately.
FAILURE_RENOTIFY_H = 12

# The auth probe runs with the user's hooks disabled (`disableAllHooks`, a documented
# settings key overridable per-invocation). Otherwise an unrelated user hook — e.g. a
# SessionEnd hook exceeding its 1.5s budget — writes to the probe's stderr and taints the
# healer's read of whether AUTH works.
PROBE_SETTINGS = '{"disableAllHooks": true}'

# Where the long-lived `claude setup-token` credential lives. The login Keychain, not a
# dotfile: a token in a file is a token in a backup, a screen-share, and a `cat`.
TOKEN_KEYCHAIN_SERVICE = "selfheal-claude-token"
TOKEN_KEYCHAIN_ACCOUNT = "selfheal"

# Distinguishes "caller said no token" from "caller said nothing" in agent_env().
_UNSET = "\x00unset"

MARKER_RE = re.compile(r"<!--\s*self-heal\s+(\{.*?\})\s*-->", re.S)
VERDICT_RE = re.compile(r"^VERDICT:\s*(FIXED|CANNOT_REPRODUCE|SITE_DOWN|GAVE_UP)\s*$", re.M)

# Issue threads on a public repo are writable by anyone with a GitHub account, so who wrote a
# comment decides whether the healer reads it at all. The test is GitHub's own
# `authorAssociation` for the comment, which the commenter cannot set; a login string is not
# an identity (any workflow token posts as "github-actions", for one). The healer's own ledger
# markers are posted under the owner's gh login, so they pass this filter.
TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})

# The issue body is read only when the issue was opened by the repo's own failure workflow or
# by the repo owner. `gh issue list` reports no association for the issue author, so this one
# is the author object as gh reports it for a workflow-opened issue.
ACTIONS_APP_LOGIN = "app/github-actions"

# Failed runs the healer will read logs and artifacts from: only events that run the
# repository's own code on its default branch. Runs started by pull requests are excluded.
TRUSTED_RUN_EVENTS = frozenset({"push", "schedule", "workflow_dispatch"})
FAILED_RUN_SCAN_LIMIT = 10

# How many open PRs heal_pr_open reads (gh's own default is 30). A full page means the
# healer's PR may be past it, so a full page is refused rather than read as "none open".
OPEN_PR_SCAN_LIMIT = 200

# A verify_env value shorter than this is not redacted: replacing every "de" or "1" in a
# comment would mangle it without protecting anything worth protecting.
REDACT_MIN_LEN = 4

# Verdicts the agent may declare, plus orchestrator-assigned failure verdicts.
FAILURE_HINTS = {
    "SETUP_FAILED": "installing the repo's dependencies failed",
    "CONTEXT_FAILED": "could not gather failure context from GitHub",
    "TIMEOUT": "the healing session exceeded its wall-clock budget and was killed",
    "AGENT_ERROR": "the headless Claude session errored (possibly a usage limit)",
    "GAVE_UP": "the agent could not determine a safe fix",
    "CANNOT_REPRODUCE": "the failure did not reproduce locally — likely environmental "
    "(production-only, regional content, or transient)",
    "SITE_DOWN": "the target site is unreachable or blocking automation",
    "SCOPE_VIOLATION": "the agent edited files outside the allowed scope; changes discarded",
    "NO_CHANGES": "the agent claimed FIXED but changed nothing",
    "VERIFY_FAILED": "the independent verification run failed — fix not proven",
    "PUSH_FAILED": "pushing the fix branch or opening the PR failed",
}

# Verdicts meaning the healer never got to EVALUATE the target repo at all — its own
# machinery broke before or during the session (dependencies, GitHub context, or the agent
# process itself). They say nothing about whether the repo is fixable, so they must not spend
# the repo's attempt budget.
#
# 2026-08-09 is why this exists: two AGENT_ERROR runs (an expired OAuth session) exhausted
# grocery-helper's 2-attempt budget and posted "a human needs to look at this one" — about a
# repo whose bug had already been fixed hours earlier. The healer reported on work it never
# did. TIMEOUT is deliberately NOT in this set: it did start work, it just ran out of clock.
NEVER_EVALUATED = frozenset({"AGENT_ERROR", "SETUP_FAILED", "CONTEXT_FAILED"})

# Markers that record a DECISION about the issue rather than an attempt on it.
BOOKKEEPING = frozenset({"EXHAUSTED", "HEALER_BLOCKED"})

# How long a proven `claude -p` auth is trusted before it must be re-proven.
#
# This check used to be one-shot — the marker was written on the first successful run and its
# mere EXISTENCE was the whole test, so the preflight built to catch a dead credential went
# blind the moment it first passed. When the session expired weeks later the marker was still
# sitting there, the poller sailed past it, and the failure surfaced as two wasted heal
# attempts instead of one loud "auth is dead". A cached positive that outlives the thing it
# attests is worse than no cache: it reports health it never re-measured.
CLAUDE_AUTH_TTL_H = 12

log = logging.getLogger("selfheal")


# ---------------------------------------------------------------- utilities


def setup_logging() -> None:
    LOG_DIR.mkdir(exist_ok=True)
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = RotatingFileHandler(LOG_DIR / "selfheal.log", maxBytes=2_000_000, backupCount=5)
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(fh)
    log.addHandler(sh)


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def parse_iso(ts: str) -> dt.datetime:
    # gh emits e.g. 2026-07-09T04:12:45Z; py3.9 fromisoformat can't parse "Z".
    return dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))


def claude_auth_stale() -> bool:
    """True when the proven-auth marker is missing, unreadable, or past its TTL.

    Fails toward re-proving: an unparseable marker costs one cheap haiku call, while trusting
    it costs a wasted heal cycle and a misleading comment on someone else's repo.
    """
    try:
        proven = parse_iso(CLAUDE_AUTH_MARKER.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return True
    return now_utc() - proven >= dt.timedelta(hours=CLAUDE_AUTH_TTL_H)


def notify(message: str, title: str = "Self-heal") -> None:
    """macOS notification; best-effort (never lets a UI failure mask the log)."""
    try:
        script = 'display notification {} with title {} sound name "Ping"'.format(
            json.dumps(message[:180]), json.dumps(title)
        )
        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=10)
    except Exception as exc:  # noqa: BLE001
        log.warning("notification failed: %s", exc)


def run_cmd(
    cmd: List[str],
    cwd: Optional[Path] = None,
    timeout: Optional[int] = None,
    env: Optional[Dict[str, str]] = None,
) -> subprocess.CompletedProcess:
    shown = " ".join(shlex.quote(c)[:80] for c in cmd[:8])
    log.info("$ %s%s", shown, " …" if len(cmd) > 8 else "")
    return subprocess.run(
        cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True,
        timeout=timeout, env=env,
    )


def gh(args: List[str], timeout: int = 120) -> subprocess.CompletedProcess:
    return run_cmd(["gh"] + args, timeout=timeout)


def gh_json(args: List[str], timeout: int = 120) -> Any:
    proc = gh(args, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:4])} failed: {proc.stderr.strip()[:400]}")
    return json.loads(proc.stdout or "null")


def tail(text: str, lines: int) -> str:
    return "\n".join(text.splitlines()[-lines:])


def _redactable_values(repo: Dict[str, Any]) -> Dict[str, str]:
    """{value: key} for every verify_env value worth redacting.

    Values are exported to the verify script as str(val) (see render_verify), so a number in
    config.json leaks in exactly the same text as a string would; booleans are skipped.
    """
    found: Dict[str, str] = {}
    for key, val in (repo.get("verify_env") or {}).items():
        if isinstance(val, bool) or not isinstance(val, (str, int, float)):
            continue
        text = str(val)
        if len(text) >= REDACT_MIN_LEN:
            found.setdefault(text, str(key))
    return found


def redact(repo: Dict[str, Any], text: str) -> str:
    """Replace every configured verify_env value in `text` with "[redacted:KEY]".

    Applied to everything the healer publishes (issue comments, PR title and body, commit
    message): verify output and agent text can echo the personal values the verify script is
    run with. Run it BEFORE any truncation, so a cut can never leave part of a value behind.
    One regex pass, longest value first, so a value containing another is replaced whole;
    existing placeholders match first and pass through, so applying it twice is harmless.
    """
    values = _redactable_values(repo)
    if not values or not text:
        return text
    # Only the exact placeholders this function writes pass through; any other bracketed
    # text is scanned like the rest.
    placeholders = sorted({f"[redacted:{key}]" for key in values.values()}, key=len, reverse=True)
    alternatives = [re.escape(p) for p in placeholders]
    alternatives += [re.escape(v) for v in sorted(values, key=len, reverse=True)]
    pattern = re.compile("|".join(alternatives))

    def _sub(match: "re.Match[str]") -> str:
        hit = match.group(0)
        return f"[redacted:{values[hit]}]" if hit in values else hit

    return pattern.sub(_sub, text)


# ------------------------------------------------------------------- config


def load_config() -> Dict[str, Any]:
    with open(CONFIG_PATH, encoding="utf-8") as f:
        raw = json.load(f)
    defaults = raw.get("defaults", {})
    repos = []
    for repo in raw["repos"]:
        merged = {**defaults, **repo}
        for key in ("name", "slug", "default_branch", "workflow_file",
                    "verify_script", "allowed_change_globs", "allowed_tools"):
            if key not in merged:
                raise ValueError(f"repo {repo.get('name', '?')}: missing config key '{key}'")
        repos.append(merged)
    return {"defaults": defaults, "repos": repos}


def claude_bin(cfg: Dict[str, Any]) -> str:
    path = os.path.expanduser(cfg.get("claude_bin", "~/.local/bin/claude"))
    if os.path.exists(path):
        return path
    found = shutil.which("claude")
    if not found:
        raise RuntimeError("claude CLI not found")
    return found


# ------------------------------------------------- GitHub issue state layer


def open_failure_issues(repo: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Open failure issues, oldest first, each carrying its whole comment thread.

    An issue whose thread could not be read in full carries "thread_problem" instead, and
    check_eligibility refuses it (see thread_problem).
    """
    issues = gh_json([
        "issue", "list", "--repo", repo["slug"],
        "--label", repo.get("failure_label", "scrape-failure"),
        "--state", "open",
        "--json", "number,title,body,author,createdAt",
    ])
    issues = sorted(issues or [], key=lambda i: i["createdAt"])
    for issue in issues:
        comments, problem = fetch_issue_comments(repo, issue["number"])
        issue["comments"] = comments
        if problem:
            issue["thread_problem"] = problem
    return issues


def fetch_issue_comments(repo: Dict[str, Any],
                         number: int) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """(every comment on the issue in thread order, None), or ([], why) if it can't be read.

    `gh issue list --json comments` stops at an issue's first 100 comments, which would hide
    every newer ledger marker; `gh issue view` pages through the whole thread. The comment
    count GitHub reports for the issue is read first and checked: a thread read short of it is
    refused, never used. (A comment posted between the two reads only makes the thread longer.)
    """
    slug = repo["slug"]
    try:
        meta = gh_json(["api", f"repos/{slug}/issues/{int(number)}"])
        view = gh_json(["issue", "view", str(int(number)), "--repo", slug,
                        "--json", "comments"])
    except (RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        return [], f"could not read the comment thread: {str(exc)[:200]}"
    total = meta.get("comments") if isinstance(meta, dict) else None
    comments = view.get("comments") if isinstance(view, dict) else None
    if isinstance(total, bool) or not isinstance(total, int) or not isinstance(comments, list):
        return [], "GitHub returned the comment thread in an unexpected shape"
    if len(comments) < total:
        return [], f"read only {len(comments)} of the issue's {total} comments"
    return comments, None


def thread_problem(issue: Dict[str, Any]) -> Optional[str]:
    """Why this issue's comments can't serve as the attempt ledger, or None when they can.

    The ledger counts only trusted comments, so a thread read short, or comments missing the
    association the trust test reads, would silently drop the healer's own markers: the
    attempt count, the cooldown and EXHAUSTED would all reset. Such an issue is refused.
    """
    if issue.get("thread_problem"):
        return str(issue["thread_problem"])
    comments = issue.get("comments") or []
    missing = sum(1 for c in comments if not isinstance(c.get("authorAssociation"), str))
    if missing:
        return (f"{missing} of {len(comments)} comments carry no authorAssociation, so the "
                f"healer's own markers cannot be told apart")
    return None


def is_trusted_comment(comment: Dict[str, Any]) -> bool:
    """True only when GitHub says the commenter is the owner, an org member or a collaborator.

    A missing or non-string association is untrusted: the safe branch is to ignore the text.
    """
    association = comment.get("authorAssociation")
    return isinstance(association, str) and association.upper() in TRUSTED_ASSOCIATIONS


def trusted_comments(issue: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The issue's comments the healer may read, in thread order.

    The single gate for comment text: both the attempt ledger (parse_markers) and the agent's
    context (gather_context) read comments only through this.
    """
    return [c for c in issue.get("comments") or [] if is_trusted_comment(c)]


def issue_body_trusted(repo: Dict[str, Any], issue: Dict[str, Any]) -> bool:
    """Was the issue opened by the repo's own workflow (the Actions app) or by its owner?"""
    author = issue.get("author") or {}
    login = author.get("login")
    if not isinstance(login, str) or not login:
        return False
    if author.get("is_bot") is True and login == ACTIONS_APP_LOGIN:
        return True
    owner = repo["slug"].split("/", 1)[0]
    return author.get("is_bot") is not True and login.lower() == owner.lower()


def parse_markers(issue: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Ledger markers from trusted comments only; anyone else's marker is ignored."""
    markers = []
    for comment in trusted_comments(issue):
        for blob in MARKER_RE.findall(comment.get("body") or ""):
            try:
                markers.append(json.loads(blob))
            except json.JSONDecodeError:
                log.warning("unparseable self-heal marker on issue: %.80s", blob)
    return markers


def heal_pr_open(repo: Dict[str, Any], issue_number: int) -> Optional[str]:
    """URL of the healer's own open fix PR for this issue, or None.

    Only a PR whose head branch lives in this repository counts: a fork's branch can carry any
    name, but only someone with push access here can create a `self-heal/...` branch in it.
    """
    prs = gh_json([
        "pr", "list", "--repo", repo["slug"], "--state", "open",
        "--limit", str(OPEN_PR_SCAN_LIMIT),
        "--json", "headRefName,url,isCrossRepository",
    ]) or []
    if len(prs) >= OPEN_PR_SCAN_LIMIT:
        raise RuntimeError(
            f"{repo['slug']} has {OPEN_PR_SCAN_LIMIT}+ open PRs; cannot tell whether a fix PR "
            f"for issue #{issue_number} is already open"
        )
    prefix = f"self-heal/issue-{issue_number}-"
    for pr in prs:
        if pr.get("isCrossRepository") is False and \
                str(pr.get("headRefName") or "").startswith(prefix):
            return pr["url"]
    return None


def quote_untrusted(repo: Dict[str, Any], text: str, limit: int) -> str:
    """Make diagnostic text (agent output, verify output, error messages) safe to post.

    The healer posts under the owner's login, so its comments pass the trust filter: any
    `<!--` in quoted text is defused, or a ledger marker inside it would count as the
    healer's own. Redaction runs before the cut, so the cut cannot leave part of a value.
    """
    return redact(repo, text).replace("<!--", "&lt;!--")[:limit]


def redact_comment(repo: Dict[str, Any], body: str) -> str:
    """Redact a comment body, leaving the healer's ledger markers byte-for-byte intact.

    A marker holds only what marker_blob wrote (attempt, timestamp, verdict, PR URL); a
    redaction inside it would corrupt the ledger the next tick parses. Quoted text has its
    markers defused by quote_untrusted, so every live marker here is the healer's own.
    """
    parts, last = [], 0
    for match in MARKER_RE.finditer(body):
        parts.append(redact(repo, body[last:match.start()]))
        parts.append(match.group(0))
        last = match.end()
    parts.append(redact(repo, body[last:]))
    return "".join(parts)


def post_issue_comment(repo: Dict[str, Any], issue_number: int, body: str) -> None:
    comment_file = STATE_DIR / "comment.md"
    comment_file.write_text(redact_comment(repo, body), encoding="utf-8")
    proc = gh([
        "issue", "comment", str(issue_number), "--repo", repo["slug"],
        "--body-file", str(comment_file),
    ])
    if proc.returncode != 0:
        log.error("posting issue comment failed: %s", proc.stderr.strip()[:300])


def marker_blob(attempt: int, verdict: str, pr_url: Optional[str] = None) -> str:
    payload: Dict[str, Any] = {
        "v": 1, "attempt": attempt, "ts": now_utc().isoformat(), "verdict": verdict,
    }
    if pr_url:
        payload["pr"] = pr_url
    return f"<!-- self-heal {json.dumps(payload)} -->"


class Eligibility:
    def __init__(self, ok: bool, reason: str, attempts: int = 0, alert: bool = False):
        self.ok = ok
        self.reason = reason
        self.attempts = attempts
        # True when the issue was refused because the healer could not read it safely: the
        # poller reports that to the user, unlike an ordinary "not yet" such as a cooldown.
        self.alert = alert


def check_eligibility(repo: Dict[str, Any], issue: Dict[str, Any], force: bool,
                      announce: bool = True) -> Eligibility:
    """announce=False for read-only callers (status) — never posts comments."""
    number = issue["number"]
    # Before anything else, --force included: force overrides the budget, and an unreadable
    # ledger means the budget itself is unknown.
    problem = thread_problem(issue)
    if problem:
        log.error("%s#%s: refusing to heal, its comment thread is unreliable: %s",
                  repo["name"], number, problem)
        return Eligibility(False, f"comment thread unreliable: {problem}", 0, alert=True)

    markers = parse_markers(issue)
    # An attempt is a run that actually LOOKED at the repo. A run whose own machinery broke
    # (see NEVER_EVALUATED) produced no evidence about fixability, so counting it would retire
    # the budget without ever having tried — and then blame the target repo for it.
    attempts = len([m for m in markers
                    if m.get("verdict") not in BOOKKEEPING | NEVER_EVALUATED])
    blocked = len([m for m in markers if m.get("verdict") in NEVER_EVALUATED])
    max_attempts = int(repo.get("max_attempts", 3))
    # Not counting them cannot mean retrying forever: a persistently broken healer would poll
    # this issue every tick until someone noticed. Its own, looser budget stops the thrash and
    # — crucially — escalates with a different sentence, naming the healer instead of the repo.
    max_blocked = int(repo.get("max_blocked_runs", 2 * max_attempts))

    pr_url = heal_pr_open(repo, number)
    if pr_url:
        return Eligibility(False, f"fix PR already open, awaiting review: {pr_url}", attempts)

    if force:
        return Eligibility(True, "forced", attempts)

    if attempts >= max_attempts:
        if announce and not any(m.get("verdict") == "EXHAUSTED" for m in markers):
            post_issue_comment(
                repo, number,
                f"🛑 Self-heal gave up after {attempts} attempt(s) — a human needs to look "
                f"at this one.\n\n{marker_blob(attempts, 'EXHAUSTED')}",
            )
            notify(f"{repo['name']}: self-heal exhausted after {attempts} attempts — needs you")
        return Eligibility(False, f"attempts exhausted ({attempts}/{max_attempts})", attempts)

    if blocked >= max_blocked:
        if announce and not any(m.get("verdict") == "HEALER_BLOCKED" for m in markers):
            post_issue_comment(
                repo, number,
                f"🩺 Self-heal could not RUN {blocked} time(s) — its own auth or setup is "
                f"broken, so this issue has never actually been evaluated. Nothing here "
                f"points at {repo['name']}; check the healer.\n\n"
                f"{marker_blob(attempts, 'HEALER_BLOCKED')}",
            )
            notify(f"healer blocked ({blocked} runs) — check its auth/setup, not {repo['name']}")
        return Eligibility(
            False, f"healer blocked ({blocked}/{max_blocked}) — check its auth/setup", attempts,
        )

    stamps = [parse_iso(m["ts"]) for m in markers if m.get("ts")]
    if stamps:
        cooldown = dt.timedelta(hours=float(repo.get("cooldown_hours", 6)))
        remaining = max(stamps) + cooldown - now_utc()
        if remaining > dt.timedelta(0):
            return Eligibility(
                False,
                f"cooling down, next attempt in {int(remaining.total_seconds()) // 60} min",
                attempts,
            )

    return Eligibility(True, "eligible", attempts)


# ------------------------------------------------------------ heal pipeline


def prepare_clone(repo: Dict[str, Any]) -> Path:
    WORK_DIR.mkdir(exist_ok=True)
    clone = WORK_DIR / repo["name"]
    branch = repo["default_branch"]
    if not (clone / ".git").exists():
        proc = gh(["repo", "clone", repo["slug"], str(clone)], timeout=600)
        if proc.returncode != 0:
            raise RuntimeError(f"clone failed: {proc.stderr.strip()[:300]}")
    for cmd in (
        ["git", "fetch", "origin"],
        ["git", "checkout", branch],
        ["git", "reset", "--hard", f"origin/{branch}"],
        ["git", "clean", "-fd"],  # deliberately not -x: keep .venv/node_modules caches
    ):
        proc = run_cmd(cmd, cwd=clone, timeout=300)
        if proc.returncode != 0:
            raise RuntimeError(f"{' '.join(cmd)} failed: {proc.stderr.strip()[:300]}")
    selfheal_dir = clone / ".selfheal"
    shutil.rmtree(selfheal_dir, ignore_errors=True)
    selfheal_dir.mkdir()
    return clone


def run_setup(repo: Dict[str, Any], clone: Path) -> None:
    timeout = int(repo.get("setup_timeout_minutes", 10)) * 60
    for cmd in repo.get("setup_cmds", []):
        proc = run_cmd(["bash", "-c", cmd], cwd=clone, timeout=timeout)
        if proc.returncode != 0:
            raise RuntimeError(
                f"setup command failed: {cmd}\n{tail(proc.stderr or proc.stdout, 30)}"
            )


def select_failed_run(repo: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The newest failed run of the repo's workflow that ran its own default-branch code.

    Asks GitHub for the default branch's recent failures, then re-checks branch and event on
    every row: the server-side filter narrows the query, the client-side check is the gate.
    Returns None when no run qualifies (the caller then reports "no failed run found").
    """
    branch = repo["default_branch"]
    runs = gh_json([
        "run", "list", "--repo", repo["slug"], "--workflow", repo["workflow_file"],
        "--status", "failure", "--branch", branch,
        "--limit", str(FAILED_RUN_SCAN_LIMIT),
        "--json", "databaseId,url,createdAt,event,headBranch",
    ])
    eligible = []
    for r in runs or []:
        if r.get("event") not in TRUSTED_RUN_EVENTS or r.get("headBranch") != branch:
            continue
        if not r.get("databaseId") or not r.get("url"):
            continue
        try:
            created = parse_iso(r["createdAt"])
        except (KeyError, TypeError, ValueError, AttributeError):
            continue  # an undatable row cannot be proven newest; skip it, never guess
        eligible.append((created, r))
    if not eligible:
        return None
    return max(eligible, key=lambda pair: pair[0])[1]


def gather_context(repo: Dict[str, Any], issue: Dict[str, Any], clone: Path) -> Dict[str, str]:
    """Collect failure evidence: issue text, failed-run log tail, artifacts.

    Only text from trusted authors and runs of the repo's own code reach the agent; see
    trusted_comments, issue_body_trusted (title and body) and select_failed_run.
    """
    comments = [
        c.get("body") or "" for c in trusted_comments(issue)
        if not MARKER_RE.search(c.get("body") or "")
    ]
    # The title is the author's text just as the body is, so one test gates both.
    if issue_body_trusted(repo, issue):
        issue_title = issue.get("title") or ""
        issue_context = issue.get("body") or "(no body)"
    else:
        issue_title = "(title omitted: untrusted author)"
        issue_context = ("(issue body omitted: the issue was not opened by the repo's failure "
                         "workflow or its owner, so its author is not trusted)")
    if comments:
        issue_context += "\n\nRecent comments:\n" + "\n---\n".join(comments[-3:])

    run_log, run_url = "(no failed run found)", ""
    try:
        run = select_failed_run(repo)
        if run:
            run_id, run_url = str(run["databaseId"]), run["url"]
            proc = gh(["run", "view", run_id, "--repo", repo["slug"], "--log-failed"],
                      timeout=180)
            if proc.returncode == 0 and proc.stdout.strip():
                run_log = tail(proc.stdout, int(repo.get("log_tail_lines", 150)))
            if repo.get("download_artifacts"):
                art_dir = clone / ".selfheal" / "artifacts"
                gh(["run", "download", run_id, "--repo", repo["slug"],
                    "--pattern", repo.get("artifact_pattern", "*"),
                    "--dir", str(art_dir)], timeout=180)
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        log.warning("failure-context gathering degraded: %s", exc)
        run_log = f"(could not fetch run log: {exc})"

    artifacts = []
    for path in sorted((clone / ".selfheal" / "artifacts").rglob("*.failure.json")):
        artifacts.append(f"`{path.name}`:\n```json\n{path.read_text()[:6000]}\n```")
    artifacts_text = "\n\n".join(artifacts) if artifacts else "(none)"

    return {"issue_title": issue_title, "issue_context": issue_context, "run_log": run_log,
            "run_url": run_url, "artifacts": artifacts_text}


def render_verify(repo: Dict[str, Any], clone: Path) -> Path:
    """Compose .selfheal/verify.sh = env exports (personal values) + committed script."""
    script_src = ROOT / repo["verify_script"]
    exports = "".join(
        f"export {key}={shlex.quote(str(val))}\n"
        for key, val in repo.get("verify_env", {}).items()
    )
    body = script_src.read_text(encoding="utf-8")
    rendered = clone / ".selfheal" / "verify.sh"
    rendered.write_text(
        "#!/bin/bash\n# Rendered by selfheal — env from config.json + "
        f"{repo['verify_script']}\n{exports}\n{body}",
        encoding="utf-8",
    )
    rendered.chmod(0o755)
    return rendered


def render_prompt(repo: Dict[str, Any], issue: Dict[str, Any], ctx: Dict[str, str],
                  clone: Path) -> str:
    template = PROMPT_TEMPLATE.read_text(encoding="utf-8")
    hints = "\n".join(f"- `{p}`" for p in repo.get("heal_hint_paths", [])) or "(explore)"
    replacements = {
        "{{REPO_NAME}}": repo["name"],
        "{{SLUG}}": repo["slug"],
        "{{DEFAULT_BRANCH}}": repo["default_branch"],
        "{{PURPOSE}}": repo.get("purpose", ""),
        "{{REPO_NOTES}}": repo.get("repo_notes", ""),
        "{{ISSUE_NUMBER}}": str(issue["number"]),
        "{{ISSUE_TITLE}}": ctx["issue_title"],  # trust-gated in gather_context
        "{{ISSUE_CONTEXT}}": ctx["issue_context"][:4000],
        "{{RUN_LOG_TAIL}}": ctx["run_log"][:12000],
        "{{ARTIFACTS}}": ctx["artifacts"][:20000],
        "{{HINT_PATHS}}": hints,
        "{{ALLOWED_CHANGE_GLOBS}}": ", ".join(f"`{g}`" for g in repo["allowed_change_globs"]),
        "{{SUCCESS_CRITERIA}}": repo.get("success_criteria", "the verify script exits 0"),
    }
    for placeholder, value in replacements.items():
        template = template.replace(placeholder, value)
    (clone / ".selfheal" / "prompt.md").write_text(template, encoding="utf-8")
    return template


def stored_oauth_token() -> Optional[str]:
    """The long-lived `claude setup-token` credential, read from the login Keychain.

    Absent is a normal state (the healer falls back to whatever interactive session
    exists), so a miss is quiet. The value is never logged or echoed.
    """
    proc = subprocess.run(
        ["security", "find-generic-password", "-s", TOKEN_KEYCHAIN_SERVICE,
         "-a", TOKEN_KEYCHAIN_ACCOUNT, "-w"],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def agent_env(token: Optional[str] = _UNSET) -> Dict[str, str]:
    """Environment for every `claude` invocation — probe and heal sessions alike.

    Strips inherited ANTHROPIC_*/CLAUDE* vars so a nested session's context (or a
    stray API key, which outranks subscription auth and would bill per token) can
    never leak in, then injects the long-lived OAuth token when one is stored.

    That token outranks the interactive `/login` credential in the CLI's auth
    precedence, which is the point: interactive logins expire by design every few
    weeks, and an unattended healer must not depend on one being alive.

    `token` is a parameter so tests can exercise this purely; the default reads the
    Keychain. Pass None explicitly to force the no-token path.
    """
    if token is _UNSET:
        token = stored_oauth_token()
    env = dict(os.environ)
    for key in list(env):
        if key.startswith(("ANTHROPIC_", "CLAUDE")):
            env.pop(key)
    if token:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    return env


def run_agent(repo: Dict[str, Any], cfg: Dict[str, Any], prompt: str, clone: Path,
              tag: str) -> Tuple[str, str]:
    """Run headless Claude Code. Returns (verdict, result_text)."""
    cmd = [
        claude_bin(cfg), "-p", prompt,
        "--permission-mode", "acceptEdits",
        "--allowedTools", ",".join(repo["allowed_tools"]),
        "--model", repo.get("model", "sonnet"),
        "--output-format", "json",
    ]
    if repo.get("fallback_model"):
        cmd += ["--fallback-model", repo["fallback_model"]]
    timeout = int(repo.get("claude_timeout_minutes", 30)) * 60
    log.info("running headless claude (model=%s, timeout=%ss)", repo.get("model", "sonnet"),
             timeout)
    proc = subprocess.Popen(
        cmd, cwd=str(clone), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, start_new_session=True, env=agent_env(),
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        log.error("claude session exceeded %ss — killing process group", timeout)
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=10)
        except (subprocess.TimeoutExpired, ProcessLookupError):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        return "TIMEOUT", ""

    envelope_path = LOG_DIR / f"heal-{tag}.json"
    envelope_path.write_text(
        json.dumps({"stdout": stdout, "stderr": tail(stderr or "", 100)}), encoding="utf-8"
    )
    log.info("agent transcript envelope: %s", envelope_path)

    try:
        envelope = json.loads(stdout)
    except json.JSONDecodeError:
        log.error("agent produced no JSON envelope (rc=%s): %.200s", proc.returncode, stderr)
        return "AGENT_ERROR", ""
    result_text = envelope.get("result") or ""
    if envelope.get("is_error"):
        log.error("agent reported error: %.300s", result_text)
        return "AGENT_ERROR", result_text
    matches = VERDICT_RE.findall(result_text)
    if not matches:
        log.error("agent output missing VERDICT line — treating as GAVE_UP")
        return "GAVE_UP", result_text
    return matches[-1], result_text


def head_is_origin(repo: Dict[str, Any], clone: Path) -> bool:
    """Is the clone's HEAD still exactly origin/<default_branch>, where prepare_clone put it?

    If not, commits were made inside the clone. `git status` and the staged diff cannot see
    them, but `git push` would send them, so both the scope check and publish_fix refuse.
    Fails closed: a ref that cannot be resolved counts as moved.
    """
    def rev(ref: str) -> Optional[str]:
        proc = run_cmd(["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
                       cwd=clone, timeout=60)
        return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None

    head = rev("HEAD")
    return head is not None and head == rev(f"refs/remotes/origin/{repo['default_branch']}")


def classify_changes(repo: Dict[str, Any], clone: Path) -> Tuple[List[str], List[str]]:
    """Split working-tree changes into (candidates, violations) — ignores ignore_globs.

    Commits made in the clone are a violation on their own (see head_is_origin).
    """
    proc = run_cmd(["git", "status", "--porcelain"], cwd=clone, timeout=60)
    ignore = list(repo.get("ignore_globs", [])) + [".selfheal/*", "HEAL_REPORT.md"]
    allowed = repo["allowed_change_globs"]
    candidates, violations = [], []
    if not head_is_origin(repo, clone):
        violations.append(f"(commits made in the clone, off origin/{repo['default_branch']})")
    for line in proc.stdout.splitlines():
        path = line[3:].strip().strip('"')
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        if any(fnmatch.fnmatch(path, g) for g in ignore):
            continue
        if path.startswith(".github/") or path.startswith(".git/"):
            violations.append(path)
        elif any(fnmatch.fnmatch(path, g) for g in allowed):
            candidates.append(path)
        else:
            violations.append(path)
    return candidates, violations


def reset_clone(clone: Path, branch: str) -> None:
    run_cmd(["git", "checkout", branch], cwd=clone, timeout=60)
    run_cmd(["git", "reset", "--hard", f"origin/{branch}"], cwd=clone, timeout=60)
    run_cmd(["git", "clean", "-fd"], cwd=clone, timeout=60)


def independent_verify(repo: Dict[str, Any], clone: Path) -> Tuple[bool, str]:
    timeout = int(repo.get("verify_timeout_minutes", 15)) * 60
    try:
        proc = run_cmd(["bash", ".selfheal/verify.sh"], cwd=clone, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"verify timed out after {timeout}s"
    output = tail((proc.stdout or "") + "\n" + (proc.stderr or ""), 40)
    return proc.returncode == 0, output


def read_heal_report(repo: Dict[str, Any], clone: Path) -> str:
    """The agent's report, redacted before it is cut to length (it is published)."""
    report = clone / "HEAL_REPORT.md"
    if report.exists():
        return redact(repo, report.read_text(encoding="utf-8"))[:4000]
    return ""


def summary_line(heal_report: str, issue_number: int) -> str:
    for line in heal_report.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and not line.startswith("**"):
            return line[:72]
    return f"automated extraction fix for issue #{issue_number}"


def staged_verify_env_keys(repo: Dict[str, Any], clone: Path) -> List[str]:
    """verify_env keys whose value appears on any added line of what would be published.

    The diff runs from origin/<default_branch> to the index, the whole range a push of the
    next commit would send. Renames are off, so a renamed file shows as an added file whose
    `+++ b/<path>` line carries its new name (a value in a file name is published just the
    same); paths are printed unescaped so a non-ASCII value in one still matches.
    Fails closed: if the diff cannot be read, nothing is published.
    """
    values = _redactable_values(repo)
    if not values:
        return []
    base = f"refs/remotes/origin/{repo['default_branch']}"
    proc = run_cmd(["git", "-c", "core.quotePath=false", "diff", "--cached", "--no-renames",
                    "--text", "--no-color", "--no-ext-diff", "--unified=0", base, "--"],
                   cwd=clone, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(f"git diff --cached {base} failed: {tail(proc.stderr, 5)}")
    added = [line for line in proc.stdout.splitlines() if line.startswith("+")]
    return sorted({key for value, key in values.items() if any(value in l for l in added)})


def publish_fix(repo: Dict[str, Any], issue: Dict[str, Any], clone: Path, attempt: int,
                candidates: List[str], heal_report: str, verify_output: str,
                run_url: str) -> str:
    """Branch, commit (authored as the user, no co-author trailer), push, open PR.

    Everything published here passes through redact(): the commit message, PR title and PR
    body. The pushed diff itself cannot be redacted without changing the fix, so a diff that
    adds a configured verify_env value is refused before anything is committed.
    """
    number = issue["number"]
    branch = f"self-heal/issue-{number}-a{attempt}"
    heal_report = redact(repo, heal_report)
    # From the redacted report: summary_line cuts at 72 chars and must not cut a value.
    summary = summary_line(heal_report, number)
    subject = redact(repo, f"{repo.get('commit_prefix', 'fix')}: {summary}")
    commit_body = redact(repo, "Automated self-heal for the failed scheduled scrape.\n\n"
                               f"Fixes #{number}")

    def run_step(cmd: List[str]) -> None:
        proc = run_cmd(cmd, cwd=clone, timeout=300)
        if proc.returncode != 0:
            raise RuntimeError(f"{' '.join(cmd[:3])} failed: {tail(proc.stderr, 15)}")

    # The push sends HEAD's history, so HEAD must hold nothing beyond origin's: then the
    # scanned diff below is exactly what is published.
    if not head_is_origin(repo, clone):
        raise RuntimeError(
            f"the clone's HEAD is not origin/{repo['default_branch']} (commits were made in "
            f"the clone); refusing to commit or push"
        )
    run_step(["git", "checkout", "-B", branch])
    run_step(["git", "add", "--"] + candidates)
    leaked = staged_verify_env_keys(repo, clone)
    if leaked:
        raise RuntimeError(
            f"the staged fix adds the configured verify_env value of {', '.join(leaked)}; "
            f"refusing to commit or push it"
        )
    run_step(["git", "commit", "-m", subject, "-m", commit_body])
    run_step(["git", "push", "-u", "origin", branch, "--force-with-lease"])

    pr_body = redact(repo, (
        f"Automated fix from the [self-healing pipeline]"
        f"(https://github.com/Ali0600/self-healing-script) — review the diff "
        f"before merging.\n\n"
        f"### Heal report\n\n{heal_report or '(agent wrote no report)'}\n\n"
        f"### Independent verification (orchestrator re-run)\n\n```\n{verify_output}\n```\n\n"
        f"Failed run: {run_url or '(unknown)'}\n\nFixes #{number}\n"
    ))
    body_file = clone / ".selfheal" / "pr-body.md"
    body_file.write_text(pr_body, encoding="utf-8")
    proc = gh([
        "pr", "create", "--repo", repo["slug"], "--base", repo["default_branch"],
        "--head", branch, "--title", redact(repo, f"self-heal: {summary}"),
        "--body-file", str(body_file),
    ], timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"gh pr create failed: {tail(proc.stderr, 15)}")
    pr_url = proc.stdout.strip().splitlines()[-1]

    gh(["pr", "edit", pr_url, "--add-label", "self-heal"])  # best-effort
    if repo.get("merge_policy", "pr") == "automerge":
        proc = gh(["pr", "merge", pr_url, "--auto", "--squash"])
        if proc.returncode != 0:
            log.warning("enabling auto-merge failed: %s", tail(proc.stderr, 5))
    return pr_url


def heal_issue(repo: Dict[str, Any], cfg: Dict[str, Any], issue: Dict[str, Any],
               attempt: int) -> None:
    """Run the full heal pipeline for one issue. Always announces the outcome."""
    number = issue["number"]
    max_attempts = int(repo.get("max_attempts", 3))
    cooldown = repo.get("cooldown_hours", 6)
    tag = f"{repo['name']}-{number}-{now_utc().strftime('%Y%m%d-%H%M%S')}"
    log.info("=== healing %s#%s (attempt %s/%s) ===", repo["slug"], number, attempt,
             max_attempts)

    verdict, detail, pr_url, run_url = "SETUP_FAILED", "", None, ""
    clone: Optional[Path] = None
    try:
        clone = prepare_clone(repo)
        run_setup(repo, clone)

        verdict = "CONTEXT_FAILED"
        ctx = gather_context(repo, issue, clone)
        run_url = ctx["run_url"]
        render_verify(repo, clone)
        prompt = render_prompt(repo, issue, ctx, clone)

        verdict, agent_text = run_agent(repo, cfg, prompt, clone, tag)
        heal_report = read_heal_report(repo, clone) if clone else ""
        detail = heal_report or redact(repo, agent_text)[-1500:]

        if verdict == "FIXED":
            candidates, violations = classify_changes(repo, clone)
            if violations:
                log.error("scope violation: %s", violations)
                verdict, detail = "SCOPE_VIOLATION", f"out-of-scope paths: {violations}"
            elif not candidates:
                verdict = "NO_CHANGES"
            else:
                ok, verify_output = independent_verify(repo, clone)
                detail = f"{detail}\n\nverify output:\n{verify_output}"
                if not ok:
                    verdict = "VERIFY_FAILED"
                else:
                    try:
                        pr_url = publish_fix(repo, issue, clone, attempt, candidates,
                                             heal_report, verify_output, run_url)
                        verdict = "PR_OPENED"
                    except RuntimeError as exc:
                        verdict, detail = "PUSH_FAILED", str(exc)
    except RuntimeError as exc:
        detail = str(exc)
        log.error("heal aborted at %s: %s", verdict, detail)
    finally:
        if clone is not None:
            shutil.rmtree(clone / ".selfheal", ignore_errors=True)
            reset_clone(clone, repo["default_branch"])

    # --- announce, always: issue comment + notification + log -----------------
    if verdict == "PR_OPENED":
        comment = (
            f"🤖 Self-heal attempt {attempt}/{max_attempts} **opened a fix PR**: {pr_url}\n\n"
            f"The fix was verified locally against the live site by an independent re-run "
            f"of the verify script. Review and merge to close this issue.\n\n"
            f"{marker_blob(attempt, verdict, pr_url)}"
        )
        notify(f"{repo['name']}: fix PR ready — {pr_url}")
    elif verdict in NEVER_EVALUATED:
        # Not "attempt N finished without a fix" — nothing was attempted. Saying otherwise is
        # what made the 2026-08-09 comments read as a verdict on the repo.
        hint = FAILURE_HINTS.get(verdict, "unexpected failure")
        excerpt = quote_untrusted(repo, detail.strip(), 2500) or "(no diagnostic output)"
        comment = (
            f"🩺 Self-heal **could not run** (`{verdict}`: {hint}).\n\n"
            f"This is the healer's own machinery, not a finding about this repo, so it does "
            f"**not** count against the {max_attempts}-attempt budget "
            f"(still {attempt - 1}/{max_attempts} used). Retrying after a {cooldown}h "
            f"cooldown.\n\n"
            f"<details><summary>Diagnostics</summary>\n\n{excerpt}\n\n</details>\n\n"
            f"{marker_blob(attempt, verdict)}"
        )
        notify(f"healer could not run ({verdict}) — check its auth/setup")
    else:
        hint = FAILURE_HINTS.get(verdict, "unexpected failure")
        retry = (
            f"Next automatic attempt after a {cooldown}h cooldown."
            if attempt < max_attempts
            else "That was the last automatic attempt — a human needs to take over."
        )
        excerpt = quote_untrusted(repo, detail.strip(), 2500) or "(no diagnostic output)"
        comment = (
            f"🤖 Self-heal attempt {attempt}/{max_attempts} finished **without a fix** "
            f"(`{verdict}`: {hint}). {retry}\n\n"
            f"<details><summary>Diagnostics</summary>\n\n{excerpt}\n\n</details>\n\n"
            f"{marker_blob(attempt, verdict)}"
        )
        notify(f"{repo['name']}: heal attempt {attempt} → {verdict}")
    post_issue_comment(repo, issue["number"], comment)
    log.info("=== heal finished: %s ===", verdict)


# ------------------------------------------------------------- entrypoints


def parse_probe(stdout: str, stderr: str, returncode: int) -> Tuple[bool, str]:
    """Judge the auth probe by its JSON envelope. Returns (ok, message).

    The process exit code is NOT the verdict: `claude -p` also exits non-zero when
    something peripheral to the turn fails (a user hook cancelled, a plugin sync), and
    the real outcome — including "OAuth session expired" — is reported inside the
    envelope's `result`. Reading the exit code and quoting stderr made this healer blame
    an innocent SessionEnd hook for an expired login, so judge the outcome, not the proxy.
    """
    try:
        envelope = json.loads(stdout)
    except (json.JSONDecodeError, TypeError):
        detail = tail(stderr or "", 5).strip() or "(no output)"
        return False, f"probe produced no JSON envelope (exit {returncode}): {detail}"

    result = str(envelope.get("result") or "").strip()
    if envelope.get("is_error"):
        return False, result or f"probe reported an error (exit {returncode})"
    return True, result


def auth_is_expired(message: str) -> bool:
    """Is this probe failure specifically a dead login (fixable only by the user)?"""
    lowered = message.lower()
    return "oauth" in lowered or "authenticate" in lowered or "log in" in lowered


def auth_source_label(token: Optional[str]) -> str:
    return "stored long-lived token" if token else "interactive keychain session"


def auth_expired_advice(token: Optional[str], message: str) -> str:
    """What the user should actually DO, which differs by which credential died."""
    if token:
        fix = ("the stored long-lived token was rejected — it may have hit its ~1 year "
               "expiry or been revoked. Regenerate with `claude setup-token`, then "
               "`python3 bin/selfheal.py set-token`")
    else:
        fix = ("Claude login expired — run `claude` once in a terminal to re-login. "
               "Interactive logins expire every few weeks by design; for unattended use "
               "run `claude setup-token` and store it with "
               "`python3 bin/selfheal.py set-token` (~1 year, survives login expiry)")
    return f"{fix}; healing is paused until then. (probe said: {message})"


def preflight(cfg: Dict[str, Any]) -> None:
    proc = gh(["auth", "status"])
    if proc.returncode != 0:
        raise RuntimeError(f"gh auth failed: {tail(proc.stderr, 5)}")
    if claude_auth_stale():
        token = stored_oauth_token()
        log.info("proving claude auth non-interactively via %s (marker missing or older "
                 "than %sh)…", auth_source_label(token), CLAUDE_AUTH_TTL_H)
        proc = subprocess.run(
            [claude_bin(cfg), "-p", "Reply with exactly: OK", "--output-format", "json",
             "--model", "haiku", "--settings", PROBE_SETTINGS],
            capture_output=True, text=True, timeout=120, env=agent_env(token),
        )
        ok, message = parse_probe(proc.stdout, proc.stderr, proc.returncode)
        if not ok:
            if auth_is_expired(message):
                raise RuntimeError(auth_expired_advice(token, message))
            raise RuntimeError(f"claude auth probe failed: {message}")
        if proc.returncode != 0:
            # The turn itself succeeded, so auth is fine; something peripheral exited
            # non-zero. Record it (never swallow), but don't fail the healer over it.
            log.warning("auth probe succeeded but exited %s: %s",
                        proc.returncode, tail(proc.stderr, 3).strip() or "(no stderr)")
        CLAUDE_AUTH_MARKER.parent.mkdir(exist_ok=True)
        CLAUDE_AUTH_MARKER.write_text(now_utc().isoformat(), encoding="utf-8")
        log.info("claude auth OK — marker refreshed")


def announce_failure(error: str, label: str = "selfheal poll failed") -> None:
    """Log every failed tick; notify only when the failure is NEW or has gone stale.

    A poller that fails identically every 30 minutes would otherwise fire 48 identical
    notifications a day, which trains the user to ignore the one that matters.
    """
    signature = error.strip().splitlines()[0][:200] if error.strip() else "unknown failure"
    previous: Dict[str, Any] = {}
    try:
        previous = json.loads(LAST_FAILURE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        pass

    should_notify = True
    if previous.get("signature") == signature:
        try:
            age = now_utc() - parse_iso(previous["ts"])
            should_notify = age >= dt.timedelta(hours=FAILURE_RENOTIFY_H)
        except (KeyError, ValueError):
            should_notify = True

    if not should_notify:
        log.info("same failure as last tick — notification suppressed (re-notify after %sh)",
                 FAILURE_RENOTIFY_H)
        return

    notify(signature if auth_is_expired(signature) else f"{label}: {signature}")
    try:
        STATE_DIR.mkdir(exist_ok=True)
        LAST_FAILURE_PATH.write_text(
            json.dumps({"signature": signature, "ts": now_utc().isoformat()}), encoding="utf-8"
        )
    except OSError as exc:
        log.warning("could not record failure state: %s", exc)


def cmd_set_token(clear: bool) -> int:
    """Store (or remove) the long-lived `claude setup-token` credential in the Keychain."""
    if clear:
        proc = subprocess.run(
            ["security", "delete-generic-password", "-s", TOKEN_KEYCHAIN_SERVICE,
             "-a", TOKEN_KEYCHAIN_ACCOUNT],
            capture_output=True, text=True,
        )
        if proc.returncode == 0:
            print("Removed. The healer will fall back to the interactive keychain session.")
        else:
            print("No stored token to remove.")
        return 0

    print("Generate one with:  claude setup-token")
    print("Paste it below (input is hidden, never echoed or stored in shell history).")
    try:
        token = getpass.getpass("Token: ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\nAborted — nothing stored.")
        return 1
    if not token:
        print("Empty input — nothing stored.")
        return 1
    if " " in token or "\n" in token:
        print("That value contains whitespace — paste the token only.")
        return 1
    if not token.startswith("sk-ant-oat"):
        # Warn, don't refuse: the prefix is an observed convention, not a contract, and
        # refusing on it would block a valid token if the format ever changes. The probe
        # below is the real check.
        print("Note: that doesn't look like a `claude setup-token` value "
              "(expected an sk-ant-oat… prefix) — storing it anyway.")

    proc = subprocess.run(
        ["security", "add-generic-password", "-U", "-s", TOKEN_KEYCHAIN_SERVICE,
         "-a", TOKEN_KEYCHAIN_ACCOUNT, "-w", token,
         "-D", "selfheal long-lived Claude token",
         "-j", "Used by ~/self-healing-script to authenticate headless claude -p runs"],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        print(f"Keychain write failed: {proc.stderr.strip()[:200]}")
        return 1

    if stored_oauth_token() != token:
        print("Stored, but reading it back gave a different value — check Keychain Access.")
        return 1

    # A stored credential is not a working one; force the next tick to re-prove it.
    CLAUDE_AUTH_MARKER.unlink(missing_ok=True)
    LAST_FAILURE_PATH.unlink(missing_ok=True)
    print("Stored in the login Keychain. The healer will now authenticate with this token,")
    print("independent of your interactive login. Verify with:  python3 bin/selfheal.py poll")
    return 0


def end_tick(alerts: List[str]) -> None:
    """Close a tick that did not crash.

    A tick that refused an issue it could not read safely (Eligibility.alert) is not healthy:
    it is announced, and its failure record is kept so the same refusal every 30 minutes
    notifies once, not every tick. Only a tick with no alerts clears the record.
    """
    if alerts:
        announce_failure("; ".join(alerts), label="selfheal skipped")
    else:
        LAST_FAILURE_PATH.unlink(missing_ok=True)  # healthy tick: the next fault is news


def cmd_poll(force: bool = False) -> int:
    STATE_DIR.mkdir(exist_ok=True)
    lock_file = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.info("another selfheal run holds the lock — exiting")
        return 0
    try:
        cfg = load_config()
        preflight(cfg)
        alerts: List[str] = []
        for repo in cfg["repos"]:
            issues = open_failure_issues(repo)
            if not issues:
                log.info("%s: no open %s issues", repo["name"],
                         repo.get("failure_label", "scrape-failure"))
                continue
            for issue in issues:
                elig = check_eligibility(repo, issue, force)
                if not elig.ok:
                    log.info("%s#%s: skip — %s", repo["name"], issue["number"], elig.reason)
                    if elig.alert:
                        alerts.append(f"{repo['name']}#{issue['number']} {elig.reason}")
                    continue
                heal_issue(repo, cfg, issue, elig.attempts + 1)
                end_tick(alerts)
                return 0  # at most one heal per tick
        log.info("tick complete — nothing to heal")
        end_tick(alerts)
        return 0
    except Exception as exc:  # noqa: BLE001 — top-level: announce, never die silently
        log.exception("poll tick failed")
        announce_failure(str(exc))
        return 1
    finally:
        fcntl.flock(lock_file, fcntl.LOCK_UN)
        lock_file.close()


def cmd_heal(repo_name: str, issue_number: Optional[int], force: bool) -> int:
    cfg = load_config()
    repos = [r for r in cfg["repos"] if r["name"] == repo_name]
    if not repos:
        log.error("no repo named %r in config.json", repo_name)
        return 1
    repo = repos[0]
    preflight(cfg)
    issues = open_failure_issues(repo)
    if issue_number:
        issues = [i for i in issues if i["number"] == issue_number]
    if not issues:
        log.error("no matching open %s issue in %s",
                  repo.get("failure_label", "scrape-failure"), repo["slug"])
        return 1
    issue = issues[0]
    elig = check_eligibility(repo, issue, force)
    if not elig.ok:
        log.error("not eligible: %s (use --force to override)", elig.reason)
        return 1
    heal_issue(repo, cfg, issue, elig.attempts + 1)
    return 0


def cmd_doctor(fast: bool) -> int:
    failures: List[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        print(f"  [{'ok' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
        if not ok:
            failures.append(name)

    print("selfheal doctor")
    try:
        cfg = load_config()
        check("config.json parses + required keys", True,
              f"{len(cfg['repos'])} repo(s)")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        check("config.json parses + required keys", False, str(exc))
        return 1

    check("gh auth", gh(["auth", "status"]).returncode == 0)
    source = auth_source_label(stored_oauth_token())
    try:
        CLAUDE_AUTH_MARKER.unlink(missing_ok=True)  # force a fresh auth proof
        preflight(cfg)
        check(f"claude non-interactive auth ({source})", True)
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        check(f"claude non-interactive auth ({source})", False, str(exc)[:200])

    for repo in cfg["repos"]:
        name = repo["name"]
        try:
            labels = gh_json(["label", "list", "--repo", repo["slug"], "--json", "name"])
            have = {l["name"] for l in labels or []}
            check(f"{name}: labels exist", {"scrape-failure", "self-heal"} <= have,
                  "run ./install.sh to create missing labels" if not
                  ({"scrape-failure", "self-heal"} <= have) else "")
        except RuntimeError as exc:
            check(f"{name}: labels exist", False, str(exc)[:150])
        try:
            clone = prepare_clone(repo)
            check(f"{name}: clone + reset", True, str(clone))
            proc = run_cmd(["git", "push", "--dry-run", "origin",
                            repo["default_branch"]], cwd=clone, timeout=60)
            check(f"{name}: push auth (dry-run)", proc.returncode == 0,
                  tail(proc.stderr, 3) if proc.returncode != 0 else "")
            if not fast:
                run_setup(repo, clone)
                check(f"{name}: setup_cmds", True)
                render_verify(repo, clone)
                ok, output = independent_verify(repo, clone)
                check(f"{name}: verify script on unbroken {repo['default_branch']}", ok,
                      output.splitlines()[-1] if output else "")
                reset_clone(clone, repo["default_branch"])
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            check(f"{name}: clone/setup/verify", False, str(exc)[:200])

    print(f"\ndoctor: {'all checks passed' if not failures else f'{len(failures)} FAILURE(S)'}")
    return 0 if not failures else 1


def cmd_status() -> int:
    cfg = load_config()
    for repo in cfg["repos"]:
        print(f"\n{repo['slug']}:")
        label = repo.get("failure_label", "scrape-failure")
        issues = open_failure_issues(repo)
        if not issues:
            print(f"  no open {label} issues")
            continue
        for issue in issues:
            elig = check_eligibility(repo, issue, force=False, announce=False)
            pr = heal_pr_open(repo, issue["number"])
            print(f"  #{issue['number']} {issue['title']!r}: attempts={elig.attempts}, "
                  f"{'PR: ' + pr if pr else elig.reason}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("poll", help="one poller tick (launchd entrypoint)")
    heal_parser = sub.add_parser("heal", help="heal one repo now")
    heal_parser.add_argument("--repo", required=True)
    heal_parser.add_argument("--issue", type=int, default=None)
    heal_parser.add_argument("--force", action="store_true",
                             help="ignore cooldown/attempt limits (verify gates still apply)")
    doctor_parser = sub.add_parser("doctor", help="preflight checks")
    doctor_parser.add_argument("--fast", action="store_true",
                               help="skip setup_cmds + live verify runs")
    sub.add_parser("status", help="show open issues / attempts / PRs")
    token_parser = sub.add_parser(
        "set-token", help="store the long-lived `claude setup-token` credential")
    token_parser.add_argument("--clear", action="store_true",
                              help="remove the stored token instead")
    # Deliberately ACCEPT a pasted token here so we can refuse it with an explanation.
    # argparse's default "unrecognized arguments" error says nothing about the fact that
    # the value just landed in shell history and in every process list on the machine —
    # which is the part the user needs to act on.
    token_parser.add_argument("leaked", nargs="*", help=argparse.SUPPRESS)
    args = parser.parse_args()

    setup_logging()
    if args.command == "poll":
        return cmd_poll()
    if args.command == "heal":
        return cmd_heal(args.repo, args.issue, args.force)
    if args.command == "set-token":
        if args.leaked:
            print("That token was passed as a command-line argument, so it is now in your")
            print("shell history and was visible to every process on this machine via `ps`.")
            print("It was NOT stored. Treat it as compromised:")
            print("  1. generate a replacement:  claude setup-token")
            print("  2. run `python3 bin/selfheal.py set-token` with NO argument and paste")
            print("     at the hidden prompt")
            print("  3. remove the exposed line from ~/.zsh_history")
            return 1
        return cmd_set_token(args.clear)
    if args.command == "doctor":
        return cmd_doctor(args.fast)
    return cmd_status()


if __name__ == "__main__":
    sys.exit(main())
