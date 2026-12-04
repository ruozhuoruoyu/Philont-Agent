"""Watchdog: an always-on process beside the RSI run that checks every minute and stops the run or alerts the owner.

Owner 2026-12-04, after a second night lost: "you must add monitoring". The supervisor (supervisor.py) only looks
at a step after it ends, so a fault inside a step (three proposer turns killed by the model gateway in seconds,
a sandbox that crashed one task in two at start) ran unseen until morning, and nothing reached the owner. This
process runs on its own (systemd, restarted if it dies), independent of the run and of any developer session:

  check (every minute)       condition                                                       action
  host                       /dev/null not the char device, < 10 GB free                     stop the run, alert
  infra_failures             of the task runs finished in the last hour, >= 5 and >= 20 %    stop the run, alert
                             crashed at start or ended on an infrastructure error             (scores are corrupt)
  gateway                    the newest proposer log shows gateway errors for > 20 min        alert (the controller
                                                                                              backs off by itself)
  stalled                    no file under the evolver's working dirs changed for 45 min      alert
  long_step                  the current step started > 6 h ago                               alert
  run_state                  a run started, ended, or a step finished                         notify (one line)

Notifications go to alerts.log and, when ops/notify.env sets NOTIFY_WEBHOOK (and optionally NOTIFY_FORMAT), are
POSTed there. The same alert is not repeated within REPEAT_SEC.
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import urllib.request

HOME = os.environ.get("PHILONT_EVOLVE_HOME", "/root/yexz/dev/philont-evolve")
SEALED = os.environ.get("PHILONT_EVOLVE_SEALED", "/root/yexz/dev/philont-evolve-sealed")
NOTIFY_ENV = os.environ.get("PHILONT_NOTIFY_ENV", "/root/yexz/dev/ops/notify.env")
UNIT_PREFIX = ("rsi-steps", "rsi-seed")
REPEAT_SEC = 2 * 3600
STALL_SEC = 45 * 60
LONG_STEP_SEC = 6 * 3600
GATEWAY_SEC = 20 * 60
INFRA_MIN, INFRA_FRAC = 5, 0.20
GATEWAY_RE = re.compile(r"gateway error|stream ended without producing|\b(?:429|5\d\d)\b.*(?:rate|overload|gateway)", re.I)


def now() -> float:
    return time.time()


# --- facts -----------------------------------------------------------------------------------------------------

def active_units() -> list[str]:
    p = subprocess.run(["systemctl", "list-units", "--type=service", "--state=active", "--no-legend", "--plain"],
                       capture_output=True, text=True)
    return [l.split()[0] for l in p.stdout.splitlines() if l.startswith(UNIT_PREFIX)]


def host_problem() -> str:
    try:
        if not stat.S_ISCHR(os.stat("/dev/null").st_mode):
            return "/dev/null is not a character device"
    except OSError as e:
        return f"/dev/null: {e}"
    free = shutil.disk_usage(HOME).free / 1e9
    if free < 10:
        return f"only {free:.1f} GB free on the evolver's disk"
    return ""


def new_task_rows(state: dict) -> list[dict]:
    """Rows appended to any rows.jsonl since the last tick (tracked by byte offset per file), stamped with the time
    they were seen; kept in state for the last hour. Rows carry no timestamp of their own, so a file's old rows
    must never be counted again."""
    offs = state.setdefault("row_offsets", {})
    first = not offs
    seen = state.setdefault("recent_rows", [])
    for root in (os.path.join(HOME, "runs"), os.path.join(HOME, "try"), os.path.join(SEALED, "runs")):
        for f in glob.glob(os.path.join(root, "**", "rows.jsonl"), recursive=True):
            size = os.path.getsize(f)
            pos = offs.get(f, size if first else 0)
            if size < pos:
                pos = 0  # rewritten (refill dropped rows): read it again from the start
            if size > pos:
                with open(f, errors="replace") as fh:
                    fh.seek(pos)
                    for line in fh:
                        try:
                            r = json.loads(line)
                        except ValueError:
                            continue
                        seen.append({"t": now(), "bad": is_infra_failure(r), "f": f})
            offs[f] = size
    state["recent_rows"] = [r for r in seen if now() - r["t"] < 3600]
    return state["recent_rows"]


def is_infra_failure(r: dict) -> bool:
    """A task run the agent never really ran: the runner's error row, or no outcome after a few seconds (12-03: the
    sandbox stage collision gave outcome None in 5.7 s)."""
    if r.get("error") or r.get("outcome") == "error":
        return True
    return r.get("outcome") is None and (r.get("sec") or 0) < 60 and not r.get("steps")


def newest_mtime(paths: list[str]) -> float:
    best = 0.0
    for p in paths:
        for root, dirs, files in os.walk(p):
            dirs[:] = [d for d in dirs if d not in ("node_modules", ".git", ".npm")]
            for n in files:
                try:
                    best = max(best, os.path.getmtime(os.path.join(root, n)))
                except OSError:
                    pass
    return best


def current_step(steps_log: str) -> tuple[str, float] | None:
    """(label, start epoch) of the step in progress, from steps.log; None when the last step has a result."""
    if not os.path.exists(steps_log):
        return None
    last = None
    with open(steps_log, errors="replace") as f:
        for line in f:
            m = re.match(r"\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\] (step \d+) (start|:)", line)
            if m:
                last = (m.group(2), m.group(3), time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")))
    if last and last[1] == "start":
        return last[0], last[2]
    return None


def gateway_errors_since(since: float) -> int:
    dirs = sorted(glob.glob(os.path.join(HOME, "proposer", "*", "stdout.log")), key=os.path.getmtime)[-2:]
    n = 0
    for p in dirs:
        if os.path.getmtime(p) < since:
            continue
        with open(p, errors="replace") as f:
            n += sum(1 for l in f if GATEWAY_RE.search(l))
    return n


# --- actions ---------------------------------------------------------------------------------------------------

def notify(key: str, text: str, state: dict, force: bool = False) -> None:
    last = state.setdefault("sent", {}).get(key, 0)
    if not force and now() - last < REPEAT_SEC:
        return
    state["sent"][key] = now()
    line = f"[{time.strftime('%F %T')}] {text}"
    with open(os.path.join(HOME, "alerts.log"), "a") as f:
        f.write(line + "\n")
    cfg = {}
    if os.path.exists(NOTIFY_ENV):
        with open(NOTIFY_ENV) as f:
            for l in f:
                if "=" in l and not l.lstrip().startswith("#"):
                    k, v = l.strip().split("=", 1)
                    cfg[k] = v
    url = cfg.get("NOTIFY_WEBHOOK", "")
    if not url:
        return
    fmt = cfg.get("NOTIFY_FORMAT", "wecom")
    body = {"wecom": {"msgtype": "text", "text": {"content": f"philont RSI: {text}"}},
            "text": {"text": f"philont RSI: {text}"},
            "serverchan": {"title": "philont RSI", "desp": text}}.get(fmt, {"text": text})
    try:
        req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"content-type": "application/json"})
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as e:  # never die on a notification
        with open(os.path.join(HOME, "alerts.log"), "a") as f:
            f.write(f"[{time.strftime('%F %T')}] (webhook failed: {str(e)[:150]})\n")


def stop_run(why: str) -> None:
    for u in active_units():
        subprocess.run(["systemctl", "stop", u], capture_output=True)
    with open(os.path.join(HOME, "SUPERVISOR_ALERT"), "w") as f:
        f.write(json.dumps({"by": "watchdog", "why": why}) + "\n")
    with open(os.path.join(HOME, "steps.log"), "a") as f:
        f.write(f"[{time.strftime('%F %T')}] stop: watchdog: {why}\n")


# --- one tick --------------------------------------------------------------------------------------------------

def tick(state: dict) -> None:
    units = active_units()
    running = bool(units)
    steps_log = os.path.join(HOME, "steps.log")
    # run_state: report every new step result and run start/end, one line each
    size = os.path.getsize(steps_log) if os.path.exists(steps_log) else 0
    pos = state.get("log_pos", size)
    if size > pos:
        with open(steps_log, errors="replace") as f:
            f.seek(pos)
            for line in f.read().splitlines():
                m = re.search(r"(step \d+|seed): (\{.*)", line)
                if m:
                    try:
                        r = json.loads(m.group(2))
                        brief = r.get("result", "?") + (f" at {r['gate']}" if r.get("gate") else "")
                        why = r.get("why")
                        why = "; ".join(why) if isinstance(why, list) else (why or "")
                    except ValueError:
                        brief, why = "?", ""
                    notify(f"step-{line[:20]}", f"{m.group(1)}: {brief}" + (f" - {why[:160]}" if why else ""), state, force=True)
                elif "stop:" in line or " start" in line and "run" in line:
                    notify(f"run-{line[:20]}", line.split("] ", 1)[-1][:200], state, force=True)
    state["log_pos"] = size
    if state.get("was_running") and not running:
        notify("run-ended", "the RSI run is no longer running (see steps.log)", state, force=True)
    state["was_running"] = running
    if not running:
        return
    h = host_problem()
    if h:
        stop_run(h)
        notify("host", f"STOPPED the run: host fault: {h}", state)
        return
    rows = new_task_rows(state)
    n, bad = len(rows), sum(1 for r in rows if r["bad"])
    if n >= INFRA_MIN and bad >= INFRA_MIN and bad / n >= INFRA_FRAC:
        why = f"{bad} of the last {n} task runs crashed at start or on infrastructure: scores are corrupt"
        stop_run(why)
        notify("infra", f"STOPPED the run: {why}", state)
        return
    if gateway_errors_since(now() - GATEWAY_SEC) >= 3 and gateway_errors_since(now() - 2 * GATEWAY_SEC) >= 6:
        notify("gateway", "the model gateway has been failing for 20+ min; the controller is backing off and will "
                          "stop the run if it stays down", state)
    newest = newest_mtime([os.path.join(HOME, d) for d in ("proposer", "runs", "try", "children")] + [os.path.join(SEALED, "runs")])
    if newest and now() - newest > STALL_SEC:
        notify("stalled", f"nothing under the evolver's working dirs changed for {int((now() - newest) // 60)} min "
                          "while the run is active: stuck?", state)
    cur = current_step(steps_log)
    if cur and now() - cur[1] > LONG_STEP_SEC:
        notify("long-step", f"{cur[0]} has been running for {(now() - cur[1]) / 3600:.1f} h", state)


def main() -> None:
    path = os.path.join(HOME, "watchdog.state.json")
    state = json.load(open(path)) if os.path.exists(path) else {}
    once = "--once" in sys.argv
    while True:
        try:
            tick(state)
        except Exception as e:
            with open(os.path.join(HOME, "alerts.log"), "a") as f:
                f.write(f"[{time.strftime('%F %T')}] watchdog tick failed: {str(e)[:200]}\n")
        with open(path + ".tmp", "w") as f:
            json.dump(state, f)
        os.replace(path + ".tmp", path)
        if once:
            return
        time.sleep(60)


if __name__ == "__main__":
    main()
