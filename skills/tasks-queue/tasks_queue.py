#!/usr/bin/env python3
"""Read/write the undone-task queue in the Obsidian vault's Tasks note.

This is a library + CLI only -- it owns no schedule. Callers run
`pick` -> do the work -> `mark`; see SKILL.md.

Vault binding: the note is `Tasks.md` at the vault root, reached through the
headless obsidian-vault MCP container (obsidian-local/scripts/vault_mcp.py), so
the Obsidian app need not run. Override with TASKS_QUEUE_PATH if it ever moves.

What counts as a task
---------------------
A list item (`- ...`, `* ...`, `1. ...`) that is not already `- [x]`, or a
standalone prose paragraph (the note's original format, before mark_done
started rewriting handled lines as `- [x] ...`).

A bare prose line directly under a list item is a *continuation* of that
item, not a task of its own -- long entries get soft-wrapped onto a second
physical line when typed in Obsidian. Treating one as a task is actively
harmful: it hands half a sentence to the worker as the whole job (an entry
about one repo got picked up as work scoped to a different repo), and
marking it splits the user's single item into two.

Calls the container over HTTP itself rather than through Claude's MCP tools,
so it works from an unattended context with no MCP session.
"""
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "obsidian-local", "scripts"))
from vault_mcp import read_note, write_note  # noqa: E402

TASKS_PATH = os.environ.get("TASKS_QUEUE_PATH", "Tasks.md")
# Test seam: a local file instead of the vault (skill-bench world cases).
TASKS_FILE = os.environ.get("TASKS_QUEUE_FILE")
_frontmatter = {}  # kept from the last read so a rewrite doesn't drop it


def get_content():
    global _frontmatter
    if TASKS_FILE:
        with open(TASKS_FILE) as f:
            text = f.read()
        m = re.match(r"(?s)(---\n.*?\n---\n)(.*)", text)
        _frontmatter, body = (m.group(1), m.group(2)) if m else ("", text)
        return body
    _frontmatter, body = read_note(TASKS_PATH)
    return body


def put_content(text):
    if TASKS_FILE:
        with open(TASKS_FILE, "w") as f:
            f.write(_frontmatter + text)
        return
    write_note(TASKS_PATH, text, frontmatter=_frontmatter)


def is_done(line):
    return re.match(r"^\s*-\s*\[[xX]\]", line) is not None


def is_list_item(line):
    return re.match(r"^\s*(?:[-*+]|\d+[.)])\s", line) is not None


def undone_tasks(content):
    """Yield (line_index, line) for each undone task, in file order."""
    for i, line, kind in classify(content):
        if kind == "task":
            yield i, line


def classify(content):
    """Yield (line_index, line, kind) for every non-blank, non-heading line.

    kind is "task", "done", or "continuation".
    """
    prev_is_list_item = False
    for i, line in enumerate(content.splitlines()):
        s = line.strip()
        if not s or s.startswith("#"):
            prev_is_list_item = False
            continue
        if is_list_item(line):
            prev_is_list_item = True
            yield i, line, "done" if is_done(line) else "task"
            continue
        if prev_is_list_item:
            # Wrapped continuation of the item above, not a task. Callers
            # surface these: the rule is right for soft-wrapped entries but
            # would silently swallow a genuine bare-prose task typed under a
            # list item, so it must never fail invisibly.
            yield i, line, "continuation"
            continue
        yield i, line, "task"


def task_text(line):
    """The task's prose, with any list marker and checkbox stripped.

    `pick` emits this rather than the raw line: the text becomes the whole
    brief handed to the worker, and `- [ ] ` in the middle of a prompt is
    markup noise the worker has to see past. `mark` compares on this form
    too, so it accepts either the raw line or the cleaned text.
    """
    s = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", line.strip())
    return re.sub(r"^\[[ xX]?\]\s*", "", s).strip()


def mark_done(line):
    s = line.rstrip("\n")
    m = re.match(r"^(\s*-\s*\[)\s?(\])(.*)$", s)
    if m:
        return f"{m.group(1)}x{m.group(2)}{m.group(3)}"
    return f"- [x] {s.strip()}"


