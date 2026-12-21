#!/usr/bin/env python3
"""
sub-maxer engine. It reads its settings and task list from SKILL.md (next
to this file) on every run, so editing the skill changes what runs. This file
holds only the mechanics a model can't be trusted with: reading usage, timing
against the 5h reset, never opening an off-schedule window, and writing to the
vault.

Commands (cron runs them through run_maxer_work.sh, which sets HOME/PATH/proxy):

  tick    What cron runs, every 10 min. Follows the real reset time instead
          of fixed hours: calls `run` once per window when it is within
          RUN_LEAD_MIN of its reset, and `open` once per pin hour
          (OPEN_HOURS) when no window is open. Every other tick exits
          without writing anything. With `b2b on`, every hour counts as a
          pin hour, so a window is opened as soon as the last one resets.
  open    Start a 5h window with a one-word Haiku ping. If a window is still
          open and resets within 20 min, wait for the reset and ping right
          after it. If it resets later than that, do nothing.
  run     Fill the window that is open right now. Work comes from the
          tasks-queue skill when it can be read: an undone vault Tasks.md
          item first (one at a time, committed to master in its repo), then
          one news batch if today hasn't had one, then review tasks (one
          app's open optimization PRs, verified and merged if they work),
          then optimize tasks (one app under /data/apps each, delivered as a
          PR), then more news. Tasks switched off in the queue
          (`tasks_queue.py off …`) are passed over, and when nothing is
          left the queue says idle and the run stops. The
          queue decides that order (`tasks_queue.py next`); this file only
          decides whether there is quota and whether a task fits. SKILL.md's own tasks are the default, used
          only when the queue can't be read. Start tasks in batches until 5h
          reaches the target, 7d reaches today's budget ceiling, or
          the reset is less than 10 min away. Never runs when no window is
          open, because the first request would open one at the wrong time.
          Running tasks are killed 2 min before the reset for the same
          reason.
  status  Show usage and what `run` would do now.
  off     Pause: scheduled open/run do nothing (logged as skips) until `on`,
          or until --until (2h, 3d, 30m, HH:MM, YYYY-MM-DD, "YYYY-MM-DD HH:MM").
          A run already in progress stops starting new tasks.
  on      Resume.
  weekly off|on
          Ignore / respect the weekly (7d) limit. Off: runs skip today's
          weekly-budget ceiling and fill each window to the 5h target, so the
          week can run out early. Takes --until like `off`.
  b2b on|off
          Back-to-back windows. On: the tick opens the next window as soon
          as the last one resets, at any hour, not only in the pin hours.
          Each window is still filled only in its last hour. `b2b on` takes
          --until like `off`.

Vault output (written only when tasks run), under the vault root:
  claude-maxer/news/YYYY-MM-DD.md   one "## HH:MM · Task" section per task; the
                                    last 7 days only, older notes move to
                                    news/archive/YYYY-MM/ whenever `run` starts
  claude-maxer/log/YYYY-MM-DD.md    one block per run, one line per task
  claude-maxer/optimize/<app>.md    one dated report per optimize or review task
Checks, skips and pings go only to ~/.claude/state/claude-maxer.log.jsonl.

Usage: maxer.py tick | run|open|status [--dry-run] | off [--until WHEN] | on
               | weekly off [--until WHEN] | weekly on
               | b2b on [--until WHEN] | b2b off
"""
import argparse
import fcntl
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timedelta

SKILL_DIR = os.path.dirname(os.path.abspath(__file__))
SKILL_PATH = os.path.join(SKILL_DIR, "SKILL.md")

AGENT = "claude"

STATE_DIR = os.path.expanduser("~/.claude/state")
SNAPSHOT_PATH = os.path.join(STATE_DIR, "usage_snapshot.json")
LOG_PATH = os.path.join(STATE_DIR, "claude-maxer.log.jsonl")
ROTATION_PATH = os.path.join(STATE_DIR, "claude-maxer-rotation.json")
NEWS_DB = os.path.join(os.path.realpath(SKILL_DIR), "data", "sub-maxer.sqlite3")
BUDGET_PATH = os.path.join(STATE_DIR, "claude-maxer-day.json")
PAUSE_PATH = os.path.join(STATE_DIR, "claude-maxer-off.json")  # present = paused
WEEKLY_OFF_PATH = os.path.join(STATE_DIR, "claude-maxer-weekly-off.json")  # present = ignore 7d
B2B_PATH = os.path.join(STATE_DIR, "claude-maxer-b2b.json")  # present = back-to-back windows
WORK_DIR = os.path.join(STATE_DIR, "claude-maxer-work")  # neutral cwd: no repo CLAUDE.md
RUN_LOCK = "/tmp/claude-maxer-run.lock"
TICK_LOCK = "/tmp/claude-maxer-tick.lock"
TICK_PATH = os.path.join(STATE_DIR, "claude-maxer-tick.json")  # window/pin a tick already handled
# Shared with the */2 fetch cron: fetch_usage_oauth.py rotates a single-use
# OAuth refresh token, so two fetchers must never overlap.
FETCH_LOCK = "/tmp/claude-usage-fetch.lock"

# Fixed safety mechanics — deliberately not in SKILL.md.
STOP_MARGIN_MIN = 10       # stop starting tasks this close to the reset
KILL_MARGIN_S = 120        # hard-kill running tasks this long before the reset
SNAPSHOT_MAX_AGE_S = 20 * 60
OPEN_WAIT_MAX_S = 20 * 60  # opener waits for a reset at most this long
OPEN_HOURS = (3, 8, 13, 18, 23)  # tick opens a window only during these hours (any hour with b2b on)
RUN_LEAD_MIN = 60          # tick starts `run` this long before the window resets
SAME_RESET_S = 300         # resets_at jitters between fetches; this close = same window
DEFAULT_TASK_PCT = 4.0     # first guess at 5h% per task; replaced by measurement
PING_MODEL = "claude-haiku-4-5-20251001"

# Fallbacks if SKILL.md's settings block lacks a key. Each key can also be
# overridden by env MAXER_<KEY> (for manual tests).
DEFAULTS = {
    "target_5h": 95.0,
    "overshoot": 3.0,
    "weekly_target": 95.0,
    "concurrency": 3,
    "model": "claude-opus-5-5",
    "codex_model": "",  # empty = Codex CLI configured default
    "codex_news_model": "gpt-6-luna",
    "budget_usd": "5",
    "task_timeout_min": 25,
}
CFG = dict(DEFAULTS)
TASKS = []  # [(slug, title, prompt)], loaded from SKILL.md

# The task queue (tasks-queue skill) outranks SKILL.md's own tasks: tier 1 is
# the vault's Tasks.md, tier 2 its news tasks. SKILL.md's tasks are the
# default, used only when the queue can't be read.
QUEUE_SCRIPT = os.path.join(SKILL_DIR, "..", "tasks-queue", "tasks_queue.py")
QUEUE_TIMEOUT_S = 90         # the vault container has hung before; never wait on it long
DAILY_LOOKBACK_DAYS = 7     # a daily-pinned task skips titles from the past week, not just today
NEWS_KEEP_DAYS = 7          # daily news notes kept in news/; older ones move to news/archive/YYYY-MM/
VAULT_TASK_ROOT = "/data/apps"  # repos a vault task may target
VAULT_FAILS_PATH = os.path.join(STATE_DIR, "claude-maxer-vault-fails.json")
MAX_VAULT_ATTEMPTS = 2       # then skip that task until the user edits it
DEFAULT_VAULT_PCT = 10.0     # first guess at 5h% per vault task; replaced by measurement
DEFAULT_OPT_PCT = 10.0       # same, per optimize or review task

VAULT_ROOT = os.environ.get("OBSIDIAN_VAULT_PATH", "/data/nextcloud_client/obsidian/lidaning")


def select_agent(agent):
    """New provider state; existing Claude/queue/vault state stays in place."""
    global AGENT, STATE_DIR, SNAPSHOT_PATH, LOG_PATH, BUDGET_PATH, PAUSE_PATH
    global WEEKLY_OFF_PATH, B2B_PATH, TICK_PATH, FETCH_LOCK
    AGENT = agent
    if agent == "codex":
        STATE_DIR = os.path.join(os.path.expanduser(os.environ.get("CODEX_HOME", "~/.codex")),
                                 "state", "maxer")
        for name, filename in (
            ("SNAPSHOT_PATH", "usage_snapshot.json"), ("LOG_PATH", "maxer.log.jsonl"),
            ("BUDGET_PATH", "day.json"), ("PAUSE_PATH", "off.json"),
            ("WEEKLY_OFF_PATH", "weekly-off.json"), ("B2B_PATH", "b2b.json"),
            ("TICK_PATH", "tick.json"),
        ):
            globals()[name] = os.path.join(STATE_DIR, filename)
        FETCH_LOCK = os.path.join(STATE_DIR, "fetch.lock")
    os.makedirs(STATE_DIR, exist_ok=True)


def worker_command(prompt, model=None, news=False):
    if AGENT == "codex":
        from codex_backend import worker_command as command
        codex_model = CFG["codex_news_model"] if news else CFG["codex_model"]
        return command(prompt, codex_model, news=news)
    cmd = ["claude", "-p", prompt, "--model", model or CFG["model"],
           "--output-format", "json", "--max-budget-usd", CFG["budget_usd"]]
    if news:
        return cmd + ["--tools", "WebSearch,WebFetch", "--allowedTools", "WebSearch", "WebFetch",
                      "--strict-mcp-config"]
    return cmd + ["--dangerously-skip-permissions"]


def execute_worker(cmd, cwd, timeout):
    """Kill the whole worker process group, including tools, at the deadline."""
    proc = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, start_new_session=True)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def worker_output(process):
    if AGENT == "codex":
        from codex_backend import parse_output
        return parse_output(process)
    return json.loads(process.stdout)


# ── SKILL.md: settings + tasks ─────────────────────────────────────────────

