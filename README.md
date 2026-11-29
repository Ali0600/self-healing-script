# self-healing-script

Sometimes a repo's CI breaks and nobody is watching. A scraped site changes its
markup. A half-finished refactor stops the build. This pipeline notices. It runs
a **headless Claude Code session on my Mac** to fix the break. It proves the fix
by running the real thing. Then it opens a pull request. I review and merge, and
the issue closes itself.

```
 target repo (GitHub Actions)                     this Mac (launchd, every 30 min)
┌──────────────────────────────┐                 ┌────────────────────────────────────┐
│ scheduled job fails           │                 │ poller finds the issue             │
│   └─ opens issue              │   gh (poll)     │   └─ dedicated clone, fresh reset  │
│      label: <failure_label> ──┼────────────────▶│      └─ headless `claude -p`       │
│                               │                 │         fixes the break, iterates  │
│ next green run                │                 │         against verify script      │
│   └─ auto-closes the issue ◀──┼──┐              │      └─ orchestrator re-verifies   │
└──────────────────────────────┘  │              │         INDEPENDENTLY, then pushes │
                                   │  PR: Fixes #n│         branch + opens PR ─────────┼──▶ human review
                                   └──────────────┴────────────────────────────────────┘
```

Currently healing:

| repo | what breaks | failure label |
|---|---|---|
| [grocery-helper](https://github.com/Ali0600/grocery-helper) | JSON-endpoint scrapers | `scrape-failure` |
| [clothing-sales-tracker](https://github.com/Ali0600/clothing-sales-tracker) | Playwright DOM scraping | `scrape-failure` |
| [preflight-landing](https://github.com/Ali0600/preflight-landing) | Next.js lint + build | `build-failure` |

One config file. Zero repo-specific code in the orchestrator. The landing page
was onboarded without touching `selfheal.py` at all. That is what "generic" was
supposed to mean.

## Why local, not CI?

clothing-sales-tracker's first healer ran inside GitHub Actions. Moving it to
the Mac bought three things:

- **Subscription auth, not API billing** — headless `claude -p` signs in with
  the Mac's keychain OAuth (a Claude subscription). It needs no
  `ANTHROPIC_API_KEY` secret that bills per token.
- **A residential German IP** — the target sites are `*.de` retailers. GitHub
  Actions runners come from Azure US/EU ranges. Those can see different
  regional content or hit bot walls. The Mac checks the fix from the same
  place a real user sits.
- **One pipeline for every repo** — onboarding a new scraper takes a config
  block and a verify script. You do not copy a workflow.

## How it works

`bin/selfheal.py poll` runs under launchd (macOS's job scheduler) every 30 min.
It does at most **one heal per tick**:

1. **Find work** — look for open issues labeled `scrape-failure` in each
   configured repo. The repo's own scrape workflow opens and closes them;
   snippets live in [`docs/workflows/`](docs/workflows).
2. **Check eligibility** — skip if a fix PR is already open, the attempt
   budget is spent, or the cooldown has not passed. State lives in hidden
   `<!-- self-heal {...} -->` marker comments **on the issue itself**. GitHub
   is the durable state machine. You can wipe the Mac without losing history.
   The whole thread is read, not just the first page of comments. An issue
   whose thread cannot be read in full, or whose comments come back without
   GitHub's author association, is refused and reported, never guessed at.

   Some runs break in their *own* machinery (`AGENT_ERROR`, `SETUP_FAILED`,
   `CONTEXT_FAILED`). Those never looked at the target, so they spend no
   attempt. They have their own looser `max_blocked_runs` budget. When they
   escalate, they name the healer, not the repo. This matters. In August, two
   expired-OAuth runs burned a repo's entire budget. They announced that a
   human was needed — on a repo whose bug was already fixed.
3. **Prepare** — use a dedicated clone under `work/` (never my working
   checkouts). Hard-reset it to `origin/main`. Run the repo's `setup_cmds`.
4. **Gather evidence** — the issue thread (trusted authors only; see the
   security model), the `--log-failed` tail of the newest failed run of the
   repo's own default-branch code, and failure artifacts (for example
   clothing's `stage`/`expectedCount`/`htmlSnippet`).
5. **Heal** — run headless `claude -p` with a rendered prompt and a **scoped
   tool allowlist**. A wall-clock limit ends it (`SIGTERM`→`SIGKILL` on the
   process group). The agent's loop: reproduce with the verify script *first*,
   edit as little as possible, re-verify, write `HEAL_REPORT.md`, and end with
   a machine-readable verdict: `FIXED | CANNOT_REPRODUCE | SITE_DOWN | GAVE_UP`.
6. **Gate** — the orchestrator does not trust the agent. It re-runs the verify
   script itself. It diffs the working tree against `allowed_change_globs`.
   Any out-of-scope edit — including anything under `.github/` — throws away
   the whole heal, and so does any commit made inside the clone.
7. **Publish** — create branch `self-heal/issue-<n>-a<k>`, commit, push, and
   open a PR with the heal report and verification output (`Fixes #n`).
   Merging deploys the fix and closes the issue. The next green scheduled
   scrape would close it too.
8. **Announce, always** — every outcome (success *or any failure*) posts an
   issue comment, fires a macOS notification, and writes a log line. A
   degraded pipeline is never silent.

### Fail-closed by construction

Nothing can talk the gate into passing. A heal only publishes if the
**orchestrator's own** verify run exits 0. "Verify couldn't run" counts as a
failure, not a skip. Verify scripts check *outcomes*, not stand-ins.
grocery-helper's scrapers fall back to sample data on error, so its script
requires zero `(sample)` stores and non-NULL raw payloads. clothing's snapshot
is committed, so its script checks that `scrapedAt` is fresh, not just the row
count.

### Security model

Scraped web content flows into an LLM's context. So the design assumes someone
will try prompt injection (hiding instructions for the agent inside a web page)
sooner or later:

- **only trusted authors steer it**. Who wrote a piece of text is decided in
  code, from what GitHub reports, not by asking the agent to be careful. A
  comment reaches the agent, and a `<!-- self-heal -->` ledger marker counts,
  only if GitHub's `authorAssociation` for it is `OWNER`, `MEMBER` or
  `COLLABORATOR`. The issue title and body are read only when the issue was
  opened by the repo's own failure workflow or by its owner. An open
  `self-heal/...` PR counts as the healer's own only when its branch lives in
  the repo itself, not in a fork. Run logs and artifacts
  come only from failed runs on the default branch started by `push`,
  `schedule` or `workflow_dispatch`. Text the healer quotes in its own
  comments (agent output, error messages) has HTML comments defused, so it
  can never pass as a ledger marker;
- **personal values stay off GitHub**. Every issue comment, PR title, PR
  body and commit message the healer writes goes through one redaction step
  that replaces each `verify_env` value with `[redacted:KEY]`, before any
  text is cut to length. A fix is refused before it is committed if the
  diff from `origin/<default branch>` (the whole range a push would send,
  file names included) would add such a value;
- the agent's allowlist has **no `gh`, no `git commit/push`**. The
  deterministic orchestrator does the publishing, so page content can never
  reach repo credentials;
- out-of-scope diffs (workflows, lockfiles, anything outside the scraper
  globs) are rejected mechanically after the fact;
- the default merge policy is **PR + human review**. A person looks at the
  diff before it ships. Config supports `automerge` per repo for lower-stakes
  pipelines;
- the residual risk, stated honestly: scoped `Bash(pnpm:*)`-style patterns
  still run code the repo itself runs. The boundaries that hold are
  credential reach, diff scope, and review.

## Quick start

```bash
cp config.example.json config.json   # fill slugs, postal code, tuning
./install.sh                         # labels, plist, launchd bootstrap
python3 bin/selfheal.py doctor       # auth (incl. non-interactive keychain),
                                     # clones, setup, verify green on main
launchctl kickstart -k gui/$(id -u)/com.selfheal.poller   # force a tick
```

`config.json` is gitignored. Postal codes, machine paths, and tuning stay off
GitHub. `config.example.json` carries neutral placeholders.

### Auth for unattended use

Claude Code's interactive login (`/login`) **expires by design every few
weeks**. That is fine when you are at the keyboard. It is fatal for a daemon:
the healer just stops, and a paused pipeline is the first sign. So the healer
signs in with a long-lived token instead:

```bash
claude setup-token                     # browser flow, ~1 year, subscription (no API billing)
python3 bin/selfheal.py set-token      # paste it; stored in the login Keychain, never a file
```

The healer injects the token as `CLAUDE_CODE_OAUTH_TOKEN` into every `claude`
call it makes. Probe and heal sessions share one env builder, so they can never
sign in differently. The token outranks the interactive login in the CLI's
auth precedence. Your day-to-day session can expire without touching the
pipeline. When the token ages out, rotate it the same way; the failure message
names the exact command. Without a stored token, the healer falls back to
whatever interactive session exists. That is the setup that broke twice in
five weeks.

## Operations

```bash
python3 bin/selfheal.py status              # open issues, attempts, pending PRs
python3 bin/selfheal.py heal --repo NAME    # heal now (--force ignores cooldown)
python3 bin/selfheal.py doctor --fast       # skip the live verify runs
python3 -m unittest discover -s tests       # eligibility, auth-TTL, trust and redaction guards (stdlib only)
tail -f logs/selfheal.log                   # poller log (rotated)
ls logs/heal-*.json                         # full agent transcript envelopes
./uninstall.sh                              # unload the launchd agent
```

To onboard another repo, read [`docs/onboarding.md`](docs/onboarding.md). You
need a workflow snippet, a verify script, a config block, and a mandatory fire
drill. The drill proves the loop heals a deliberately broken selector, **and**
proves it opens no PR when verification fails.

## Roadmap

- Onboard [grocery-price-history](https://github.com/Ali0600/grocery-price-history)
  (weekly snapshot scraper) and
  [macbook-pro-tracker](https://github.com/Ali0600/macbook-pro-tracker)
  (Kleinanzeigen deals).
- Per-repo model escalation (retry a failed heal on a stronger model).
- A `selfheal report` subcommand that summarizes heal history from the marker
  ledger.