def cmd_pick():
    for _, line in undone_tasks(get_content()):
        print(task_text(line))
        return 0
    return 1


def cmd_list():
    content = get_content()
    found = False
    for i, line in undone_tasks(content):
        print(f"{i + 1}\t{task_text(line)}")
        found = True
    skipped = [(i, l) for i, l, k in classify(content) if k == "continuation"]
    if skipped:
        print(
            f"note: {len(skipped)} line(s) read as continuation text of the item "
            f"above, not as tasks. If one is meant to be its own task, give it a "
            f"'- ' prefix:",
            file=sys.stderr,
        )
        for i, line in skipped:
            print(f"  line {i + 1}: {line.strip()[:70]}", file=sys.stderr)
    return 0 if found else 1


SKILL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "SKILL.md")


def news_tasks(path=SKILL_PATH):
    """The lower-priority tier: `### Title` + prompt entries under SKILL.md's
    `## News tasks` section. Read from the skill file, not the vault, so it
    works even when the vault container is down."""
    with open(path) as f:
        text = f.read()
    m = re.search(r"^## News tasks[^\n]*\n(.*?)(?=^## |\Z)", text, re.S | re.M)
    tasks = []
    if m:
        for block in re.split(r"^### ", m.group(1), flags=re.M)[1:]:
            title, _, body = block.partition("\n")
            title, daily = title.strip(), False
            if title.endswith("(daily)"):  # pinned into every day's first batch
                title, daily = title[:-len("(daily)")].strip(), True
            if title and body.strip():
                tasks.append({"title": title, "prompt": body.strip(), "daily": daily})
    return tasks


def cmd_news():
    tasks = news_tasks()
    print(json.dumps(tasks, ensure_ascii=False, indent=1))
    return 0 if tasks else 1


# ── optimize tier ──────────────────────────────────────────────────────────
# One app under APPS_ROOT per task, least recently visited first. The worker
# classifies the app on its first visit; "skip" (toy, learning, data-only,
# abandoned) is remembered and never revisited. Delete an app's entry in the
# state file to have it reconsidered.

APPS_ROOT = os.environ.get("TASKS_QUEUE_APPS_ROOT", "/data/apps")
OPTIMIZE_STATE = os.path.expanduser(
    os.environ.get("TASKS_QUEUE_OPTIMIZE_STATE", "~/.claude/state/tasks-queue-optimize.json"))
# Never handed out: the repo hosting this queue and the engine that drains
# it -- an unattended worker rewriting its own scheduler mid-run is unsafe.
OPTIMIZE_EXCLUDE = {"lidaning-skills"}


def read_optimize_state():
    try:
        with open(OPTIMIZE_STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def write_optimize_state(state):
    os.makedirs(os.path.dirname(OPTIMIZE_STATE), exist_ok=True)
    tmp = OPTIMIZE_STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, OPTIMIZE_STATE)


def optimize_prompt(path=SKILL_PATH):
    """The worker brief: the ```optimize-prompt block under SKILL.md's
    `## Optimize tasks`. Its {placeholders} are filled in by optimize_task."""
    with open(path) as f:
        text = f.read()
    m = re.search(r"^## Optimize tasks.*?^```optimize-prompt\n(.*?)^```", text, re.S | re.M)
    return m.group(1).strip() if m else ""


def next_app(state=None):
    """(name, path) of the next app to optimize, or None. Git repos only: the
    result has to land as a reviewable commit, so a non-git directory is
    recorded as skipped without spending a session on it."""
    state = read_optimize_state() if state is None else state
    candidates = []
    for name in sorted(os.listdir(APPS_ROOT)):
        full = os.path.join(APPS_ROOT, name)
        if name.startswith(".") or name in OPTIMIZE_EXCLUDE or not os.path.isdir(full):
            continue
        entry = state.get(name, {})
        if entry.get("status") == "skip":
            continue
        if not os.path.isdir(os.path.join(full, ".git")):
            state[name] = {"status": "skip", "reason": "not a git repo", "ts": 0}
            write_optimize_state(state)
            continue
        candidates.append((entry.get("ts", 0), name, full))
    if not candidates:
        return None
    _, name, full = min(candidates)  # never visited (ts 0) first, then oldest
    return name, full