class SkillError(Exception):
    pass


def slugify(title):
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")


def load_skill(path=SKILL_PATH):
    """Parse the ```maxer-settings block and the `## Tasks` section."""
    with open(path) as f:
        text = f.read()

    cfg = dict(DEFAULTS)
    m = re.search(r"```maxer-settings\n(.*?)```", text, re.S)
    if m:
        for line in m.group(1).splitlines():
            line = line.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            k, v = (s.strip() for s in line.split(":", 1))
            if k in DEFAULTS:
                cfg[k] = v
    for k in DEFAULTS:
        if f"MAXER_{k.upper()}" in os.environ:
            cfg[k] = os.environ[f"MAXER_{k.upper()}"]
    try:
        for k, d in DEFAULTS.items():
            cfg[k] = type(d)(cfg[k])
    except ValueError as e:
        raise SkillError(f"bad value in maxer-settings: {e}")

    m = re.search(r"^## Tasks[^\n]*\n(.*?)(?=^## |\Z)", text, re.S | re.M)
    if not m:
        raise SkillError("SKILL.md has no '## Tasks' section")
    tasks = []
    for block in re.split(r"^### ", m.group(1), flags=re.M)[1:]:
        title, _, body = block.partition("\n")
        title, body = title.strip(), body.strip()
        if title and body:
            tasks.append((slugify(title), title, body))
    if not tasks:
        raise SkillError("the '## Tasks' section has no '### Title' + prompt entries")
    return cfg, tasks


def use_skill():
    global CFG, TASKS
    CFG, TASKS = load_skill()


# ── small helpers ──────────────────────────────────────────────────────────

DAILY_LOG_DIR = os.path.abspath(os.path.join(SKILL_DIR, "../../logs"))


def log(status, **fields):
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(LOG_PATH, "a") as f:
        f.write(json.dumps({"ts": time.time(), "status": status, **fields}) + "\n")
    try:
        os.makedirs(DAILY_LOG_DIR, exist_ok=True)
        with open(os.path.join(DAILY_LOG_DIR, f"{datetime.now():%Y-%m-%d}.log"), "a") as f:
            f.write(json.dumps({"timestamp": datetime.now().astimezone().isoformat(),
                                "component": "sub-maxer", "agent": AGENT,
                                "operation": status, "items": fields.get("items", 0),
                                "success": not fields.get("error")}) + "\n")
    except OSError as exc:
        print(f"daily log unavailable: {exc}", file=sys.stderr)
    print(f"[{datetime.now():%H:%M:%S}] {status} {json.dumps(fields, ensure_ascii=False)}")


def hm(ts):
    return datetime.fromtimestamp(ts).strftime("%H:%M")


def refresh_snapshot():
    """Fetch fresh usage under the shared fetch lock. Best-effort."""
    if AGENT == "codex":
        from codex_backend import normalize_usage, read_rate_limits
        with open(FETCH_LOCK, "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            # Always require a successful live read; never reuse stale quota
            # after a failed authentication/network/shape check.
            usage = normalize_usage(read_rate_limits(),
                                    limit_id=os.environ.get("MAXER_CODEX_LIMIT_ID", "codex"))
            tmp = SNAPSHOT_PATH + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"cached_at": time.time(), "usage": usage}, f)
            os.replace(tmp, SNAPSHOT_PATH)
        return
    with open(FETCH_LOCK, "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            subprocess.run(
                [sys.executable, os.path.join(SKILL_DIR, "fetch_usage_oauth.py")],
                capture_output=True, text=True, timeout=90,
            )
        except subprocess.TimeoutExpired:
            pass


def read_usage():
    with open(SNAPSHOT_PATH) as f:
        snap = json.load(f)
    if AGENT == "codex":
        return dict(snap["usage"], age=time.time() - snap.get("cached_at", 0))
    rl = snap.get("rate_limits", {})
    five, seven = rl.get("five_hour") or {}, rl.get("seven_day") or {}
    return {
        "five_pct": five.get("used_percentage"),
        "five_reset": five.get("resets_at"),
        "seven_pct": seven.get("used_percentage"),
        "seven_reset": seven.get("resets_at"),
        "age": time.time() - snap.get("cached_at", 0),
    }


def fresh_usage():
    refresh_snapshot()
    return read_usage()


def window_open(u, now):
    return bool(u["five_reset"]) and u["five_reset"] > now


def day_budget(u, now, persist=True):
    """Today's 7d ceiling. Once per day (and again if a new week starts), what
    is left of the week up to weekly_target is split evenly over the days
    left until the weekly reset; today may spend one share. Earlier heavy use
    shrinks the share but never blocks a day outright. Returns a dict:
    seven_start, budget (pp), ceiling (%), new (first computed now)."""
    today = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    try:
        with open(BUDGET_PATH) as f:
            b = json.load(f)
        if b.get("date") == today and abs((b.get("seven_reset") or 0)
                                          - (u["seven_reset"] or 0)) < SAME_RESET_S:
            return dict(b, new=False)
    except (OSError, ValueError):
        pass
    tgt, seven = CFG["weekly_target"], u["seven_pct"] or 0
    midnight = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0).timestamp()
    days_left = ((u["seven_reset"] or now + 86400) - midnight) / 86400
    budget = max(0.0, tgt - seven) / max(days_left, 1.0)
    b = {"date": today, "seven_reset": u["seven_reset"], "seven_start": seven,
         "days_left": round(days_left, 2), "budget": round(budget, 1),
         "ceiling": round(min(tgt, seven + budget), 1)}
    if persist:
        with open(BUDGET_PATH, "w") as f:
            json.dump(b, f)
    return dict(b, new=True)


def switch_state(path, now, on_cmd, what):
    """'<what> since …, until …' if the switch file at `path` is set, else
    None. An expired --until clears the switch."""
    try:
        with open(path) as f:
            p = json.load(f)
    except (OSError, ValueError):
        return None
    until = p.get("until")
    if until and until <= now:
        os.remove(path)
        log("switch_expired", switch=os.path.basename(path))
        return None
    since = datetime.fromtimestamp(p.get("since", now)).strftime("%m-%d %H:%M")
    end = datetime.fromtimestamp(until).strftime("%m-%d %H:%M") if until else f"`{on_cmd}`"
    return f"{what} since {since}, until {end}"


def paused(now):
    """Reason string if the off switch is set, else None."""
    return switch_state(PAUSE_PATH, now, "maxer.py on", "switched off")


def weekly_ignored(now):
    """Reason string if the weekly limit is switched off, else None."""
    return switch_state(WEEKLY_OFF_PATH, now, "maxer.py weekly on", "weekly limit ignored")


def b2b_on(now):
    """Reason string if back-to-back windows are switched on, else None."""
    return switch_state(B2B_PATH, now, "maxer.py b2b off", "on")


def parse_until(s, now):
    m = re.fullmatch(r"(\d+)\s*([mhd])", s.strip())
    if m:
        return now + int(m[1]) * {"m": 60, "h": 3600, "d": 86400}[m[2]]
    base = datetime.fromtimestamp(now)
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).timestamp()
        except ValueError:
            pass
    try:
        t = datetime.strptime(s, "%H:%M")
    except ValueError:
        raise SystemExit(f"can't parse --until {s!r}: use 2h, 3d, 30m, HH:MM, YYYY-MM-DD "
                         f"or 'YYYY-MM-DD HH:MM'")
    ts = base.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0).timestamp()
    return ts if ts > now else ts + 86400  # next occurrence


def set_switch(path, until, event):
    now = time.time()
    end = parse_until(until, now) if until else None
    if end is not None and end <= now:
        raise SystemExit("--until is in the past")
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(path, "w") as f:
        json.dump({"since": now, "until": end}, f)
    log(event, until=end)
    return end


def clear_switch(path, event):
    if os.path.exists(path):
        os.remove(path)
        log(event)
        return True
    return False


def cmd_off(until):
    end = set_switch(PAUSE_PATH, until, "off")
    print(f"{AGENT}-maxer is OFF until {datetime.fromtimestamp(end):%Y-%m-%d %H:%M}" if end
          else f"{AGENT}-maxer is OFF until `maxer.py --agent {AGENT} on`")
    return 0


def cmd_on():
    print(f"{AGENT}-maxer is ON" if clear_switch(PAUSE_PATH, "on")
          else f"{AGENT}-maxer was already on")
    return 0


def cmd_weekly(state, until):
    """`weekly off`: runs ignore the 7d limit (today's weekly-budget ceiling)
    and fill every window to the 5h target. `weekly on`: respect it again."""
    if state == "off":
        end = set_switch(WEEKLY_OFF_PATH, until, "weekly_off")
        print("weekly limit is IGNORED " + (f"until {datetime.fromtimestamp(end):%Y-%m-%d %H:%M}"
                                            if end else "until `maxer.py weekly on`"))
    else:
        if until:
            raise SystemExit("--until goes with `weekly off`")
        print("weekly limit is RESPECTED again" if clear_switch(WEEKLY_OFF_PATH, "weekly_on")
              else "weekly limit was already respected")
    return 0


def cmd_b2b(state, until):
    """`b2b on`: the tick opens the next 5h window as soon as the last one
    resets, at any hour. `b2b off`: only in the pin hours (OPEN_HOURS)."""
    if state == "on":
        end = set_switch(B2B_PATH, until, "b2b_on")
        print("back-to-back windows are ON " + (f"until {datetime.fromtimestamp(end):%Y-%m-%d %H:%M}"
                                                if end else "until `maxer.py b2b off`"))
    else:
        if until:
            raise SystemExit("--until goes with `b2b on`")
        print("back-to-back windows are OFF (pin hours only)" if clear_switch(B2B_PATH, "b2b_off")
              else "back-to-back windows were already off")
    return 0


