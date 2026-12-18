---
name: tasks-queue
description: >
  Activate when the request mentions tasks or spare capacity — "tasks", "my
  tasks", "task list", "Tasks.md", "what's next to do", "any undone tasks",
  "leverage the limitation", "use up my limit", "spare quota/usage", "what can
  Claude work on", or "tasks-queue". Owns the user's priority queue of work:
  four explicit grades, P1 the vault's `Tasks.md`, P2 one daily news batch,
  P3 optimizing the user's apps under /data/apps and reviewing/merging those
  optimizations, P4 more news. Decides what runs next (`tasks_queue.py
  next`), and lists, picks and checks off items via
  `list|pick|mark|news|optimize|review`. Also activate when the user wants
  to switch a queue task on or off (optimize, review, news, vault, or every
  scheduling/consuming task at once). An unattended caller
  (sub-maxer) decides only when there is quota and asks it for work.
argument-hint: "[tasks] [only|on|off <task|scheduling|consuming|all>... [--until T]] [model <task|type|all>... <id|default>]"
---

# tasks-queue

The user's priority queue of work. **It decides what runs next**
(`next`) and checks vault tasks off. The caller decides only *when* there
is quota to spend; see [Scheduling](#scheduling).

## Arguments (`/tasks-queue <args>`)

When the skill is invoked with arguments, they are a command: run the
matching line in **one** Bash call with the script's absolute path
(`python3 /data/apps/lidaning-skills/skills/tasks-queue/tasks_queue.py <args>`;
the installed skill directory has only the `.md` files), show its output,
and do nothing else. `--until T` passes through unchanged (`2h`, `3d`,
`18:00`, `2026-10-20`).

| arguments | runs |
|---|---|
| `tasks` | `tasks_queue.py tasks` (every task: grade, task_type, on/off) |
| `off <name>... [--until T]` | `tasks_queue.py off <name>... [--until T]` |
| `only <name>...` | `tasks_queue.py only <name>...` (turn off every other task in the same write) |
| `on <name>...` | `tasks_queue.py on <name>...` |
| `model <name>... <id\|default>` | `tasks_queue.py model <name>... <id\|default>` (the model the task runs on) |

`<name>` is a task (`vault`, `news-daily`, `review`, `optimize`,
`news-filler`), a task_type (`scheduling`, `consuming`) or `all`; several
can follow one `on`/`off`. Anything else is not a command: treat it as a
normal request.

## Priority

Four grades. `next` puts the grade in its output (`"priority": "P1"`).

| Grade | Task (switch name) | task_type | Default model | Source | Done when |
|---|---|---|---|---|---|
| **P1** (highest) | `vault` | scheduling | Opus 5.5 | undone items in the vault's `Tasks.md`, in file order | `mark` checks it off |
| **P2** | `news-daily` | scheduling | Sonnet 5.5 | one [news](#news-tasks) batch, the first time the queue is drained each day | once per day |
| **P3** | `review`, then `optimize` | consuming | Opus 5.5, Sonnet 5.5 | first [Review tasks](#review-tasks): an app's open optimization PRs are checked and merged if they work; then [Optimize tasks](#optimize-tasks): one app under `/data/apps` per task | never; apps rotate |
| **P4** (lowest) | `news-filler` | consuming | Sonnet 5.5 | more [news tasks](#news-tasks), as filler | never; they rotate and repeat |

**task_type** (the user's concept, 2026-10-15): a **scheduling** task is
work to do once (a vault item, the day's news batch); a **consuming** task
never finishes and exists to use up spare subscription quota. `next`
returns it as `"type"`.

**Models** (2026-10-15): each task names the model it runs on, and `next`
returns it as `"model"`; sub-maxer's own `model` setting is only the
fallback. News is searching and summarizing, so Sonnet; vault and review
commit or merge unattended, so Opus; optimize only opens a PR that review
checks, so Sonnet. Change one with `tasks_queue.py model optimize
claude-opus-5-5` (`default` restores it). Haiku is refused, by the user's
decision after a 2026-10-15 benchmark where Haiku skipped skills it should
have called (sub-maxer triggered 0/30). Overrides are kept in
`~/.claude/state/tasks-queue-models.json`.

**Switches.** Every task can be switched off (`tasks_queue.py off
optimize`, or `off consuming` for all of one type, optionally `--until 3d`)
and `next` passes over it. Added 2026-10-15 because quota ran short while
optimize and review kept running. State: `~/.claude/state/tasks-queue-switches.json`
(lists only what is off; an expired `--until` switches back on). When
everything left is off, `next` returns `{"kind": "idle"}` and sub-maxer
ends the run instead of falling back to its own default tasks.

- A `Tasks.md` task always goes first, whenever there is one.
- Inside P3, review goes before optimize: no app gets a new optimization
  while any app still has optimization PRs nobody has looked at.
- News gets one early slot per day (the daily digest stays fresh), then
  drops below optimization. The queue remembers the day in
  `~/.claude/state/tasks-queue-news-day.json`; the caller reports it with
  `news-ran` at the start of a normal batch or after saving stories in daily-news mode.
- Anything outside this queue, such as a caller's own built-in default
  tasks, ranks below all of it and runs only when the queue can't be read.
- When the user asks what to work on, or wants to use leftover
  quota, run `pick` first and offer that task before anything else.
- Never track or propose tasks anywhere but `Tasks.md`. It is the only
  authoritative list of specific work; the optimize and news tiers are
  standing categories the user set up, not task lists.

## Vault binding

| | |
|---|---|
| Note | `Tasks.md` at the vault root — `[[Tasks]]` |
| Transport | Headless obsidian-vault MCP container at `$OBSIDIAN_MCP_URL` (default `http://127.0.0.1:27125`), via `obsidian-local/scripts/vault_mcp.py` |
| Override | `TASKS_QUEUE_PATH` env var, if the note ever moves |

`tasks_queue.py` calls the container over HTTP itself, not through
Claude's `mcp__obsidian-vault__*` tools, because an unattended caller has no
MCP session. The Obsidian app need not run, and no token is needed. Cron
doesn't source `~/.zshrc`, so the default URL applies there; the client
starts the container via `vault-mcp.sh ensure` if it's down. It keeps the
note's frontmatter across rewrites.

## CLI

```bash
python3 tasks_queue.py next [--small] [--skip "<vault task>"]...
                                        # the next task as JSON: {kind: vault, text}
                                        # | {kind: news, why: daily|filler} | {kind: review, ...}
                                        # | {kind: optimize, ...}, each with priority: P1..P4
                                        #   and type; {kind: idle} when the rest is off
python3 tasks_queue.py tasks           # every task with grade, task_type, on/off, model
python3 tasks_queue.py off <task|type|all>... [--until WHEN]   # pass over it in `next`
python3 tasks_queue.py only news-daily   # enable the digest and disable all other tasks, including filler
python3 tasks_queue.py on <task|type|all>...
python3 tasks_queue.py model <task|type|all>... <model id|default>
python3 tasks_queue.py news-ran         # today's news batch has started
python3 tasks_queue.py pick             # first undone task text; exit 1 if none
python3 tasks_queue.py list             # all undone tasks as "lineno<TAB>text"
python3 tasks_queue.py mark "<text>"    # rewrite that line as "- [x] <text>"
python3 tasks_queue.py news             # news tasks as JSON [{title, prompt}]
python3 tasks_queue.py optimize         # next app as JSON {app, path, base, branch, worktree,
                                        #   repo, remote, pr, prompt}; exit 1 if none
python3 tasks_queue.py optimize-done <app> <skip|optimized|findings|failed> [note]
python3 tasks_queue.py optimize-list    # every app visited so far, with its status and held PRs
python3 tasks_queue.py review           # next app with unreviewed opt/ PRs as JSON {app, path, base,
                                        #   repo, remote, prs, worktree, prompt}; exit 1 if none
python3 tasks_queue.py review-done <app> <done|failed> [PR numbers still open]...
```

`mark` matches the task's exact stripped text, so pass back what `pick`
returned verbatim. Mark a task only once its work is actually done and
verified.

## What counts as a task

A list item (`- …`, `* …`, `1. …`) not already `- [x]`, or a standalone
prose paragraph (the note predates the checkbox format, and `mark` is what
converted handled lines to `- [x] …`).

A bare prose line **directly under a list item** is a continuation of that
item, not a separate task, because long entries soft-wrap onto a second
physical line when typed in Obsidian. Treating the wrapped half as its own
task would hand half a sentence to the worker as the whole job, and
marking it would split one user item into two checked lines (fixed
2026-08-11).

## Scheduling

**This queue owns the order; the caller owns the clock.** `next` applies
the [Priority](#priority) table. The caller (sub-maxer) decides whether
there is quota, and whether the returned task fits in what's left of the
window: if a repo task (vault/review/optimize) is too big, it asks again with
`--small` and gets news. It passes `--skip` for vault tasks it won't run
(already tried this run, or failed too often). Two rules from past runs:

- **One quota spender.** Add work to this queue, not a new cron loop. Two
  loops sharing one quota pool each pass the usage gate on their own while
  together exhausting the 5h window. That is why the old standalone `*/30`
  runner was removed on 2026-08-10.
- **Mark only verified work.** A caller marks a vault task only after
  checking that the work landed (e.g. a new commit exists), never on the
  worker's word alone.

## Optimize tasks

P3, after review. Each task takes **one app** under `/data/apps`, reads its code,
finds what is worth improving (memory, CPU, latency, stability,
power-efficiency, startup time, disk/log growth, or whatever else matters
for that app), fixes the best of it, and reports what it did.

- `optimize` picks the app visited least recently (never-visited first).
  Non-git directories are skipped without a session: the work has to land
  as a reviewable commit. `lidaning-skills` is never picked, because the
  worker would be editing the scheduler that runs it.
- On an app's first visit the worker decides whether it is a real app
  (runs in the background, or is installed as a command) or a toy,
  learning, data-only or abandoned project. A skip is recorded and never
  revisited; delete the app's entry in
  `~/.claude/state/tasks-queue-optimize.json` to have it looked at again.
- **Every fix ends as a PR.** The worker never touches the app's own
  checkout: it works in a fresh git worktree on a new `opt/<app>-<stamp>`
  branch cut from the remote's base branch, so your uncommitted work and
  current branch don't matter. It pushes over https and opens a PR with
  `gh`, only when origin is your own GitHub repo (`relidaning/*`). For
  anything else (jellyfin-web's origin is upstream jellyfin) the commits
  stay on a local branch.
- The caller runs the prompt below in the app's directory with full tools,
  records the outcome with `optimize-done`, files the worker's report in
  the vault, and removes the worktree afterwards (the branch stays). It
  counts "optimized" only if the PR exists (or, with no PR allowed, the
  local branch has a new commit).
- Rotation means each real app is revisited later with fresh eyes; the
  previous reports in the vault note are the worker's starting point.
- The optimize worker never merges. Merging is the [review](#review-tasks)
  task's job, in a separate session that didn't write the change.

```optimize-prompt
You are running unattended. Your job: make one of the user's apps better where it
actually matters, deliver the fix as a pull request, and report what you did. The
app is `{app}` at `{path}`, and you are in that directory.

1. Decide what it is. Read the README, CLAUDE.md, entrypoints, Dockerfile /
   docker-compose.yml, and check whether it is running now (`docker ps`, `ps`,
   `systemctl --user`, crontab, `~/.local/bin`). A real app runs in the background
   or is installed as a command. If it is a toy, a learning exercise, a
   data-only folder, or abandoned, stop here and report APP: skip.
2. If a report from an earlier visit exists at
   `/data/nextcloud_client/obsidian/lidaning/claude-maxer/optimize/{app}.md`, read it
   first, and check its PRs (`gh pr list --repo {repo} --state all --search "head:opt/"`).
   Don't redo what was done or is waiting in an open PR; follow up on what it left open.
3. Find the gaps. Look for what costs the most for how this app is used:
   memory (leaks, unbounded caches, large images/containers), CPU (busy loops,
   polling where an event would do, redundant work), latency (N+1 queries,
   missing indexes, sync I/O on hot paths), stability (unhandled errors, missing
   restart policy/healthcheck, retries without backoff, unbounded log files),
   power-efficiency (idle wakeups, tight poll intervals, always-on work that could
   be on demand), and anything else you judge important. Measure the current state
   where you can without disturbing it: `docker stats --no-stream`, `ps`, RSS,
   timings of a local run, query plans, image size, log size.
4. Choose. Rank the findings by impact over risk and fix the top one to three
   that you can verify. Prefer small, contained changes over rewrites.
5. Make the change in a separate worktree, never in `{path}` itself:
       git -C {path} fetch {remote} {base}
       git -C {path} worktree add -b {branch} {worktree} FETCH_HEAD
   (If the fetch fails, use the local `{base}` instead of FETCH_HEAD.) Edit, build
   and test only in `{worktree}`.
6. Verify. Run the app's existing lint/typecheck/build/test steps for what you
   touched. Measure again the same way as before (a local run in the worktree) so
   you can state before -> after. If you can't measure a change, say so; never
   invent numbers.
7. Commit in `{worktree}` on `{branch}`. {pr_rule}

Rules:
- Do not restart, redeploy or rebuild a running service, container or installed
  command, and don't edit crontab, systemd units, or files outside `{worktree}`.
  If a change needs a redeploy to take effect, say so under "Left for the user".
- Never commit to `{base}` or any existing branch, never force-push, never merge.
- No sudo, no deleting user data, no dependency upgrades beyond what a fix needs.
- If the best fix needs a decision from the user, don't make it: report it.

Reply with a report in exactly this shape (it is filed verbatim into the vault):

### What it is
One or two lines: what the app does, how it runs, whether it is running now.

### Findings
A numbered list. Each: the metric (memory / CPU / latency / stability / power /
other), what you found with file:line, and the evidence (a measurement or the code).

### What I chose and why
Which findings you acted on, and why those over the others.

### What changed
Per change: what you did and the result as before -> after with how you measured
it (or "not measurable here: <why>").

### Left for the user
Findings you didn't act on, redeploys needed, decisions to make. "Nothing" if so.

End with exactly these three lines:
APP: skip <one-line reason> | optimized | findings <one-line reason nothing was committed>
BRANCH: {branch} | none
PR: <PR url> | none
```

## Review tasks

P3, ahead of optimize. The optimize tier leaves every fix as an open PR, and
nothing else merges them: by 2026-10-02 there were about 45 open across 11
repos and one merged. A review task takes **one app's open `opt/` PRs** (at
most 3 per task, oldest first), checks whether each optimization really
works, and merges the ones that do.

- `review` picks an app that had an optimize visit since it was last
  looked at and has open PRs from `opt/` branches that no review has judged
  yet. Only your own GitHub repos (`relidaning/*`) qualify: jellyfin-web's
  work is a local branch with no PR, so it is never reviewed.
- Each PR gets one of three verdicts. **merge**: it builds, its tests pass,
  and the claim was reproduced. **hold**: it can't be proven here, or it
  touches something only you should decide (the list is in the prompt).
  **close**: superseded, no effect, or wrong.
- Merging is a squash merge on GitHub (`gh pr merge --repo`), so the app's
  own checkout and current branch are never touched, and one optimization
  is one commit on the base branch that `git revert` undoes. Nothing is
  redeployed: the report says which merges need a redeploy.
- **A held PR waits for you.** The caller checks each PR's real state with
  `gh` after the session, never the worker's word, and reports the ones
  still open with `review-done`. They are stored as `review.held` in
  `~/.claude/state/tasks-queue-optimize.json` and not handed out again.
  Merge or close them yourself, or delete the app's `review` entry to have
  them reviewed again.
- A session that dies (timeout, no report) is retried once; after 2
  failures in a row its PRs are held too.
- The report is appended to the same vault note as the optimize reports,
  `claude-maxer/optimize/<app>.md`, as a `review` section.

```review-prompt
You are running unattended. Earlier unattended runs optimized the user's app
`{app}` and left each change as an open pull request on {repo}. Nobody has
checked them. Your job: find out whether each optimization really works, merge
the ones that do, and report. The app is at `{path}`, and you are in that
directory.

Pull requests to review now, oldest first:
{pr_list}

Other open optimization PRs in this repo, for context only (do not act on them):
{other_prs}

1. Get the context. Read the app's README and CLAUDE.md, and the earlier reports
   at `/data/nextcloud_client/obsidian/lidaning/claude-maxer/optimize/{app}.md`.
   Read each PR's description and its whole diff
   (`gh pr view <n> --repo {repo}`, `gh pr diff <n> --repo {repo}`).
2. Work in a separate worktree, never in `{path}` itself:
       git -C {path} fetch {remote} {base}
       git -C {path} worktree add --detach {worktree} FETCH_HEAD
   For each PR in turn, inside `{worktree}`:
       git fetch {remote} {base} && git checkout --detach FETCH_HEAD
       git fetch {remote} pull/<n>/head && git merge --no-edit FETCH_HEAD
   so you test the change on top of the current `{base}`, including the PRs
   you merged a moment ago.
3. Verify it. Run the app's lint/typecheck/build/test steps for what the PR
   touches. Then check the PR's own claim: measure the same thing with and
   without the change in a local run from the worktree (timings, RSS, query
   plans, image size, a reproduced crash that no longer happens). A claim you
   could not reproduce is not verified, however plausible the diff looks.
   Never invent numbers.
4. Give each PR one verdict:
   - merge: it builds, its tests pass, and you reproduced the claim, or the
     change is a plain bug fix you exercised in a local run.
   - hold: anything you could not verify locally; anything that changes how
     passwords, secrets, keys, authentication or encryption are handled; any
     change to stored user data or its schema; any change to how a running
     service is deployed that only a redeploy can prove (compose files,
     images, cache/database/locking backends, cron, systemd units); anything
     that needs a decision from the user; anything that depends on a PR you
     are holding; and anything you are unsure about. When in doubt, hold.
   - close: superseded by another PR (say which), no measurable effect, or
     wrong.
   If the merge in step 2 conflicts: when another PR already contains the same
   change, close this one as superseded. When the fix-up is mechanical, merge
   `{base}` into the PR's branch, resolve, push that `opt/` branch with a
   normal push, and carry on. Otherwise hold.
5. Act on the verdict, and leave the evidence on the PR:
   - merge: `gh pr comment <n> --repo {repo} --body "<verdict and evidence>"`,
     then `gh pr merge <n> --repo {repo} --squash`. Always pass `--repo`, and
     never `--delete-branch` or `--admin`.
   - hold: comment with what you checked and exactly what is missing.
   - close: `gh pr close <n> --repo {repo} --comment "<reason>"`.

Rules:
- Merging is not deploying. Do not restart, redeploy or rebuild a running
  service, container or installed command, and don't edit crontab, systemd
  units, or any file outside `{worktree}`. Never check out, pull or change
  anything in `{path}` itself.
- Never push to `{base}` directly, never force-push, never merge a PR that is
  not in the review list above, and never merge with failing checks.
- No sudo, no deleting user data.

Reply with a report in exactly this shape (it is filed verbatim into the vault):

### #<n> <title>: merged | held | closed
What the PR claims, what you ran, and the result as before -> after (or "not
reproduced: <why>"). For a merge: whether it needs a redeploy to take effect.
For a hold: what the user has to check or decide.

(one such section per PR)

### Left for the user
Redeploys needed, PRs held and why, anything else. "Nothing" if so.

End with exactly this line:
REVIEW: done
```

## News tasks

P2 once a day, then P4.
 Each `### Title` is one task; its body says *what* to collect, and
the caller adds output rules (numbered, linked items, no invented URLs).
They rotate in order across runs. Add, remove or reword freely.

**World : domestic = 6 : 4** (the user's choice, 2026-10-13) in the four
science/tech/AI tasks: AI, Big tech, Dev & open source, Science & space.
"Domestic" is mainland China, searched in Chinese from Chinese-language
outlets. Before this, domestic stories came only from `China tech`, one of
eight rotating tasks (2 sections in 8 days), and that one read mostly
English-language coverage (SCMP). The split is written into each prompt,
because a task's prompt is only the text under its own `### Title`.

A title ending in `(daily)` is pinned instead: it runs in every day's first
batch, never as filler, so it produces exactly one section a day. Its
prompt also gets the past 7 days' titles to skip, not just today's.

Papers also has a memory: every paper it proposes is stored in rag-chroma's
`papers` collection, listed in the next prompt as already covered, and a
repeat that slips through anyway (same arXiv ID, or the same paper reworded
or linked elsewhere) is dropped before the note is written. Each new paper
with an arXiv ID also has its PDF uploaded to Nextcloud `papers/`, with no
local copy kept (no summary note; papers without an arXiv ID are
skipped). See sub-maxer's `maxer.py` (`PAPER_TASKS`, `save_pdfs`).

### Papers (daily)
Find the 5 AI, machine learning and deep learning research papers most worth reading right now. Each must be either very important (a major lab's model or technique report, or a result the field is actively building on) or clearly trending in the last 7 days (high on Hugging Face Daily Papers, alphaXiv or arXiv trending, or widely discussed on X, Reddit or Hacker News). Prefer papers from the last 2 weeks; include an older paper only if it newly became important. At least one of the 5, listed last, must instead be a foundational paper of any year that shaped how AI, machine learning or deep learning developed (for example backpropagation, AlexNet, dropout, Adam, the Transformer, scaling laws); vary the era and area from day to day, and for it the "Chosen because" sentence names what later work it inspired. Link the arXiv abstract page (arxiv.org/abs/…) when there is one, otherwise the paper's official page. Use the first author's lab or the org as Source and the submission date as the date. The first sentence says what the paper does; the second starts with "Chosen because" and gives the reason with its evidence (e.g. upvote count, who released it, or who is discussing it).

### AI
Find the 10 most important stories from the last 48 hours on AI and machine learning: model releases, research, AI companies, policy. Make 6 of the 10 world stories and 4 domestic (mainland China) ones: Chinese labs and companies (DeepSeek, Alibaba, Tencent, ByteDance, Baidu, Zhipu, Moonshot, Huawei and peers), Chinese AI research and policy. For the domestic ones, search in Chinese and use Chinese-language outlets (e.g. 机器之心, 量子位, 36氪, 财新, IT之家) rather than foreign coverage of China; keep headlines and summaries in English. List the world stories first, then the domestic ones. If the window has fewer than 4 real domestic stories, fill the rest with world stories instead of padding.

### Big tech
Find the 10 most important stories from the last 48 hours on big tech (Apple, Google, Microsoft, Meta, Amazon, Nvidia, Tesla and peers): products, business, regulation. Make 6 of the 10 world stories and 4 domestic (mainland China) ones: China's big tech (Huawei, Alibaba, Tencent, ByteDance, Xiaomi, Baidu, Meituan, BYD and peers). For the domestic ones, search in Chinese and use Chinese-language outlets (e.g. 36氪, 虎嗅, 财新, 第一财经, IT之家) rather than foreign coverage of China; keep headlines and summaries in English. List the world stories first, then the domestic ones. If the window has fewer than 4 real domestic stories, fill the rest with world stories instead of padding.

### World
Find the 2 most important breaking world news stories from the last 48 hours: politics, conflicts, disasters, major international events.

### Security
Find the 10 most important cybersecurity stories from the last 48 hours: major breaches, actively exploited vulnerabilities, security research.

### Dev & open source
Find the 10 most important stories from the last 48 hours on software development and open source: languages, frameworks, dev tools, notable releases. Make 6 of the 10 world stories and 4 domestic (mainland China) ones: Chinese open-source projects, developer tools and platforms (e.g. OpenHarmony, openEuler, TiDB, PaddlePaddle, Gitee, releases from Chinese companies). For the domestic ones, search in Chinese and use Chinese-language outlets (e.g. 开源中国 OSCHINA, InfoQ 中国, 思否, IT之家) rather than foreign coverage of China; keep headlines and summaries in English. List the world stories first, then the domestic ones. If the window has fewer than 4 real domestic stories, fill the rest with world stories instead of padding.

### Science & space
Find the 10 most important science and space stories from the last 48 hours: research breakthroughs, space missions, health and medicine. Make 6 of the 10 world stories and 4 domestic (mainland China) ones: research from Chinese universities and CAS institutes, China's space programme (CNSA, Tiangong, Chang'e, commercial launchers), health and medicine in China. For the domestic ones, search in Chinese and use Chinese-language outlets (e.g. 科技日报, 中国科学报/科学网, 新华社, 澎湃新闻, 财新) rather than foreign coverage of China; keep headlines and summaries in English. List the world stories first, then the domestic ones. If the window has fewer than 4 real domestic stories, fill the rest with world stories instead of padding.

### Markets
Find the 10 most important markets and economy stories from the last 48 hours: central banks, major market moves, macro data, big deals.

### China tech
Find the 10 most important stories from the last 48 hours on China's technology sector and economy: Chinese tech companies, AI labs, chips, policy.

## Operational notes

- Run log from the retired standalone runner:
  `~/.claude/state/vault-tasks.log.jsonl` (old name kept on disk): 51 runs,
  12 `done` / 39 `skipped`, ending 2026-08-10 15:56. Nothing appends to it
  now.