# PRs go only to repos owned by this GitHub account. Anything else (a fork
# whose origin is upstream, like jellyfin-web) keeps its work on a local
# branch: a PR there would land in someone else's public project.
GITHUB_OWNER = os.environ.get("TASKS_QUEUE_GITHUB_OWNER", "relidaning")
WORKTREE_ROOT = os.path.expanduser("~/.claude/state/claude-maxer-work/worktrees")


def _git(path, *args):
    import subprocess
    p = subprocess.run(["git", "-C", path, *args], capture_output=True, text=True, timeout=30)
    return p.stdout.strip() if p.returncode == 0 else ""


def repo_facts(path):
    """Base branch, GitHub slug and https remote of a repo. The remote is
    given as https even when origin is ssh: plain ssh doesn't go through
    this machine's proxy, https does (and gh supplies the credentials)."""
    base = _git(path, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").split("/", 1)[-1]
    if not base:
        base = next((b for b in ("master", "main")
                     if _git(path, "rev-parse", "--verify", "--quiet", b)), "")
    url = _git(path, "remote", "get-url", "origin")
    m = re.search(r"github\.com[:/]([^/]+)/(.+?)(?:\.git)?/?$", url)
    slug = f"{m[1]}/{m[2]}" if m else ""
    return {
        "base": base or "master",
        "repo": slug,
        "remote": f"https://github.com/{slug}.git" if slug else "",
        "pr": bool(m) and m[1].lower() == GITHUB_OWNER.lower(),
    }


def optimize_task():
    """{kind, app, path, base, branch, worktree, repo, remote, pr, prompt}
    for the next app, or None."""
    app = next_app()
    prompt = optimize_prompt()
    if not app or not prompt:
        return None
    name, full = app
    stamp = time.strftime("%Y%m%d-%H%M")
    t = {"kind": "optimize", "app": name, "path": full, **repo_facts(full),
         "branch": f"opt/{name}-{stamp}",
         "worktree": os.path.join(WORKTREE_ROOT, f"{name}-{stamp}")}
    if t["pr"]:
        pr_rule = (f"Push the branch with `git push {t['remote']} {t['branch']}` and open a "
                   f"PR with `gh pr create --repo {t['repo']} --base {t['base']} --head "
                   f"{t['branch']}`, the report as its body.")
    else:
        pr_rule = ("Do NOT push and do NOT open a PR: this repo's origin is not the user's "
                   f"own GitHub repo ({t['repo'] or 'no GitHub remote'}). Leave the commits on "
                   "the local branch.")
    fill = dict(t, pr_rule=pr_rule)
    t["prompt"] = re.sub(r"\{(\w+)\}", lambda m: str(fill.get(m[1], m[0])), prompt)
    return t


def cmd_optimize():
    t = optimize_task()
    if not t:
        return 1
    print(json.dumps(t, ensure_ascii=False))
    return 0


# ── review tier ────────────────────────────────────────────────────────────
# The optimize tier's PRs pile up unmerged unless something checks them. One
# review task takes one app's open `opt/` PRs (a few at a time, oldest first),
# verifies each, and merges the ones that hold up. A PR the worker leaves
# open is remembered as held and not handed out again: it waits for the user.
# Delete an app's "review" entry in the optimize state file to re-review it.

REVIEW_MAX_PRS = 3      # per task: more won't fit one session's budget
REVIEW_MAX_FAILS = 2    # failed review sessions before an app's batch is held
GH_TIMEOUT_S = 20


def review_prompt(path=SKILL_PATH):
    with open(path) as f:
        text = f.read()
    m = re.search(r"^## Review tasks.*?^```review-prompt\n(.*?)^```", text, re.S | re.M)
    return m.group(1).strip() if m else ""


def open_opt_prs(slug):
    """Open PRs from `opt/` branches in GitHub repo `slug`, oldest first, or
    None if gh can't be asked (never read as "no PRs")."""
    import subprocess
    try:
        p = subprocess.run(["gh", "pr", "list", "--repo", slug, "--state", "open", "--limit",
                            "100", "--json", "number,title,headRefName,url"],
                           capture_output=True, text=True, timeout=GH_TIMEOUT_S)
        if p.returncode != 0:
            return None
        prs = [{"number": x["number"], "title": x["title"], "branch": x["headRefName"],
                "url": x["url"]} for x in json.loads(p.stdout)
               if x["headRefName"].startswith("opt/")]
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        return None
    return sorted(prs, key=lambda x: x["number"])


def review_task():
    """{kind, app, path, base, repo, remote, prs, worktree, prompt} for the
    next app with optimization PRs nobody has reviewed yet, or None."""
    prompt = review_prompt()
    if not prompt:
        return None
    state = read_optimize_state()
    apps = []
    for name, entry in state.items():
        full = os.path.join(APPS_ROOT, name)
        if (entry.get("status") == "skip" or name in OPTIMIZE_EXCLUDE
                or not os.path.isdir(os.path.join(full, ".git"))):
            continue
        checked = entry.get("review", {}).get("checked", 0)
        if entry.get("ts", 0) <= checked:
            continue  # no optimize visit since the last look: nothing new to find
        apps.append((checked, name, full))
    for _, name, full in sorted(apps):
        facts = repo_facts(full)
        prs = open_opt_prs(facts["repo"]) if facts["pr"] else []
        if prs is None:
            print(f"note: gh couldn't list {facts['repo']}'s PRs; skipping it", file=sys.stderr)
            continue
        review = state[name].setdefault("review", {})
        held = set(review.get("held", []))
        todo = [p for p in prs if p["number"] not in held]
        if not todo:
            review["checked"] = time.time()
            write_optimize_state(state)
            continue
        batch = todo[:REVIEW_MAX_PRS]
        t = {"kind": "review", "app": name, "path": full, **facts, "prs": batch,
             "worktree": os.path.join(WORKTREE_ROOT,
                                      f"{name}-review-{time.strftime('%Y%m%d-%H%M')}")}
        rest = [f"- #{p['number']} {p['title']}"
                + (" (held by an earlier review)" if p["number"] in held else " (a later review)")
                for p in prs if p not in batch]
        fill = dict(t,
                    pr_list="\n".join(f"- #{p['number']} {p['title']} ({p['branch']})"
                                      for p in batch),
                    other_prs="\n".join(rest) or "- none")
        t["prompt"] = re.sub(r"\{(\w+)\}", lambda m: str(fill.get(m[1], m[0])), prompt)
        return t
    return None


def cmd_review():
    t = review_task()
    if not t:
        return 1
    print(json.dumps(t, ensure_ascii=False))
    return 0


def cmd_review_done(app, status, still_open):
    """Record a review. `still_open`: PR numbers from the task that are still
    open. After a `done` review they are held. After a `failed` one they are
    handed out again, and held only once the app has failed REVIEW_MAX_FAILS
    times in a row."""
    state = read_optimize_state()
    review = state.setdefault(app, {}).setdefault("review", {})
    fails = 0 if status == "done" else review.get("fails", 0) + 1
    if status == "done" or fails >= REVIEW_MAX_FAILS:
        review["held"] = sorted(set(review.get("held", [])) | {int(n) for n in still_open})
        fails = 0
    review["fails"] = fails
    write_optimize_state(state)
    return 0


# ── switches ───────────────────────────────────────────────────────────────
# Each queue task can be switched off; `next` then passes over it. task_type:
#   scheduling  done once (a vault item; the day's news batch)
#   consuming   open-ended, exists to use up spare quota (never "done")
# A type name switches every task of that type at once.
# model: what the caller runs the task on. Searching and summarizing news
# doesn't need Opus; work that commits or merges unattended does. optimize
# only opens a PR that review checks before merging, so it takes Sonnet.

OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"
TASKS = [  # (name, grade, task_type, default model, what)
    ("vault", "P1", "scheduling", OPUS, "undone items in the vault's Tasks.md"),
    ("news-daily", "P2", "scheduling", SONNET, "the day's first news batch"),
    ("review", "P3", "consuming", OPUS, "review and merge open optimization PRs"),
    ("optimize", "P3", "consuming", SONNET, "optimize one app under /data/apps"),
    ("news-filler", "P4", "consuming", SONNET, "more news batches as filler"),
]
TASK_TYPES = ("scheduling", "consuming")

MODELS_PATH = os.path.expanduser(
    os.environ.get("TASKS_QUEUE_MODELS", "~/.claude/state/tasks-queue-models.json"))


def read_models():
    """{name: model}: the default per task, with `model <task> <id>` overrides."""
    try:
        with open(MODELS_PATH) as f:
            over = json.load(f)
    except (OSError, ValueError):
        over = {}
    return {t[0]: over.get(t[0], t[3]) for t in TASKS}

SWITCHES_PATH = os.path.expanduser(
    os.environ.get("TASKS_QUEUE_SWITCHES", "~/.claude/state/tasks-queue-switches.json"))


def read_switches():
    """{name: {since, until}} for the tasks switched off. An expired --until
    switches the task back on."""
    try:
        with open(SWITCHES_PATH) as f:
            off = json.load(f)
    except (OSError, ValueError):
        return {}
    now = time.time()
    live = {k: v for k, v in off.items() if not v.get("until") or v["until"] > now}
    if live != off:
        write_switches(live)
    return live


def write_switches(off):
    os.makedirs(os.path.dirname(SWITCHES_PATH), exist_ok=True)
    tmp = SWITCHES_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(off, f, indent=1)
    os.replace(tmp, SWITCHES_PATH)


def task_on(name, off=None):
    return name not in (read_switches() if off is None else off)


def parse_until(s, now):
    """2h, 3d, 30m, HH:MM, YYYY-MM-DD or 'YYYY-MM-DD HH:MM' (as sub-maxer)."""
    m = re.fullmatch(r"(\d+)\s*([mhd])", s.strip())
    if m:
        return now + int(m[1]) * {"m": 60, "h": 3600, "d": 86400}[m[2]]
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return time.mktime(time.strptime(s, fmt))
        except ValueError:
            pass
    try:
        t = time.strptime(s, "%H:%M")
    except ValueError:
        raise SystemExit(f"can't parse --until {s!r}: use 2h, 3d, 30m, HH:MM, YYYY-MM-DD "
                         f"or 'YYYY-MM-DD HH:MM'")
    lt = time.localtime(now)
    ts = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, t.tm_hour, t.tm_min, 0, 0, 0, -1))
    return ts if ts > now else ts + 86400  # next occurrence


