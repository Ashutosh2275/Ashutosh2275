#!/usr/bin/env python3
"""
scripts/daily_auto_contribute.py
Automates daily GitHub portfolio contributions and real-time activity synchronization:
- Selects a daily target between 10 and 30 commits (weighted towards 20-30).
- Generates a randomized daily schedule with realistic variable intervals (10 min to 3+ hours).
- Strictly executes at most ONE deploy commit per scheduled window (no bulk bursts).
- Commits deploy events as Ashutosh Mishra <ashutoshmishra2275@gmail.com>.
- Commits live metric/SVG refreshes as github-actions[bot] so sync commits never cause off-by-one drift.
"""

import os
import sys
import json
import random
import subprocess
from datetime import datetime, timezone

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ACTIVITY_FILE = os.path.join(BASE_DIR, "assets", "daily-activity.json")
CONTRIB_JSON = os.path.join(BASE_DIR, "assets", "contributions.json")

AUTHOR_NAME = "Ashutosh Mishra"
AUTHOR_EMAIL = "ashutoshmishra2275@gmail.com"
BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "github-actions[bot]@users.noreply.github.com"

# Refresh SVG timestamp commit at least every 8 minutes if triggered frequently
TIMESTAMP_REFRESH_SECONDS = 480


def choose_daily_target():
    """
    Random target between 10 and 30, choosing the higher end (20-30) the majority of the time.
    10-14: ~4% weight | 15-19: ~8% weight | 20-24: ~32% weight | 25-30: ~56% weight.
    """
    candidates = list(range(10, 31))
    weights = [1 if c < 15 else 2 if c < 20 else 8 if c < 25 else 14 for c in candidates]
    return random.choices(candidates, weights=weights)[0]