def gate(u, now, *, daily_news=False):
    """(ok, reason) for starting more work right now."""
    off = paused(now)
    if off:
        return False, off
    if u["age"] > SNAPSHOT_MAX_AGE_S:
        return False, f"usage snapshot is {int(u['age'] / 60)} min old"
    # A scheduled digest may itself start an unused Codex window. No ping.
    idle = daily_news and AGENT == "codex" and u["five_reset"] is None and u["five_pct"] == 0
    if not idle and not window_open(u, now):
        return False, "no 5h window open (starting work now would open an off-schedule window)"
    left_min = (u["five_reset"] - now) / 60 if not idle else float("inf")
    if left_min <= STOP_MARGIN_MIN:
        return False, f"window resets {hm(u['five_reset'])}, only {left_min:.0f} min left"
    if u["five_pct"] is not None and u["five_pct"] >= CFG["target_5h"]:
        return False, f"5h at {u['five_pct']}%, target {CFG['target_5h']:.0f}% reached"
    ceiling = day_budget(u, now)["ceiling"]
    if weekly_ignored(now):
        return True, "ok"
    if u["seven_pct"] is not None and u["seven_pct"] >= ceiling:
        return False, f"7d at {u['seven_pct']}%, today's weekly-budget ceiling is {ceiling}%"
    return True, "ok"


def next_tasks(n, tasks, *, advance=True):
    """Round-robin through the news tasks across runs, by title, so
    editing the list doesn't reset or skip the rotation badly."""
    if n < 1 or not tasks:
        return []
    try:
        with open(ROTATION_PATH) as f:
            last = json.load(f).get("last")
    except (OSError, ValueError):
        last = None
    titles = [t[1] for t in tasks]
    idx = titles.index(last) + 1 if last in titles else 0
    picked = [tasks[(idx + i) % len(tasks)] for i in range(min(n, len(tasks)))]
    if advance:
        save_rotation(picked)
    return picked


def save_rotation(picked):
    if picked:
        with open(ROTATION_PATH + ".tmp", "w") as f:
            json.dump({"last": picked[-1][1]}, f)
        os.replace(ROTATION_PATH + ".tmp", ROTATION_PATH)


# ── task queue ─────────────────────────────────────────────────────────────

def queue_call(*args):
    """(returncode, stdout) from tasks_queue.py, or None if it can't run."""
    try:
        p = subprocess.run([sys.executable, QUEUE_SCRIPT, *args], capture_output=True,
                           text=True, timeout=QUEUE_TIMEOUT_S)
        return p.returncode, p.stdout
    except (OSError, subprocess.TimeoutExpired):
        return None


def news_source():
    """(tasks, source, daily): the queue's news tasks, or SKILL.md's defaults
    when the queue can't be read or lists none. `daily`: titles of tasks
    pinned into each day's first batch and kept out of the rotation."""
    r = queue_call("news")
    if r and r[0] == 0:
        try:
            listed = json.loads(r[1])
            tasks = [(slugify(t["title"]), t["title"], t["prompt"]) for t in listed]
            if tasks:
                return tasks, "tasks-queue", {t["title"] for t in listed if t.get("daily")}
        except (ValueError, KeyError, TypeError):
            pass
    return TASKS, "sub-maxer defaults", set()