def cmd_tasks():
    off, models = read_switches(), read_models()
    for name, grade, ttype, _, what in TASKS:
        state = "on"
        if name in off:
            u = off[name].get("until")
            state = "off" + (time.strftime(" until %m-%d %H:%M", time.localtime(u)) if u else "")
        print(f"{name:<12} {grade}  {ttype:<10}  {state:<22} {models[name]:<18} {what}")
    return 0


def pick_tasks(names):
    """Task names for a list of task names, task_types and `all`."""
    picked = []
    for n in names:
        if n == "all":
            picked += [t[0] for t in TASKS]
        elif n in TASK_TYPES:
            picked += [t[0] for t in TASKS if t[2] == n]
        elif n in [t[0] for t in TASKS]:
            picked.append(n)
        else:
            raise SystemExit(f"unknown task {n!r}: one of {', '.join(t[0] for t in TASKS)}, "
                             f"{', '.join(TASK_TYPES)} or all")
    return picked


def cmd_model(args):
    """`model <task|type|all>... <model id|default>`."""
    if len(args) < 2:
        raise SystemExit("usage: tasks_queue.py model <task|scheduling|consuming|all>... "
                         "<model id|default>")
    *names, model = args
    if "haiku" in model.lower():
        # The user's call (2026-10-15): a Haiku benchmark run skipped skills
        # it should have called (sub-maxer 0/30), so no task runs on it.
        raise SystemExit("Haiku is not an option for queue tasks (user's decision, 2026-10-15)")
    picked = pick_tasks(names)
    try:
        with open(MODELS_PATH) as f:
            over = json.load(f)
    except (OSError, ValueError):
        over = {}
    for n in picked:
        if model == "default":
            over.pop(n, None)
        else:
            over[n] = model
    os.makedirs(os.path.dirname(MODELS_PATH), exist_ok=True)
    with open(MODELS_PATH, "w") as f:
        json.dump(over, f, indent=1)
    return cmd_tasks()