def generate_day_schedule(target_count, date_str):
    """
    Generates target_count unique scheduled UTC timestamps distributed organically
    across the 24-hour day (1440 minutes) with variable intervals (10m up to 3h+).
    """
    slack = 1440 - (target_count * 10)
    if slack <= target_count:
        segs = [max(0, slack // target_count)] * target_count
    else:
        cuts = sorted(random.sample(range(slack), target_count - 1))
        segs = [cuts[0]] + [cuts[i] - cuts[i - 1] for i in range(1, len(cuts))] + [slack - cuts[-1]]
        random.shuffle(segs)

    gaps = [10 + s for s in segs]
    schedule = []
    curr = random.randint(2, 12)
    for g in gaps:
        curr += g
        if curr >= 1440:
            curr = 1438
        h, m = divmod(curr, 60)
        schedule.append(f"{date_str}T{h:02d}:{m:02d}:00Z")
    return sorted(list(dict.fromkeys(schedule)))


def load_json_safe(path):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"[WARN] Could not parse {path}: {e}")
    return None


def load_state():
    data = load_json_safe(ACTIVITY_FILE)
    if data:
        return data
    return {
        "date": "",
        "daily_target": 25,
        "commits_today": 0,
        "lifetime_deploys": 0,
        "scheduled_times": [],
        "history": {},
        "recent_deploys": []
    }


def save_state(state):
    os.makedirs(os.path.dirname(ACTIVITY_FILE), exist_ok=True)
    with open(ACTIVITY_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def run_git(cmd, as_bot=False):
    env = os.environ.copy()
    name, email = (BOT_NAME, BOT_EMAIL) if as_bot else (AUTHOR_NAME, AUTHOR_EMAIL)
    env["GIT_AUTHOR_NAME"] = name
    env["GIT_AUTHOR_EMAIL"] = email
    env["GIT_COMMITTER_NAME"] = name
    env["GIT_COMMITTER_EMAIL"] = email
    res = subprocess.run(cmd, cwd=BASE_DIR, env=env, capture_output=True, text=True)
    if res.returncode != 0 and "nothing to commit" not in (res.stdout + res.stderr):
        print(f"[GIT] {' '.join(cmd)} -> {res.stderr.strip() or res.stdout.strip()}")
    return res.returncode == 0


def should_commit_sync(prev_contrib, new_contrib, deployed, now):
    if deployed or prev_contrib is None or new_contrib is None:
        return True
    if prev_contrib.get("stats") != new_contrib.get("stats") or prev_contrib.get("days") != new_contrib.get("days"):
        return True
    prev_ts = prev_contrib.get("generated_at")
    if not prev_ts:
        return True
    try:
        prev_dt = datetime.fromisoformat(prev_ts.replace("Z", "+00:00"))
        if (now - prev_dt).total_seconds() >= TIMESTAMP_REFRESH_SECONDS:
            return True
    except Exception:
        return True
    return False


def main():
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    sync_only = "--sync-only" in sys.argv or (event_name == "push" and "--force-one" not in sys.argv)
    force_one = "--force-one" in sys.argv or event_name == "workflow_dispatch"

    now = datetime.now(timezone.utc)
    today_str = now.strftime("%Y-%m-%d")
    hour = now.hour

    state = load_state()
    state_updated = False

    # Rollover check for new UTC day
    if state.get("date") != today_str:
        prev_date = state.get("date")
        if prev_date:
            state.setdefault("history", {})[prev_date] = {
                "target": state.get("daily_target", 25),
                "completed": state.get("commits_today", 0)
            }
            keys = sorted(state["history"].keys())
            if len(keys) > 60:
                for old_k in keys[:-60]:
                    del state["history"][old_k]

        target = choose_daily_target()
        schedule = generate_day_schedule(target, today_str)
        state["date"] = today_str
        state["daily_target"] = len(schedule)
        state["commits_today"] = 0
        state["scheduled_times"] = schedule
        save_state(state)
        state_updated = True
        print(f"[NEW DAY] {today_str}: Selected daily target = {len(schedule)} commits spaced across 24h")
    elif not state.get("scheduled_times"):
        target = state.get("daily_target", 25)
        state["scheduled_times"] = generate_day_schedule(target, today_str)
        state["daily_target"] = len(state["scheduled_times"])
        save_state(state)
        state_updated = True

    target = state.get("daily_target", len(state.get("scheduled_times", [])))
    commits_today = state.get("commits_today", 0)
    scheduled_times = state.get("scheduled_times", [])

    deployed = False
    if sync_only:
        print(f"[SYNC-ONLY] Event='{event_name}' | Skipping deploy slot; synchronizing metrics only.")
    else:
        commit_due = False
        next_slot_time = None

        if commits_today < len(scheduled_times):
            next_slot_time = scheduled_times[commits_today]
            try:
                next_slot_dt = datetime.fromisoformat(next_slot_time.replace("Z", "+00:00"))
                if now >= next_slot_dt:
                    commit_due = True
            except Exception:
                commit_due = True
        elif commits_today < target and hour >= 23:
            commit_due = True

        if force_one and commits_today < target:
            commit_due = True

        print(f"[STATUS] {today_str} {now.strftime('%H:%M')} UTC | Commits today: {commits_today}/{target}")

        if commit_due and commits_today < target:
            commits_today += 1
            lifetime_deploys = state.get("lifetime_deploys", 0) + 1

            messages = [
                "portfolio contribution sync",
                "record automated deployment",
                "portfolio telemetry & metric refresh",
                "live activity heartbeat",
                "continuous portfolio deployment",
                "refresh daily contribution cadence",
                "automated profile update sync"
            ]
            msg_type = messages[(commits_today - 1) % len(messages)]

            entry = {
                "timestamp": now.isoformat(),
                "deploy_index": commits_today,
                "target": target,
                "lifetime_total": lifetime_deploys,
                "type": msg_type
            }

            state["commits_today"] = commits_today
            state["lifetime_deploys"] = lifetime_deploys
            state["last_deploy_time"] = entry["timestamp"]
            recent = state.setdefault("recent_deploys", [])
            recent.append(entry)
            if len(recent) > 50:
                state["recent_deploys"] = recent[-50:]

            save_state(state)

            run_git(["git", "add", "assets/daily-activity.json"], as_bot=False)
            commit_msg = f"chore(deploy): {msg_type} [#{commits_today}/{target}] [skip ci]"
            if run_git(["git", "commit", "-m", commit_msg], as_bot=False):
                deployed = True
                print(f"[DEPLOY] Successfully executed scheduled commit #{commits_today} of {target} ({msg_type})")
        else:
            if commits_today >= target:
                print(f"[STATUS] Daily quota reached ({commits_today}/{target}). Waiting for UTC rollover.")
            elif next_slot_time:
                next_slot_dt = datetime.fromisoformat(next_slot_time.replace("Z", "+00:00"))
                diff_mins = (next_slot_dt - now).total_seconds() / 60.0
                print(f"[PACING] Next commit scheduled at {next_slot_time} (in {diff_mins:.1f} mins).")

    prev_contrib = load_json_safe(CONTRIB_JSON)

    gen_script = os.path.join(BASE_DIR, "scripts", "generate_contributions.py")
    print("[INFO] Invoking generate_contributions.py to synchronize SVG and JSON...")
    res = subprocess.run([sys.executable, gen_script], cwd=BASE_DIR, capture_output=True, text=True)
    print(res.stdout)
    if res.stderr:
        print("[WARN]", res.stderr.strip())
    if res.returncode != 0:
        sys.exit(res.returncode)

    new_contrib = load_json_safe(CONTRIB_JSON)
    if should_commit_sync(prev_contrib, new_contrib, deployed or state_updated, now):
        run_git(["git", "add", "assets/github-activity.svg", "assets/contributions.json", "assets/daily-activity.json"], as_bot=True)
        run_git(["git", "commit", "-m", "chore(activity): update live contribution orbit and metrics [skip ci]"], as_bot=True)
    else:
        run_git(["git", "checkout", "--", "assets/github-activity.svg", "assets/contributions.json"], as_bot=True)
        print("[SKIP] Stats unchanged and timestamp synced within last 8 minutes; skipping redundant commit.")


if __name__ == "__main__":
    main()