def read_fails():
    try:
        with open(VAULT_FAILS_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def next_work(skip=(), small=False, missing_news=False):
    """The queue's next task ({kind: vault|news|review|optimize, ...}), or None if
    the queue can't be read. `skip`: vault tasks not to hand out."""
    args = ["next"] + (["--small"] if small else [])
    if missing_news:
        args.append("--missing-news")
    for t in skip:
        args += ["--skip", t]
    r = queue_call(*args)
    if not r or r[0] != 0:
        return None
    try:
        return json.loads(r[1])
    except ValueError:
        return None


def describe(task):
    if not task:
        return "queue unreadable (SKILL.md defaults would run)"
    grade = f"{task['priority']} " if task.get("priority") else ""
    if task.get("model"):
        grade += f"[{task['model']}] "
    if task["kind"] == "vault":
        return f"{grade}vault task: {task['text'][:80]}"
    if task["kind"] == "review":
        return (f"{grade}review {task['app']}: "
                + " ".join(f"#{p['number']}" for p in task["prs"]) + f" on {task['repo']}")
    if task["kind"] == "optimize":
        return (f"{grade}optimize {task['app']} → " + (f"PR to {task['repo']}" if task["pr"]
                                                      else "local branch only, no PR"))
    if task["kind"] == "idle":
        return f"none, run would stop: {task.get('why')}"
    return f"{grade}news ({task.get('why')})"


def pr_state(url):
    """MERGED | CLOSED | OPEN, or "" if gh can't say."""
    try:
        p = subprocess.run(["gh", "pr", "view", url, "--json", "state", "--jq", ".state"],
                           capture_output=True, text=True, timeout=60)
        return p.stdout.strip() if p.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def pr_ok(url, repo):
    """True if `url` is a PR that exists in `repo` (owner/name)."""
    if not url.startswith(f"https://github.com/{repo}/pull/"):
        return False
    try:
        return subprocess.run(["gh", "pr", "view", url, "--json", "url"], capture_output=True,
                              timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def branch_ts(repo, branch):
    try:
        ts = subprocess.run(["git", "-C", repo, "log", "-1", "--format=%ct", branch],
                            capture_output=True, text=True, timeout=30).stdout.strip()
        return float(ts or 0)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 0.0


VAULT_PROMPT = """You are running unattended for sub-maxer. A task from the user's Obsidian \
vault Tasks.md reads:

"{task}"

Repos live under {root}. Work out which repo the task is about, cd into it, and implement \
the task: make the needed changes and run any existing lint/typecheck/build/test step for \
the touched area. Keep the change scoped to this task; no unrelated cleanup.

Before committing, check `git branch --show-current` and `git status`. Commit to master. \
If the repo is on another branch or has uncommitted work you didn't make, stop without \
committing. Do not push, and do not open a PR.

If the task is unclear, needs a decision from the user, or you can't tell which repo it \
means, change nothing and stop.

End your reply with exactly these two lines:
REPO: <absolute path of the repo, or none>
RESULT: done | skipped <one-line reason>"""


def last_commit_ts(repo):
    try:
        br = subprocess.run(["git", "-C", repo, "branch", "--show-current"],
                            capture_output=True, text=True, timeout=30).stdout.strip()
        ts = subprocess.run(["git", "-C", repo, "log", "-1", "--format=%ct"],
                            capture_output=True, text=True, timeout=30).stdout.strip()
        return br, float(ts or 0)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None, 0.0


def run_optimize_task(task, deadline):
    """Run one optimize task with full tools, cwd the app's repo. The worker
    edits only a fresh worktree and delivers a PR. File its report in the
    vault, record the outcome in the queue, and remove the worktree (the
    branch stays). "optimized" is believed only if the PR exists, or, where
    no PR is allowed, the branch got a new commit."""
    app, path = task["app"], task["path"]
    started = time.time()
    res = {"slug": "optimize", "title": f"optimize: {app}", "start": started,
           "items": 0, "cost": 0.0}
    cmd = worker_command(task["prompt"], task.get("model"))
    timeout = max(0.1, min(CFG["task_timeout_min"] * 60, deadline - started))
    reply = ""
    try:
        p = execute_worker(cmd, cwd=path, timeout=timeout)
        out = worker_output(p)
        res["cost"] = float(out.get("total_cost_usd") or 0)
        res["tokens"] = token_usage(out)
        reply = PRACTICE_BLOCK.sub("", out.get("result") or "").strip()
    except subprocess.TimeoutExpired:
        res["error"] = "killed before the window reset"
    except ValueError:
        res["error"] = "unparseable output"
    res["end"] = time.time()

    outcome = (re.findall(r"^APP:\s*(.+)$", reply, re.M) or [""])[-1].strip()
    pr = (re.findall(r"^PR:\s*(\S+)", reply, re.M) or ["none"])[-1]
    status, _, why = outcome.partition(" ")
    if res.get("error") or status not in ("skip", "optimized", "findings"):
        status, why = "failed", res.get("error") or "no APP line in the reply"
        res["error"] = why
    elif status == "optimized":
        if task.get("pr"):
            if pr_ok(pr, task["repo"]):
                why = pr
            else:
                status, why = "findings", f"claimed optimized, but no PR found ({pr})"
        elif branch_ts(path, task["branch"]) >= int(started):
            why = f"local branch {task['branch']} (no PR: origin is {task['repo'] or 'none'})"
        else:
            status, why = "findings", f"claimed optimized, but {task['branch']} has no new commit"
    res["outcome"] = f"{status} {why}".strip()
    queue_call("optimize-done", app, status, why)
    if os.path.isdir(task.get("worktree", "")):
        subprocess.run(["git", "-C", path, "worktree", "remove", "--force", task["worktree"]],
                       capture_output=True, timeout=60)
    subprocess.run(["git", "-C", path, "worktree", "prune"], capture_output=True, timeout=60)
    body = reply or f"_No report: {why}_"
    vault_append(f"claude-maxer/optimize/{app}.md",
                 f"\n## {datetime.fromtimestamp(started):%Y-%m-%d %H:%M} · {status}\n\n{body}\n",
                 heading=f"# Optimize — {app}\n\n`{path}` · one report per sub-maxer "
                         f"visit, newest last.\n")
    return res


def run_review_task(task, deadline):
    """Run one review task with full tools, cwd the app's repo. The worker
    verifies the app's open optimization PRs in a fresh worktree and merges
    the ones that work. What happened to each PR is read back from GitHub,
    never from the reply; PRs still open are reported to the queue, which
    holds them for the user."""
    app, path = task["app"], task["path"]
    started = time.time()
    res = {"slug": "review", "title": f"review: {app}", "start": started,
           "items": 0, "cost": 0.0}
    cmd = worker_command(task["prompt"], task.get("model"))
    timeout = max(0.1, min(CFG["task_timeout_min"] * 60, deadline - started))
    reply = ""
    try:
        p = execute_worker(cmd, cwd=path, timeout=timeout)
        out = worker_output(p)
        res["cost"] = float(out.get("total_cost_usd") or 0)
        res["tokens"] = token_usage(out)
        reply = PRACTICE_BLOCK.sub("", out.get("result") or "").strip()
    except subprocess.TimeoutExpired:
        res["error"] = "killed before the window reset"
    except ValueError:
        res["error"] = "unparseable output"
    res["end"] = time.time()

    by_state = {"MERGED": [], "CLOSED": [], "OPEN": []}
    for pr in task["prs"]:
        # Unknown counts as open: a PR is never dropped from review on a gh hiccup.
        by_state.get(pr_state(pr["url"]), by_state["OPEN"]).append(pr["number"])
    nums = lambda ns: " ".join(f"#{n}" for n in ns)  # noqa: E731
    summary = " · ".join(f"{label} {nums(ns)}" for label, ns in (
        ("merged", by_state["MERGED"]), ("closed", by_state["CLOSED"]),
        ("held", by_state["OPEN"])) if ns)
    if not res.get("error") and not re.search(r"^REVIEW:\s*done", reply, re.M):
        res["error"] = "no REVIEW line in the reply"
    if res.get("error"):
        res["error"] += f" ({summary.replace('held', 'still open')})"
    res["outcome"] = summary
    queue_call("review-done", app, "failed" if res.get("error") else "done",
               *map(str, by_state["OPEN"]))
    if os.path.isdir(task.get("worktree", "")):
        subprocess.run(["git", "-C", path, "worktree", "remove", "--force", task["worktree"]],
                       capture_output=True, timeout=60)
    subprocess.run(["git", "-C", path, "worktree", "prune"], capture_output=True, timeout=60)
    body = reply or f"_No report: {res.get('error')}_"
    vault_append(f"claude-maxer/optimize/{app}.md",
                 f"\n## {datetime.fromtimestamp(started):%Y-%m-%d %H:%M} · review · "
                 f"{res.get('error') or summary}\n\n{body}\n",
                 heading=f"# Optimize — {app}\n\n`{path}` · one report per sub-maxer "
                         f"visit, newest last.\n")
    return res


def run_vault_task(text, deadline, model=None):
    """Run one vault task with full tools. Mark it done only if a new commit
    landed on master in the repo it names; otherwise count a failed attempt."""
    started = time.time()
    res = {"slug": "vault-task", "title": f"vault task: {text[:60]}", "start": started,
           "items": 0, "cost": 0.0}
    cmd = worker_command(VAULT_PROMPT.format(task=text, root=VAULT_TASK_ROOT), model)
    timeout = max(0.1, min(CFG["task_timeout_min"] * 60, deadline - started))
    try:
        p = execute_worker(cmd, cwd=VAULT_TASK_ROOT, timeout=timeout)
        out = worker_output(p)
        res["cost"] = float(out.get("total_cost_usd") or 0)
        res["tokens"] = token_usage(out)
        reply = out.get("result") or ""
    except subprocess.TimeoutExpired:
        reply, res["error"] = "", "killed before the window reset"
    except ValueError:
        reply, res["error"] = "", "unparseable output"
    res["end"] = time.time()

    repo = (re.findall(r"^REPO:\s*(\S+)", reply, re.M) or ["none"])[-1]
    result = (re.findall(r"^RESULT:\s*(.+)$", reply, re.M) or [""])[-1].strip()
    if not res.get("error"):
        repo_ok = (repo.startswith(VAULT_TASK_ROOT + "/")
                   and os.path.isdir(os.path.join(repo, ".git")))
        br, ts = last_commit_ts(repo) if repo_ok else (None, 0.0)
        if result.startswith("done") and br == "master" and ts >= int(started):
            r = queue_call("mark", text)
            res["repo"] = repo
            if not r or r[0] != 0:
                res["error"] = f"committed in {repo} but marking the vault task failed"
        else:
            res["error"] = (result or "no RESULT line")[:120] + (
                "" if result.startswith("skipped") else f" (repo {repo}, no new master commit)")
    if res.get("error"):
        fails = read_fails()
        fails[text] = fails.get(text, 0) + 1
        with open(VAULT_FAILS_PATH, "w") as f:
            json.dump(fails, f, ensure_ascii=False)
        res["attempt"] = fails[text]
    return res


# ── vault ──────────────────────────────────────────────────────────────────
# Plain file appends into the vault folder rather than the obsidian-vault MCP
# container: on 2026-09-27 that container's sessions hung mid-run (healthz
# fine, every call timing out) and a finished digest was lost. The vault is a
# local folder that Nextcloud syncs, so a file write is all a note needs.

def note_path(day):
    return f"claude-maxer/news/{day}.md"


def archived_path(day):
    return f"claude-maxer/news/archive/{day[:7]}/{day}.md"


def archive_news(now):
    """Move daily news notes older than NEWS_KEEP_DAYS (today included) into
    news/archive/YYYY-MM/, and repoint the log notes' [[news/day]] links."""
    keep_from = (datetime.fromtimestamp(now) - timedelta(days=NEWS_KEEP_DAYS - 1)).strftime("%Y-%m-%d")
    news_dir = os.path.join(VAULT_ROOT, "claude-maxer/news")
    moved = []
    for name in sorted(os.listdir(news_dir)) if os.path.isdir(news_dir) else []:
        day = name[:-3]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.md", name) or day >= keep_from:
            continue
        dest = os.path.join(VAULT_ROOT, archived_path(day))
        if os.path.exists(dest):
            log("archive_error", file=name, error="already archived")
            continue
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        os.rename(os.path.join(news_dir, name), dest)
        moved.append(day)
    for day in moved:
        log_file = os.path.join(VAULT_ROOT, log_note(day))
        try:
            with open(log_file) as f:
                text = f.read()
            new = text.replace(f"[[{note_path(day)[:-3]}|", f"[[{archived_path(day)[:-3]}|")
            if new != text:
                with open(log_file, "w") as f:
                    f.write(new)
        except OSError:
            pass
    if moved:
        log("news_archived", days=moved)
    return moved


def covered_titles(path, days=1):
    """Titles already in today's note (and the `days - 1` notes before it),
    so a later task doesn't repeat them."""
    day = datetime.strptime(os.path.basename(path)[:-3], "%Y-%m-%d")
    titles = []
    for i in range(days):
        d = (day - timedelta(days=i)).strftime("%Y-%m-%d")
        p = note_path(d)
        if not os.path.exists(os.path.join(VAULT_ROOT, p)):
            p = archived_path(d)
        try:
            with open(os.path.join(VAULT_ROOT, p)) as f:
                titles += re.findall(r"\*\*\[([^\]]+)\]\(", f.read())
        except OSError:
            pass
    return titles


_vault_lock = threading.Lock()  # parallel tasks append to the same daily note


def vault_append(path, text, heading=None):
    full = os.path.join(VAULT_ROOT, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with _vault_lock, open(full, "a") as f:
        if heading and f.tell() == 0:
            text = heading + text
        f.write(text)


def log_note(day):
    return f"claude-maxer/log/{day}.md"


def vault_decision(now, u, line):
    """One line per scheduled decision in the vault log. On the day's first
    entry, the note heading and today's weekly budget go first."""
    day = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    b = day_budget(u, now)
    head = ""
    if b["new"] or not os.path.exists(os.path.join(VAULT_ROOT, log_note(day))):
        head = (f"\n**Today's budget:** {b['budget']}pp of the weekly limit "
                f"(7d {b['seven_start']}% → ceiling {b['ceiling']}%, "
                f"{b['days_left']} days to the weekly reset)\n\n")
    vault_append(log_note(day), head + line + "\n",
                 heading=f"# sub-maxer log — {day}\n\nEvery scheduled open/run decision, "
                         f"and every task. News lands in claude-maxer/news/.\n")


# ── one task ───────────────────────────────────────────────────────────────

PRACTICE_BLOCK = re.compile(r"=== English Practice ===.*?=== English Practice ===\s*", re.S)
ENTRY = re.compile(r"^\s*\d+\.\s+\*\*\[.+?\]\(https?://", re.M)

# Appended to every SKILL.md task prompt: what the engine needs to parse,
# dedupe and store the reply. Task authors write only the *what*.
CONTRACT = (
    "\n\n---\nYou are running unattended. Your reply is saved verbatim into a notes vault, "
    "so reply with nothing except a numbered list: no preamble, no closing remarks, no "
    "English-practice block. You have only WebSearch and WebFetch. Run several different "
    "searches. Open each final URL and verify the article text is readable without login, "
    "CAPTCHA, a bot challenge or payment. Use social platforms for discovery only. "
    "Replace blocked links with direct public reports, official documentation, repositories "
    "or papers. Skip unverifiable items. No tag pages, roundup pages, repeated URLs, "
    "citation tokens or tracking parameters. Never invent a URL, a date, or a detail.\n\n"
    "Format, exactly, one entry per item:\n"
    "1. **[Headline in your own words](https://source.url)** · Source · YYYY-MM-DD\n"
    "   Indent with three spaces. In 20–35 words explain what changed and why it matters."
)


DAILY_LIMITS = {"Papers": 5, "AI": 3, "Community": 2, "Dev & open source": 2}


def compact_list(body, topic):
    """Enforce topic budgets even if a worker returns extra results."""
    kept, urls = [], set()
    for block in re.split(r"\n(?=[ \t]*\d+\.\s)", body):
        link = re.match(r"\s*\d+\.\s+\*\*\[.+?\]\((https?://\S+?)\)\*\*", block)
        if not link or link[1] in urls:
            continue
        urls.add(link[1])
        kept.append(re.sub(r"^\s*\d+\.", f"{len(kept)+1}.", block.strip()))
        if len(kept) >= DAILY_LIMITS.get(topic, 1):
            break
    return "\n\n".join(kept)


def list_only(text):
    """Keep the numbered entries and their indented continuation lines; drop
    any preamble before the list and any commentary after it."""
    kept, started = [], False
    for line in text.splitlines():
        if re.match(r"\s*\d+\.\s", line):
            started = True
        elif started and line.strip() and not line.startswith((" ", "\t")):
            break
        if started:
            kept.append(line)
    return "\n".join(kept).strip()


def build_prompt(task_prompt, already):
    skip = ""
    if already:
        skip = ("\n\nThese items are already in today's note. Do not repeat them, even "
                "from a different source:\n" + "\n".join(f"- {t}" for t in already))
    return task_prompt + CONTRACT + skip


TOKEN_KEYS = ("inputTokens", "cacheCreationInputTokens", "cacheReadInputTokens", "outputTokens")


def token_usage(out):
    """Tokens summed over every model the session used (modelUsage also
    covers subagent/helper models, which the top-level usage omits)."""
    tot = dict.fromkeys(TOKEN_KEYS, 0)
    for m in (out.get("modelUsage") or {}).values():
        for k in TOKEN_KEYS:
            tot[k] += int(m.get(k) or 0)
    return tot


def fmt_tokens(t):
    def n(x):
        return f"{x / 1e6:.1f}M" if x >= 1e6 else f"{x / 1e3:.0f}k" if x >= 1e4 \
            else f"{x / 1e3:.1f}k" if x >= 1e3 else str(x)
    if not t or not any(t.values()):
        return "tokens n/a"
    return (f"{n(t['inputTokens'])} in, {n(t['cacheCreationInputTokens'])} cache write, "
            f"{n(t['cacheReadInputTokens'])} cache read, {n(t['outputTokens'])} out")


@contextmanager
def news_db():
    os.makedirs(os.path.dirname(NEWS_DB), exist_ok=True)
    with closing(sqlite3.connect(NEWS_DB, timeout=15)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS news (
            id INTEGER PRIMARY KEY, starred INTEGER NOT NULL DEFAULT 0 CHECK (starred IN (0, 1)),
            day TEXT NOT NULL, topic TEXT NOT NULL, collected_at REAL NOT NULL,
            agent TEXT NOT NULL, headline TEXT NOT NULL, url TEXT NOT NULL,
            source TEXT, published TEXT, summary TEXT NOT NULL, markdown TEXT NOT NULL,
            UNIQUE (day, topic, url)
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS news_recent ON news(collected_at DESC, id DESC)")
        db.execute("""CREATE INDEX IF NOT EXISTS news_starred
                      ON news(collected_at DESC, id DESC) WHERE starred = 1""")
        yield db


def cmd_news(argv):
    parser = argparse.ArgumentParser(prog="maxer.py news", description="Review local news offline")
    commands = parser.add_subparsers(dest="action", required=True)
    search = commands.add_parser("search", help="list recent stories matching all words")
    search.add_argument("words", nargs="*")
    search.add_argument("--starred", action="store_true")
    search.add_argument("--limit", type=int, default=20, help="maximum results (0 for all)")
    search.add_argument("--json", action="store_true", help="include all fields as JSON")
    for action in ("star", "unstar"):
        commands.add_parser(action).add_argument("id", type=int)
    args = parser.parse_args(argv)
    if args.action == "search" and args.limit < 0:
        parser.error("--limit must be nonnegative")
    try:
        with news_db() as db:
            if args.action != "search":
                if not 0 < args.id < 2**63:
                    parser.error("expected a positive SQLite story ID")
                result = db.execute("UPDATE news SET starred = ? WHERE id = ?",
                                    (args.action == "star", args.id))
                if not result.rowcount:
                    print(f"No story with ID {args.id}", file=sys.stderr)
                    return 1
                message = "Starred" if args.action == "star" else "Unstarred"
                output = f"{message} #{args.id}"
            else:
                words = " ".join(args.words).casefold().split()
                # Literal substring matching works for Chinese and punctuation like C++.
                db.create_function("matches", 1, lambda text: all(w in text.casefold() for w in words))
                filters = ["starred = 1"] if args.starred else []
                if words:
                    filters.append("matches(day || ' ' || topic || ' ' || markdown)")
                where = " WHERE " + " AND ".join(filters) if filters else ""
                rows = db.execute("SELECT * FROM news" + where +
                                  " ORDER BY collected_at DESC, id DESC LIMIT ?", (args.limit or -1,))
                if args.json:
                    output = json.dumps([dict(row) for row in rows], ensure_ascii=False)
                else:
                    output = "\n".join(
                        f"#{r['id']} {'★' if r['starred'] else '☆'} {r['day']} · {r['topic']} · "
                        f"{r['headline']} · {r['source'] or r['agent']}\n  {r['url']}\n  {r['summary']}"
                        for r in rows) or "No matching stories."
    except (sqlite3.Error, OSError) as exc:
        print(f"News database error: {exc}", file=sys.stderr)
        return 1
    print(output)
    return 0


def save_news(day, topic, started, body):
    """Commit a topic in one transaction. Parallel workers use separate connections."""
    rows = []
    for block in re.split(r"\n(?=[ \t]*\d+\.\s)", body):
        if not ENTRY.match(block):
            continue
        match = ENTRY_PARTS.match(block)
        if match:
            headline, url, source, published, summary = match.groups()
        else:
            # Keep linked stories even if the worker omitted source or date.
            link = re.match(r"\s*\d+\.\s+\*\*\[(.+?)\]\((https?://\S+?)\)\*\*(.*)", block, re.S)
            if not link:
                raise ValueError("malformed news link")
            headline, url, summary = link.groups()
            source = published = None
        rows.append((day, topic, started, AGENT, headline, url, source, published,
                     summary.strip(), block.strip()))
    if not rows:
        raise ValueError("no linked entries in digest")
    with news_db() as db:
        db.executemany("""INSERT INTO news
            (day, topic, collected_at, agent, headline, url, source, published, summary, markdown)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(day, topic, url) DO NOTHING""", rows)


def run_task(slug, title, prompt, day, deadline, lookback=1, model=None, local_only=False):
    path = note_path(day)
    already = covered_titles(path, lookback)
    seen = None
    if title in PAPER_TASKS:
        if local_only:
            seen = {}
            if os.path.isfile(NEWS_DB):
                with news_db() as db:
                    rows = db.execute("SELECT headline,url,day FROM news WHERE topic='Papers' AND day < ?", (day,))
                    seen = {paper_id(r["url"]): {"title": r["headline"], "proposed": r["day"]} for r in rows}
        else:
            seen = papers_seen() or {}
    if seen:
        already += papers_already(seen)
    cmd = worker_command(build_prompt(prompt, already), model, news=True)
    started = time.time()
    timeout = max(0.1, min(CFG["task_timeout_min"] * 60, deadline - started))
    res = {"slug": slug, "title": title, "start": started, "items": 0, "cost": 0.0}
    try:
        p = execute_worker(cmd, cwd=WORK_DIR, timeout=timeout)
    except subprocess.TimeoutExpired:
        res.update(end=time.time(), error="killed before the window reset")
        return res
    res["end"] = time.time()
    try:
        out = worker_output(p)
    except ValueError:
        # Keep CLI diagnostics useful without copying raw stderr or credentials into notes.
        if "invalid transport" in (p.stderr or ""):
            res["error"] = "Codex rejected an MCP transport in the worker configuration"
        else:
            res["error"] = f"exit {p.returncode}, unparseable output"
        return res
    res["cost"] = float(out.get("total_cost_usd") or 0)
    res["tokens"] = token_usage(out)
    text = PRACTICE_BLOCK.sub("", out.get("result") or "").strip()
    entries = ENTRY.findall(text)
    if out.get("is_error") or not entries:
        res["error"] = (out.get("subtype") or "no linked entries in reply")[:120]
        return res
    body, docs = list_only(text), []
    if local_only and title not in PAPER_TASKS:
        body = compact_list(body, title)
    if seen is not None:
        body, repeats, docs = filter_papers(body, day, seen, semantic=not local_only)
        if repeats:
            log("papers_repeat", titles=repeats)
        labels = [d["metadata"]["kind"] for d in docs]
        if len(ENTRY.findall(body)) != 5 or labels != ["recent"] * 4 + ["foundational"]:
            res["error"] = "expected four distinct Trending papers and one Classic"
            return res
    try:
        save_news(day, title, started, body)
    except (OSError, sqlite3.Error, ValueError) as e:
        res["error"] = f"news database write failed: {e}"[:120]
        return res
    heading = f"# News — {day}\n\nCollected by sub-maxer, one section per task.\n"
    try:
        vault_append(path, f"\n## {hm(started)} · {title}\n\n{body}\n", heading=heading)
    except Exception as e:
        res["error"] = f"vault write failed: {e}"[:120]
        return res
    if docs and not local_only:
        store_papers(docs)
        res["pdfs"] = save_pdfs(docs)
    res["items"] = len(ENTRY.findall(body))
    return res


# ── paper memory ───────────────────────────────────────────────────────────
# Every paper the Papers task proposes is stored in rag-chroma's "papers"
# collection. Before a run, the prompt lists them all as already covered;
# after it, a paper that slipped through anyway (same arXiv ID or URL, or the
# same paper reworded / linked elsewhere) is dropped before the note is
# written. Best-effort: with rag-mcp down, the 7-day title lookback still
# applies and nothing is stored.

sys.path.insert(0, os.path.join(SKILL_DIR, "..", "rag-chroma", "scripts"))
PAPER_TASKS = {"Papers"}  # news task titles that get the paper memory
PAPERS_COLLECTION = "papers"
# Embedding similarity can't tell "same paper, reworded" from "another paper
# on the same topic": measured 2026-09-29 on 10 papers from the vault, e5
# scored rewordings 0.88–0.94 and different MoE papers up to 0.92 (the earlier
# MiniLM + 0.65 setup was worse: rewordings from 0.48, different papers up to
# 0.73). So repeats are caught by arXiv ID/URL and normalized title, and the
# similarity check only drops near-verbatim entries.
PAPER_DUP_SCORE = 0.95
PAPER_PROMPT_MAX = 400  # newest papers listed in the prompt as already covered
ARXIV_ID = re.compile(r"(?:arxiv\.org|alphaxiv\.org|huggingface\.co)/(?:abs/|pdf/|papers/)?"
                      r"(\d{4}\.\d{4,5})")
ENTRY_PARTS = re.compile(r"\s*\d+\.\s+\*\*\[(.+?)\]\((https?://\S+?)\)\*\*"
                         r"\s*·\s*(.*?)\s*·\s*(\S+)[ \t]*\n?(.*)", re.S)


def paper_id(url):
    """arXiv ID when the link has one, so arxiv/alphaxiv/HF links match;
    otherwise the URL without scheme, www, query or trailing slash."""
    m = ARXIV_ID.search(url)
    if m:
        return f"arxiv:{m.group(1)}"
    return re.sub(r"^https?://(www\.)?|[?#].*$", "", url).rstrip("/")


def rag(tool, args):
    from rag_mcp import call
    return call(tool, args)


def papers_seen():
    """{id: metadata} of every paper proposed so far, or None if rag-mcp is down."""
    try:
        items = rag("rag_list", {"collection": PAPERS_COLLECTION, "limit": 100000})["items"]
        return {i["id"]: i["metadata"] or {} for i in items}
    except Exception as e:
        log("papers_memory", error=str(e)[:200])
        return None


def title_key(title):
    """Title with case, punctuation and spacing ignored."""
    return re.sub(r"[\W_]+", "", title.casefold())


def papers_already(seen):
    newest = sorted(seen.items(), key=lambda kv: kv[1].get("proposed", ""), reverse=True)
    return [f"{m.get('title', pid)} ({pid})" for pid, m in newest[:PAPER_PROMPT_MAX]]


def filter_papers(body, day, seen, *, semantic=True):
    """(body, repeats, docs): the entries not proposed before, renumbered;
    the titles dropped as repeats; and the new papers to store once the
    note is written."""
    blocks = re.split(r"\n(?=\s*\d+\.\s)", body)
    kept, repeats, docs = [], [], []
    for block in blocks:
        m = ENTRY_PARTS.match(block)
        if not m:
            kept.append(block)
            continue
        title, url, source, date, rest = m.groups()
        pid = paper_id(url)
        content = f"{title}. {' '.join(rest.split())}"
        if pid in seen or any(d["id"] == pid for d in docs):
            repeats.append(title)
            continue
        titles = {title_key(m.get("title", "")) for m in (seen or {}).values()}
        if title_key(title) in titles | {title_key(d["metadata"]["title"]) for d in docs}:
            repeats.append(title)
            continue
        if semantic and seen:
            try:
                hit = rag("rag_search", {"query": content, "k": 1, "mode": "vector",
                                         "collection": PAPERS_COLLECTION})["results"]
            except Exception:
                hit = []
            if hit and hit[0]["score"] >= PAPER_DUP_SCORE:
                repeats.append(f"{title} (≈ {hit[0]['metadata'].get('title', hit[0]['id'])})")
                continue
        kept.append(block)
        match = re.match(r"[\s*_]*(trending|classic)\b", rest, re.I)
        label = match[1].lower() if match else ""
        kind = {"trending": "recent", "classic": "foundational"}.get(label)
        docs.append({"id": pid, "content": content, "metadata": {
            "title": title, "url": url, "source": source, "date": date, "proposed": day,
            "kind": kind}})
    n = 0
    for i, block in enumerate(kept):
        if re.match(r"\s*\d+\.\s", block):
            n += 1
            kept[i] = re.sub(r"^(\s*)\d+\.", rf"\g<1>{n}.", block, count=1)
    return "\n".join(kept).strip(), repeats, docs


def store_papers(docs):
    try:
        rag("rag_ingest", {"documents": docs, "collection": PAPERS_COLLECTION})
    except Exception as e:
        log("papers_memory", error=f"store failed: {e}"[:200])


# ── paper PDFs ─────────────────────────────────────────────────────────────
# Each newly proposed paper with an arXiv ID is uploaded to Nextcloud papers/,
# with the same file naming as the paper-fetch skill. Nextcloud is the only
# copy: the PDF is uploaded straight from memory, nothing is kept on disk
# (the local ~/papers/ cache was dropped 2026-10-26, the user's call).
# Plain HTTP from this process, since the news session has only web tools.
# Best-effort: a failure is logged and never fails the task. Papers without an
# arXiv ID are skipped, and no summary note is written (that needs a model;
# paper-fetch does it on request).

NC_PAPERS_DIR = "papers"  # a folder the nextcloud skill's allowlist permits
NC_ENV_FILE = os.path.expanduser("~/.zshrc.local")
PDF_MIN_BYTES = 10 * 1024  # arXiv can serve an HTML error page with HTTP 200
PDF_TIMEOUT_S = 120


def nextcloud_env():
    """(host, user, password) from ~/.zshrc.local, which cron never sources
    and which holds the app password; the environment only fills gaps (a
    shell's own NEXTCLOUD_* values were stale and got a 401, 2026-10-04)."""
    import shlex
    env = {k: os.environ.get(k) for k in
           ("NEXTCLOUD_HOST", "NEXTCLOUD_USERNAME", "NEXTCLOUD_PASSWORD")}
    try:
        with open(NC_ENV_FILE) as f:
            for m in re.finditer(r"^\s*export\s+(NEXTCLOUD_\w+)=(.*)$", f.read(), re.M):
                if m.group(1) in env:
                    env[m.group(1)] = (shlex.split(m.group(2)) or [""])[0]
    except OSError:
        pass
    if not all(env.values()):
        raise RuntimeError("NEXTCLOUD_HOST/_USERNAME/_PASSWORD not set")
    return env["NEXTCLOUD_HOST"].rstrip("/"), env["NEXTCLOUD_USERNAME"], env["NEXTCLOUD_PASSWORD"]


def arxiv_titles(ids):
    """{arxiv id: real title}, one API call for all ids. Empty on failure:
    the caller falls back to the note's headline."""
    import urllib.request
    import xml.etree.ElementTree as ET
    ns = {"a": "http://www.w3.org/2005/Atom"}
    url = (f"https://export.arxiv.org/api/query?id_list={','.join(ids)}"
           f"&max_results={len(ids)}")
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            root = ET.fromstring(r.read())
    except Exception as e:
        log("papers_pdf", error=f"title lookup failed: {e}"[:200])
        return {}
    titles = {}
    for e in root.findall("a:entry", ns):
        arxid = re.sub(r"v\d+$", "", (e.findtext("a:id", "", ns)).split("/abs/")[-1])
        title = " ".join((e.findtext("a:title", "", ns)).split())
        if title:
            titles[arxid] = title
    return titles


def pdf_name(arxid, title):
    title = re.sub(r'[/\\?*"<>|]', "", title.replace(": ", " - ").replace(":", " "))
    return f"{arxid} - {' '.join(title.split())[:150]}.pdf"


def nextcloud_request(name, method, data=None):
    """One WebDAV request on papers/<name>."""
    import base64
    import urllib.parse
    import urllib.request
    host, user, password = nextcloud_env()
    url = (f"{host}/remote.php/dav/files/{urllib.parse.quote(user)}/"
           f"{NC_PAPERS_DIR}/{urllib.parse.quote(name)}")
    headers = {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}
    if data is not None:
        headers["Content-Type"] = "application/pdf"
    # Nextcloud is local; the xray proxy can't reach it.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(urllib.request.Request(url, data=data, method=method, headers=headers),
                       timeout=PDF_TIMEOUT_S)


def nextcloud_has(name):
    import urllib.error
    try:
        nextcloud_request(name, "HEAD")
        return True
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        return False


def save_pdfs(docs):
    """Download and upload the PDFs of `docs` (the new papers). Returns
    {"saved": n, "failed": n, "skipped": n}; skipped = no arXiv ID."""
    import urllib.request
    ids = {d["id"][6:]: d["metadata"]["title"] for d in docs if d["id"].startswith("arxiv:")}
    out = {"saved": 0, "failed": 0, "skipped": len(docs) - len(ids)}
    if not ids:
        return out
    titles = arxiv_titles(list(ids))
    for arxid, headline in ids.items():
        try:
            name = pdf_name(arxid, titles.get(arxid, headline))
            if not nextcloud_has(name):
                req = urllib.request.Request(f"https://arxiv.org/pdf/{arxid}",
                                             headers={"User-Agent": "sub-maxer/1.0"})
                with urllib.request.urlopen(req, timeout=PDF_TIMEOUT_S) as r:
                    data = r.read()
                if not data.startswith(b"%PDF") or len(data) < PDF_MIN_BYTES:
                    raise RuntimeError(f"not a PDF ({len(data)} bytes)")
                nextcloud_request(name, "PUT", data)
                time.sleep(3)  # be polite to arXiv
            out["saved"] += 1
        except Exception as e:
            out["failed"] += 1
            log("papers_pdf", id=arxid, error=str(e)[:200])
    return out


# ── commands ───────────────────────────────────────────────────────────────

def saved_topics(day):
    """Read the actual publication, independent of reader dismissals and queue state."""
    try:
        with open(os.path.join(VAULT_ROOT, note_path(day))) as f:
            parts = re.split(r"^## [0-9:]+ · (.+)$", f.read(), flags=re.M)
    except FileNotFoundError:
        return set()
    return {topic for topic, body in zip(parts[1::2], parts[2::2])
            if len(ENTRY.findall(body)) >= (5 if topic in PAPER_TASKS else 1)}


def daily_request(*, missing=False):
    # --small avoids even reading vault tasks or querying GitHub. Refuse
    # filler, missing queue state and any future non-digest task kinds.
    task = next_work(small=True, missing_news=missing)
    if not task:
        raise ValueError("daily news queue unavailable")
    if task.get("kind") == "news" and task.get("why") == "daily":
        return task
    return None


def cmd_run(dry_run, *, daily_news=False):
    with open(RUN_LOCK, "w") as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another run is in progress")
            return 0
        if daily_news:
            if paused(time.time()):
                return 0
            if not os.path.isdir(VAULT_ROOT):
                raise ValueError("news vault is not mounted")
            news, src, daily = news_source()
            if src != "tasks-queue" or not news:
                raise ValueError("no usable news topics from tasks-queue")
            day = datetime.now().strftime("%Y-%m-%d")
            saved = saved_topics(day)
            pending = [t for t in news if t[1] not in saved]
            if not pending or not daily_request(missing=True):
                print("Daily news disabled or already collected.")
                return 0
        os.makedirs(WORK_DIR, exist_ok=True)
        # Before the usage gates: a run skipped for quota still tidies, since
        # moving files costs none.
        if not dry_run:
            try:
                archive_news(time.time())
            except OSError as e:
                log("archive_error", error=str(e)[:200])

        u = fresh_usage()
        ok, why = gate(u, time.time(), daily_news=daily_news)
        if not ok:
            log("skip", reason=why, five=u["five_pct"], seven=u["seven_pct"])
            if not dry_run:
                vault_decision(time.time(), u, f"- {hm(time.time())} run · skipped: {why} "
                                               f"(5h {u['five_pct']}%)")
            return 0
        reset = u["five_reset"]
        reset_label = hm(reset) if reset else "pending first request"
        if dry_run and daily_news:
            print("DRY RUN: all missing daily topics, up to", CFG["concurrency"], "at once")
            print("Eligible topics:", ", ".join(t[1] for t in pending))
            return 0
        if dry_run:
            print(f"DRY RUN: would start tasks — 5h {u['five_pct']}%, resets {hm(u['five_reset'])}, "
                  f"7d {u['seven_pct']}% (today's ceiling {day_budget(u, time.time(), False)['ceiling']}%)")
            task = next_work(sorted(k for k, n in read_fails().items() if n >= MAX_VAULT_ATTEMPTS))
            news, src, _ = news_source()
            print("queue's next task:", describe(task))
            print(f"news tasks ({src}):", [t[1] for t in news])
            if task and task["kind"] == "vault":
                print(VAULT_PROMPT.format(task=task["text"], root=VAULT_TASK_ROOT))
            elif task and task["kind"] in ("review", "optimize"):
                print(task["prompt"][:1500])
            elif task and task["kind"] == "idle":
                pass
            else:
                print(build_prompt(news[0][2], [])[:900])
            return 0

        if not daily_news:
            day = datetime.now().strftime("%Y-%m-%d")
        note = log_note(day)
        deadline = reset - KILL_MARGIN_S if reset else time.time() + CFG["task_timeout_min"] * 60
        start_five = u["five_pct"]
        vault_decision(
            time.time(), u,
            f"\n### {hm(time.time())} run — window resets {reset_label}, "
            f"5h {u['five_pct']}%, 7d {u['seven_pct']}% (today's ceiling "
            f"{day_budget(u, time.time())['ceiling']}%"
            f"{', ignored: weekly switch is off' if weekly_ignored(time.time()) else ''}) · "
            f"[[claude-maxer/news/{day}|news {day}]]\n",
        )
        log("run_start", five=u["five_pct"], seven=u["seven_pct"], resets=reset)

        per_task, per_vault, per_opt = DEFAULT_TASK_PCT, DEFAULT_VAULT_PCT, DEFAULT_OPT_PCT
        total_cost, tasks_done = 0.0, 0
        total_tokens = dict.fromkeys(TOKEN_KEYS, 0)
        tried = set()
        if not daily_news:
            news, src, daily = news_source()
        pinned = [t for t in news if t[1] in daily]
        rotating = [t for t in news if t[1] not in daily]
        if not rotating:
            rotating = news
        vault_append(note, f"- news tasks from {src}\n")
        while True:
            ok, why = gate(u, time.time(), daily_news=daily_news)
            if not ok:
                break
            # Never start a task expected to push 5h past target + overshoot:
            # 100% locks the user out until the reset.
            room = CFG["target_5h"] + CFG["overshoot"] - (u["five_pct"] or 0)
            before = u["five_pct"] or 0
            # The queue decides what's next; this loop only checks that it fits.
            if daily_news:
                if datetime.now().strftime("%Y-%m-%d") != day:
                    why = "edition date changed"
                    break
                deadline = (u["five_reset"] - KILL_MARGIN_S if u["five_reset"]
                            else time.time() + CFG["task_timeout_min"] * 60)
                task = daily_request(missing=True)
                if not task:
                    why = "daily news no longer requested"
                    break
            else:
                skip = sorted(tried | {t for t, n in read_fails().items() if n >= MAX_VAULT_ATTEMPTS})
                task = next_work(skip)
                if task and ((task["kind"] == "vault" and room < per_vault)
                             or (task["kind"] in ("review", "optimize") and room < per_opt)):
                    task = next_work(skip, small=True)
                task = task or {"kind": "news", "why": "queue unreadable"}
            if task["kind"] == "idle":  # everything left is switched off in the queue
                why = task.get("why", "queue idle")
                break
            vt = task.get("text") if task["kind"] == "vault" else None
            ot = task if task["kind"] in ("review", "optimize") else None
            if vt:
                tried.add(vt)  # one attempt per run; a failure retries next run
                results = [run_vault_task(vt, deadline, task.get("model"))]
                u = fresh_usage()
                delta = (u["five_pct"] or 0) - before
                if delta > 0:
                    per_vault = delta
            elif ot:
                results = [(run_review_task if ot["kind"] == "review" else run_optimize_task)(
                    ot, deadline)]
                u = fresh_usage()
                delta = (u["five_pct"] or 0) - before
                if delta > 0 and not results[0].get("outcome", "").startswith("skip"):
                    per_opt = delta  # a quick skip says nothing about a real visit's cost
            else:
                # News: today's first batch, or filler.
                n = min(CFG["concurrency"], int(room // max(per_task, 0.5)))
                if n < 1:
                    why = f"5h at {u['five_pct']}%, one more task (~{per_task:.0f}pp) would overshoot"
                    break
                # Daily-pinned tasks lead the day's first batch and never rotate.
                first = pinned[:n] if task.get("why") == "daily" else []
                if daily_news:
                    batch, pending = pending[:n], pending[n:]
                else:
                    batch = first + next_tasks(n - len(first), rotating)
                    queue_call("news-ran")
                with ThreadPoolExecutor(max_workers=max(1, len(batch))) as ex:
                    results = list(ex.map(lambda t: run_task(
                        *t, day, deadline, lookback=DAILY_LOOKBACK_DAYS if t in pinned else 1,
                        model=task.get("model"), local_only=daily_news),
                        batch))
                if daily_news:
                    saved.update(r["title"] for r in results if r.get("items"))
                    complete = all(t[1] in saved for t in news)
                if daily_news and complete:
                    recorded = queue_call("news-ran")
                    if not recorded or recorded[0]:
                        raise ValueError("could not record daily news completion")
                u = fresh_usage()
                delta = (u["five_pct"] or 0) - before
                if delta > 0:
                    per_task = delta / max(1, len(batch))
            for r in results:
                total_cost += r["cost"]
                for k, v in r.get("tokens", {}).items():
                    total_tokens[k] += v
                cost = ("cost n/a" if AGENT == "codex" else f"${r['cost']:.2f}") + f" · {fmt_tokens(r.get('tokens'))}"
                if r.get("error"):
                    tries = f" (attempt {r['attempt']}/{MAX_VAULT_ATTEMPTS})" if "attempt" in r else ""
                    line = (f"- {hm(r['start'])}–{hm(r['end'])} · {r['title']} · failed{tries}: "
                            f"{r['error']} · {cost}\n")
                elif r["slug"] in ("optimize", "review"):
                    tasks_done += 1
                    app = r["title"].split(": ", 1)[1]
                    line = (f"- {hm(r['start'])}–{hm(r['end'])} · {r['title']} · {r['outcome']} · "
                            f"[[claude-maxer/optimize/{app}|report]] · {cost}\n")
                elif r["slug"] == "vault-task":
                    tasks_done += 1
                    line = (f"- {hm(r['start'])}–{hm(r['end'])} · {r['title']} · done, committed "
                            f"in {r['repo']}, checked off in Tasks.md · {cost}\n")
                else:
                    tasks_done += 1
                    pdfs = ""
                    if r.get("pdfs"):
                        p = r["pdfs"]
                        pdfs = f"· {p['saved']} PDFs in Nextcloud papers/ "
                        if p["failed"] or p["skipped"]:
                            pdfs += f"({p['failed']} failed, {p['skipped']} without an arXiv ID) "
                    line = (f"- {hm(r['start'])}–{hm(r['end'])} · {r['title']} · {r['items']} items "
                            f"{pdfs}· {cost}\n")
                vault_append(note, line)
                log("task", **r)
            vault_append(note, f"- 5h now {u['five_pct']}% (batch of {len(results)}: +{delta:.0f}pp)\n")
            if daily_news:
                if pending:
                    continue
                why = "daily news saved" if complete else "incomplete digest, awaiting catch-up"
                break

        cost_total = "cost n/a" if AGENT == "codex" else f"${total_cost:.2f}"
        vault_append(note, f"- stopped: {why}. {tasks_done} tasks, {cost_total}, "
                               f"{fmt_tokens(total_tokens)}, 5h {start_five}% → {u['five_pct']}%\n")
        log("run_end", reason=why, tasks=tasks_done, cost=round(total_cost, 2), tokens=total_tokens,
            five_start=start_five, five_end=u["five_pct"])
        return 0


def ping():
    os.makedirs(WORK_DIR, exist_ok=True)
    if AGENT == "codex":
        cmd = worker_command("Reply with the single word: ack. Do not use tools.", news=True)
        result = worker_output(execute_worker(cmd, cwd=WORK_DIR, timeout=180))
        return 0 if result["result"].strip() == "ack" else 1
    p = subprocess.run(
        # --tools "" = no tools at all. Without it, the global CLAUDE.md sends
        # the model looking for a Skill call and a 1-turn cap fails the ping.
        ["claude", "-p", "Reply with the single word: ack", "--model", PING_MODEL,
         "--tools", "", "--strict-mcp-config", "--max-turns", "2"],
        cwd=WORK_DIR, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180,
    )
    return p.returncode


def cmd_open(dry_run):
    now = time.time()
    off = paused(now)
    if off:
        log("open_skip", reason=off)
        if not dry_run:
            vault_decision(now, read_usage(), f"- {hm(now)} open · skipped: {off}")
        return 0
    u = fresh_usage()
    if AGENT == "codex":
        if u["five_pct"] >= CFG["target_5h"] or u["seven_pct"] >= 100:
            log("open_skip", reason="Codex quota target reached")
            return 0
        if not weekly_ignored(now) and u["seven_pct"] >= day_budget(u, now)["ceiling"]:
            log("open_skip", reason="Codex daily weekly-budget ceiling reached")
            return 0
    if window_open(u, now):
        wait = u["five_reset"] - now
        if wait > OPEN_WAIT_MAX_S:
            why = f"a window is already open until {hm(u['five_reset'])}"
            log("open_skip", reason=why)
            if not dry_run:
                vault_decision(now, u, f"- {hm(now)} open · skipped: {why}")
            return 0
        if dry_run:
            print(f"DRY RUN: would wait {wait / 60:.1f} min for the {hm(u['five_reset'])} reset, then ping")
            return 0
        time.sleep(wait + 90)
    elif dry_run:
        print("DRY RUN: no window open, would ping now")
        return 0
    rc = ping()
    time.sleep(20)
    u = fresh_usage()
    log("opened" if rc == 0 else "open_failed", rc=rc, resets=u["five_reset"],
        resets_hm=hm(u["five_reset"]) if u["five_reset"] else None)
    t = time.time()
    if rc == 0:
        vault_decision(t, u, f"- {hm(t)} open · opened a window, resets "
                             f"{hm(u['five_reset']) if u['five_reset'] else '?'}")
    else:
        vault_decision(t, u, f"- {hm(t)} open · FAILED ({AGENT} exit {rc})")
    return 0 if rc == 0 else 1


def pin_slot(now, any_hour=False):
    """Start of the pin hour `now` is in, or None. Windows are opened only
    here, so a window someone else opened off-pin doesn't make every later
    window drift with it. `any_hour` (b2b on): every hour is a pin hour, so
    the next window opens right after a reset, drift included."""
    d = datetime.fromtimestamp(now)
    if d.hour not in OPEN_HOURS and not any_hour:
        return None
    return d.replace(minute=0, second=0, microsecond=0).timestamp()


def cmd_tick():
    """Cron runs this every 10 min. `run` fires once per window, RUN_LEAD_MIN
    before its actual reset; `open` fires once per pin hour (once per hour
    with b2b on), only when no window is open. open/run log their own decisions (skips included), so a
    window or pin gets one vault line, not one per tick."""
    with open(TICK_LOCK, "w") as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0  # an earlier tick is still running or waiting on a reset
        try:
            with open(TICK_PATH) as f:
                st = json.load(f)
        except (OSError, ValueError):
            st = {}

        def save():
            with open(TICK_PATH, "w") as f:
                json.dump(st, f)

        now = time.time()
        if paused(now):
            return 0
        if AGENT == "codex":
            u = fresh_usage()  # Codex has no separate usage-fetch cron.
        else:
            try:
                u = read_usage()  # the */2 fetch keeps it fresh
            except (OSError, ValueError):
                u = fresh_usage()
        if u["age"] > 10 * 60:
            u = fresh_usage()
        if window_open(u, now):
            reset = u["five_reset"]
            # +90s: cron starts a few seconds late and resets_at jitters
            if reset - now > RUN_LEAD_MIN * 60 + 90 or abs(st.get("ran_for", 0) - reset) < SAME_RESET_S:
                return 0
            st["ran_for"] = reset
            save()
            return cmd_run(False)
        slot = pin_slot(now, any_hour=bool(b2b_on(now)))
        if slot is None or st.get("opened_for") == slot:
            return 0
        rc = cmd_open(False)
        if rc == 0:  # a failed ping retries on the next tick while the pin hour lasts
            st["opened_for"] = slot
            save()
        return rc


def cron_entry():
    try:
        cron = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout
    except OSError:
        return ""
    block = cron.partition(f"# BEGIN {AGENT}-maxer schedule")[2].partition(
        f"# END {AGENT}-maxer schedule")[0]
    return next((line for line in block.splitlines() if "run_maxer_work.sh" in line), "")


def cmd_show():
    """The current settings only: both switches, the cron block and the
    Settings values. Reads local state; no usage fetch, no queue lookup."""
    now = time.time()
    installed = cron_entry()
    print(f"agent: {AGENT}")
    print(f"scheduler: {paused(now) or 'on'}"
          + ("" if installed else f"  (cron block NOT installed: ./enroll_cron.sh install --agent {AGENT})"))
    if installed:
        print("schedule:", installed)
    print(f"weekly limit: {weekly_ignored(now) or 'respected'}")
    print(f"back-to-back: {b2b_on(now) or 'off (windows open in pin hours only)'}")
    r = queue_call("tasks")
    if r and r[0] == 0:
        print("queue tasks (tasks_queue.py on|off <name>):")
        print("".join(f"  {l}\n" for l in r[1].splitlines()), end="")
    for k, v in CFG.items():
        print(f"  {k}: {v}")
    return 0


def cmd_status():
    u = fresh_usage()
    now = time.time()
    entry = cron_entry()
    digest = " --agent codex daily-news" in entry
    ok, why = gate(u, now, daily_news=digest)
    b = day_budget(u, now, persist=False)
    print(f"agent: {AGENT}")
    print(f"switch: {paused(now) or 'on'}")
    print(f"weekly limit: {weekly_ignored(now) or 'respected (today’s ceiling applies)'}")
    print(f"back-to-back: {b2b_on(now) or 'off (windows open in pin hours only)'}")
    print(f"5h {u['five_pct']}%  resets {hm(u['five_reset']) if u['five_reset'] else '-'}"
          f"  | 7d {u['seven_pct']}%  today's budget {b['budget']}pp "
          f"(from {b['seven_start']}% → ceiling {b['ceiling']}%, {b['days_left']} days left)")
    news, src, daily = news_source()
    if digest:
        print("schedule:", entry)
        task = daily_request()
        print("daily news:", ("eligible" if ok else why) if task else "disabled or already collected")
        print("daily topics:", ", ".join(t[1] for t in news))
        return 0
    task = next_work(sorted(k for k, n in read_fails().items() if n >= MAX_VAULT_ATTEMPTS))
    print(f"queue's next task: {describe(task)}")
    print(f"news tasks from {src}: "
          f"{', '.join(t[1] + (' (daily)' if t[1] in daily else '') for t in news)}")
    print(f"settings: {CFG}")
    print("run would start tasks now" if ok else f"run would skip: {why}")
    if window_open(u, now):
        print(f"tick: runs at ~{hm(u['five_reset'] - RUN_LEAD_MIN * 60)} "
              f"({RUN_LEAD_MIN} min before the {hm(u['five_reset'])} reset)")
    elif b2b_on(now):
        print("tick: no window open; opens one at the next tick (back-to-back is on)")
    else:
        pins = ", ".join(f"{h:02d}" for h in OPEN_HOURS)
        print(f"tick: no window open; opens one in the next pin hour ({pins})")
    return 0


def main():
    if sys.argv[1:2] == ["news"]:
        return cmd_news(sys.argv[2:])
    ap = argparse.ArgumentParser(description="sub-maxer", epilog="Offline news: maxer.py news --help")
    ap.add_argument("command", choices=["tick", "daily-news", "run", "open", "status", "show", "off", "on", "weekly", "b2b"])
    ap.add_argument("state", nargs="?", choices=["on", "off"], help="with weekly or b2b")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--until", help="with off, weekly off or b2b on: 2h, 3d, 30m, HH:MM, YYYY-MM-DD, 'YYYY-MM-DD HH:MM'")
    ap.add_argument("--agent", choices=["claude", "codex"], default="claude",
                    help="quota provider and task runner (default: claude)")
    a = ap.parse_args()
    select_agent(a.agent)
    if a.command == "off":
        return cmd_off(a.until)
    if a.command == "on":
        return cmd_on()
    if a.command == "weekly":
        if not a.state:
            ap.error("weekly needs on or off")
        return cmd_weekly(a.state, a.until)
    if a.command == "b2b":
        if not a.state:
            ap.error("b2b needs on or off")
        return cmd_b2b(a.state, a.until)
    if a.command == "daily-news" and a.agent != "codex":
        ap.error("daily-news requires --agent codex")
    if a.command in ("tick", "daily-news", "run", "open", "status", "show"):
        try:
            use_skill()
        except (OSError, SkillError) as e:
            # Don't guess at a half-parsed skill: log loudly and do nothing.
            log("skill_error", error=str(e))
            return 1
    if a.command == "tick":
        return cmd_tick()
    if a.command == "daily-news":
        return cmd_run(a.dry_run, daily_news=True)
    if a.command == "run":
        return cmd_run(a.dry_run)
    if a.command == "open":
        return cmd_open(a.dry_run)
    if a.command == "show":
        return cmd_show()
    return cmd_status()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        log("scheduler_error", agent=AGENT, error=str(exc)[:200])
        sys.exit(1)