def cmd_switch(state, args):
    """Set selected switches, or enable only the named tasks in one write."""
    names, until = [], None
    i = 0
    while i < len(args):
        if args[i] == "--until" and i + 1 < len(args):
            until = args[i + 1]
            i += 1
        else:
            names.append(args[i])
        i += 1
    if not names:
        raise SystemExit(f"usage: tasks_queue.py {state} <task|scheduling|consuming|all>... "
                         f"[--until WHEN]")
    if until and state != "off":
        raise SystemExit("--until goes with `off`")
    picked = pick_tasks(names)
    now = time.time()
    end = parse_until(until, now) if until else None
    if end is not None and end <= now:
        raise SystemExit("--until is in the past")
    if state == "only":
        write_switches({name: {"since": now, "until": None}
                        for name, *_ in TASKS if name not in picked})
        return cmd_tasks()
    off = read_switches()
    for n in picked:
        if state == "off":
            off[n] = {"since": now, "until": end}
        else:
            off.pop(n, None)
    write_switches(off)
    return cmd_tasks()


# ── the schedule ───────────────────────────────────────────────────────────
# `next` is the one place that decides what runs next. Callers only decide
# whether it fits: if a repo task (vault/optimize) is too big for what's left,
# they ask again with --small.

NEWS_DAY_PATH = os.path.expanduser(
    os.environ.get("TASKS_QUEUE_NEWS_DAY", "~/.claude/state/tasks-queue-news-day.json"))


def news_ran_today():
    try:
        with open(NEWS_DAY_PATH) as f:
            return json.load(f).get("date") == time.strftime("%Y-%m-%d")
    except (OSError, ValueError):
        return False


def cmd_news_ran():
    os.makedirs(os.path.dirname(NEWS_DAY_PATH), exist_ok=True)
    tmp = NEWS_DAY_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"date": time.strftime("%Y-%m-%d")}, f)
    os.replace(tmp, NEWS_DAY_PATH)
    return 0


def next_task(skip=(), small=False, missing_news=False):
    """P1 an undone Tasks.md item, P2 today's first news batch, P3 an app's
    optimization PRs to review, else an app to optimize, P4 news as filler.
    `skip`: vault task texts the caller won't run (already tried, or failed
    too often). `small`: only news fits. Tasks switched off are passed over;
    with nothing left, {kind: idle}: the caller stops instead of falling back
    to its own defaults."""
    off, models = read_switches(), read_models()
    if not small and task_on("vault", off):
        try:
            for _, line in undone_tasks(get_content()):
                text = task_text(line)
                if text not in skip:
                    return {"kind": "vault", "priority": "P1", "type": "scheduling",
                            "model": models["vault"], "text": text}
        except Exception as e:  # vault down: the other tiers still run
            print(f"note: Tasks.md unreadable ({e}); skipping P1", file=sys.stderr)
    if task_on("news-daily", off) and (not news_ran_today() or (small and missing_news)):
        return {"kind": "news", "priority": "P2", "type": "scheduling",
                "model": models["news-daily"], "why": "daily"}
    if not small:
        # Review first: new optimizations wait until the old ones are judged.
        t = ((task_on("review", off) and review_task())
             or (task_on("optimize", off) and optimize_task()))
        if t:
            return dict(t, priority="P3", type="consuming", model=models[t["kind"]])
    if task_on("news-filler", off):
        return {"kind": "news", "priority": "P4", "type": "consuming",
                "model": models["news-filler"], "why": "filler"}
    return {"kind": "idle", "why": "nothing left to run: the rest is switched off "
                                   "(tasks_queue.py tasks)"}


def cmd_next(args):
    skip, small, i = [], False, 0
    while i < len(args):
        if args[i] == "--small":
            small = True
        elif args[i] == "--skip" and i + 1 < len(args):
            i += 1
            skip.append(args[i])
        i += 1
    print(json.dumps(next_task(skip, small, "--missing-news" in args), ensure_ascii=False))
    return 0


def cmd_optimize_done(app, status, note=""):
    """Record a visit. status: skip | optimized | findings | failed."""
    state = read_optimize_state()
    entry = state.get(app, {})
    entry.update(status=status, reason=note[:200], ts=time.time(),
                 visits=entry.get("visits", 0) + 1)
    state[app] = entry
    write_optimize_state(state)
    return 0


def cmd_optimize_list():
    state = read_optimize_state()
    for name in sorted(state):
        e = state[name]
        held = "".join(f" #{n}" for n in e.get("review", {}).get("held", []))
        print(f"{name}\t{e.get('status')}\tvisits={e.get('visits', 0)}\t{e.get('reason', '')}"
              + (f"\theld:{held}" if held else ""))
    return 0


def cmd_mark(target):
    lines = get_content().splitlines()
    for i, line in undone_tasks("\n".join(lines)):
        if task_text(line) == task_text(target):
            lines[i] = mark_done(line)
            put_content("\n".join(lines) + "\n")
            return 0
    return 1


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: tasks_queue.py next [--small [--missing-news]] [--skip TEXT]...|news-ran|pick|list|"
              "mark <text>|news|optimize|optimize-done <app> <status> [note]|optimize-list|"
              "review|review-done <app> <done|failed> [open PR number]...|"
              "tasks|only <task|type|all>...|on <task|type|all>...|off <task|type|all>... [--until WHEN]|"
              "model <task|type|all>... <model id|default>",
              file=sys.stderr)
        sys.exit(2)
    if sys.argv[1] == "tasks":
        sys.exit(cmd_tasks())
    elif sys.argv[1] == "model":
        sys.exit(cmd_model(sys.argv[2:]))
    elif sys.argv[1] in ("on", "off", "only"):
        sys.exit(cmd_switch(sys.argv[1], sys.argv[2:]))
    elif sys.argv[1] == "next":
        sys.exit(cmd_next(sys.argv[2:]))
    elif sys.argv[1] == "news-ran":
        sys.exit(cmd_news_ran())
    elif sys.argv[1] == "pick":
        sys.exit(cmd_pick())
    elif sys.argv[1] == "list":
        sys.exit(cmd_list())
    elif sys.argv[1] == "news":
        sys.exit(cmd_news())
    elif sys.argv[1] == "optimize":
        sys.exit(cmd_optimize())
    elif sys.argv[1] == "optimize-list":
        sys.exit(cmd_optimize_list())
    elif sys.argv[1] == "optimize-done" and len(sys.argv) >= 4:
        sys.exit(cmd_optimize_done(sys.argv[2], sys.argv[3], " ".join(sys.argv[4:])))
    elif sys.argv[1] == "review":
        sys.exit(cmd_review())
    elif sys.argv[1] == "review-done" and len(sys.argv) >= 4 and sys.argv[3] in ("done", "failed"):
        sys.exit(cmd_review_done(sys.argv[2], sys.argv[3], sys.argv[4:]))
    elif sys.argv[1] == "mark" and len(sys.argv) >= 3:
        sys.exit(cmd_mark(sys.argv[2]))
    else:
        print("unknown command", file=sys.stderr)
        sys.exit(2)
