"""Single always-on job scheduler for the VPS deployment.

Replaces the old one-systemd-timer-per-job setup (nse-rebalance.timer,
nse-gap-check.timer, ...), whose OnCalendar times could only be changed by
editing unit files as root. Here every job's time and on/off switch live in
strategy_config["job_schedule"] (Admin -> Job schedule), re-read from the DB
on every tick -- an Admin save takes effect within one tick, no restart.

Run as the nse-scheduler systemd service (deploy/vps/systemd/). Each job is
launched as its own subprocess running exactly the command its old timer
ran; the scripts themselves still decide whether today is a trading day.

Firing rule, per job, every TICK_SECONDS:
  - the job is enabled and today is one of its days, AND
  - today's scheduled time falls in (last_tick, now], AND
  - it hasn't already been launched today (scheduler_state.last_run_date),
    AND no earlier instance of it is still running.
last_tick starts from the persisted heartbeat (clamped to today's
midnight), so a scheduler that was down when a job's time passed catches
it up on restart -- the old timers' Persistent=true behaviour, but limited
to TODAY and to each job's catch_up_until. Moving a time to one that has
already passed today does NOT fire it (it was never crossed while running).
"""
from __future__ import annotations

import datetime as dt
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass

import state_db

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
JOB_LOG_DIR = os.path.join(PROJECT_DIR, "cache", "job_logs")
TICK_SECONDS = 15
SCHEDULE_KEY = "job_schedule"

WEEKDAYS = (0, 1, 2, 3, 4)
MONDAY = (0,)
SATURDAY = (5,)


@dataclass(frozen=True)
class Job:
    label: str
    args: tuple[str, ...]
    default_time: str
    days: tuple[int, ...]
    earliest: str          # Admin-validation bounds for the time field
    latest: str
    why_bounds: str        # shown in Admin next to the bounds
    catch_up_until: str | None = None  # None = catch up any time today
    description: str = ""


# Order = the order Admin and the Guide list them in (chronological by default).
JOBS: dict[str, Job] = {
    "token_check": Job(
        "Kite login check", ("check_kite_token.py",), "07:00", WEEKDAYS,
        "06:15", "09:00", "after Kite's ~06:00 token reset, before market open",
        description="Pushes a login-needed alert if today's Kite session isn't valid."),
    "fundamentals": Job(
        "Weekly fundamentals refresh", ("fundamentals_agent.py",), "08:00", MONDAY,
        "00:00", "23:59", "Mondays only; any time of day",
        description="Refreshes the fundamentals cache used by the screener."),
    "intraday_engine": Job(
        "Intraday engine start", ("intraday_engine.py",), "09:10", WEEKDAYS,
        "08:00", "09:25", "must be running before its 09:30 candidate selection",
        catch_up_until="14:30",
        description="Starts the intraday engine; it runs until its own squareoff time."),
    "gap_check": Job(
        "Gap-down safety check", ("live_rebalance.py", "--gap-check"), "09:16", WEEKDAYS,
        "09:15", "10:00", "after the 09:15 open, while the gap is still fresh",
        catch_up_until="15:15",
        description="Sells any CNC holding that opened below its stop -- places REAL orders."),
    "rebalance": Job(
        "Rebalance scan", ("live_rebalance.py",), "15:10", WEEKDAYS,
        "09:15", "15:15", "worst-case run is ~13 min and must end before the 15:30 close",
        catch_up_until="15:15",
        description="The daily sell/buy/top-up decision; real orders only if auto-execute is on."),
    "exit_price_correction": Job(
        "Exit-price correction", ("live_rebalance.py", "--correct-exit-prices"), "15:31",
        WEEKDAYS, "15:30", "23:59", "after the 15:30 close, once fills are final",
        description="Replaces today's approximate exit prices with Kite's real fill prices."),
    "momentum_500": Job(
        "Portfolio update", ("momentum_paper.py", "--scheduled"), "16:05", WEEKDAYS,
        "15:45", "23:30", "after the close, once the day's final prices are out",
        description="Works out the next orders for Momentum 500, Breakout and Value and alerts your phone. Places no orders."),
    "momentum_500_orders": Job(
        "Momentum 500 orders", ("momentum_live.py", "--auto"), "09:17", WEEKDAYS,
        "09:15", "14:30", "soon after the 9:15 open, where the backtest trades",
        catch_up_until="14:45",
        description="Places the strategy's REAL orders, only if automatic orders are on in Momentum 500 > Settings. "
                    "Waits for the day's Zerodha login until 3 pm."),
    "breakout_orders": Job(
        "Breakout orders", ("momentum_live.py", "--auto", "breakout"), "09:20", WEEKDAYS,
        "09:15", "14:30", "soon after the 9:15 open, where the backtest trades",
        catch_up_until="14:45",
        description="Places Breakout's REAL orders, only if Breakout and its automatic orders are on. "
                    "Waits for the day's Zerodha login until 3 pm."),
    "value_orders": Job(
        "Value orders", ("momentum_live.py", "--auto", "value"), "09:23", WEEKDAYS,
        "09:15", "14:30", "soon after the 9:15 open, where the backtest trades",
        catch_up_until="14:45",
        description="Places Value's REAL orders, only if Value and its automatic orders are on. "
                    "Waits for the day's Zerodha login until 3 pm."),
    "momentum_500_filings": Job(
        "Momentum 500 company filings", ("momentum_paper.py", "--filings"), "10:00", SATURDAY,
        "00:00", "23:00", "Saturdays only; any time of day",
        description="Re-reads company filings from NSE when they are about a month old. Takes about 20 minutes."),
}


def default_schedule() -> dict:
    return {k: {"time": j.default_time, "enabled": True} for k, j in JOBS.items()}


def parse_hhmm(s: str) -> dt.time:
    return dt.datetime.strptime(s.strip(), "%H:%M").time()


def load_schedule(stored: dict | None = None) -> dict:
    """Stored schedule merged over the defaults, job by job -- a job added
    to JOBS later gets its default without a migration, and a stored entry
    for a job that no longer exists is dropped."""
    if stored is None:
        stored = state_db.get_strategy_value(SCHEDULE_KEY, {}) or {}
    sched = default_schedule()
    for k, v in stored.items():
        if k in sched and isinstance(v, dict):
            sched[k].update({kk: v[kk] for kk in ("time", "enabled") if kk in v})
    return sched


def validate_schedule(sched: dict) -> list[str]:
    """Returns a list of human-readable problems; empty means valid."""
    errors = []
    for k, job in JOBS.items():
        entry = sched.get(k, {})
        try:
            t = parse_hhmm(str(entry.get("time", "")))
        except ValueError:
            errors.append(f"{job.label}: '{entry.get('time')}' is not a valid HH:MM time.")
            continue
        if not (parse_hhmm(job.earliest) <= t <= parse_hhmm(job.latest)):
            errors.append(f"{job.label}: {t:%H:%M} is outside {job.earliest}-{job.latest} "
                          f"({job.why_bounds}).")
    return errors


def next_run(job_key: str, sched: dict, now: dt.datetime) -> dt.datetime | None:
    """Next calendar slot (ignores NSE holidays -- the job itself no-ops
    on one). None when the job is disabled."""
    entry, job = sched[job_key], JOBS[job_key]
    if not entry.get("enabled", True):
        return None
    t = parse_hhmm(entry["time"])
    for add in range(8):
        d = now.date() + dt.timedelta(days=add)
        cand = dt.datetime.combine(d, t)
        if d.weekday() in job.days and cand > now:
            return cand
    return None


def due_jobs(sched: dict, state: dict, last_tick: dt.datetime, now: dt.datetime,
             running: set[str]) -> list[str]:
    """Pure decision function (unit-testable): which jobs to launch now."""
    today = now.date().isoformat()
    due = []
    for k, job in JOBS.items():
        entry = sched[k]
        if not entry.get("enabled", True) or now.weekday() not in job.days:
            continue
        if k in running or (state.get(k) or {}).get("last_run_date") == today:
            continue
        try:
            slot = dt.datetime.combine(now.date(), parse_hhmm(entry["time"]))
        except ValueError:
            continue
        if not (last_tick < slot <= now):
            continue
        if job.catch_up_until and now.time() > parse_hhmm(job.catch_up_until):
            continue
        due.append(k)
    return due


def _log(msg: str) -> None:
    print(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def _notify_failure(job_key: str, code: int) -> None:
    try:
        import notify
        for dead in notify.send_webpush_all(
                state_db.get_push_subscriptions(),
                f"KK Trading — {JOBS[job_key].label} failed",
                f"Exit code {code}. See cache/job_logs/{job_key}.log on the VPS.",
                notify.DASHBOARD_URL):
            state_db.delete_push_subscription(dead)
    except Exception as e:  # best-effort, never takes the scheduler down
        _log(f"failure notification for {job_key} not sent: {e}")


def _launch(job_key: str, now: dt.datetime) -> subprocess.Popen:
    os.makedirs(JOB_LOG_DIR, exist_ok=True)
    log = open(os.path.join(JOB_LOG_DIR, f"{job_key}.log"), "a")
    log.write(f"\n===== {now:%Y-%m-%d %H:%M:%S} {JOBS[job_key].label} =====\n")
    log.flush()
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    proc = subprocess.Popen([sys.executable, *JOBS[job_key].args], cwd=PROJECT_DIR,
                            stdout=log, stderr=subprocess.STDOUT, env=env)
    log.close()  # the child holds its own handle
    state_db.scheduler_job_started(job_key, now)
    _log(f"started {job_key} (pid {proc.pid})")
    return proc


def run() -> None:
    os.chdir(PROJECT_DIR)
    stopping = False

    def _stop(*_):
        nonlocal stopping
        stopping = True
    try:
        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)
    except ValueError:
        pass  # not the main thread (tests) -- no graceful-stop hook needed

    now = dt.datetime.now()
    hb = (state_db.get_scheduler_state().get(state_db.SCHEDULER_HEARTBEAT_KEY) or {}).get("last_started_at")
    midnight = dt.datetime.combine(now.date(), dt.time.min)
    # First-ever start: no catch-up (avoids re-launching a job the old
    # timer already ran today). Otherwise resume from the last heartbeat,
    # but never further back than today's midnight.
    last_tick = max(dt.datetime.fromisoformat(hb), midnight) if hb else now
    _log(f"scheduler starting; catching up from {last_tick:%Y-%m-%d %H:%M:%S}")

    running: dict[str, subprocess.Popen] = {}
    while not stopping:
        now = dt.datetime.now()
        for k, p in list(running.items()):
            code = p.poll()
            if code is not None:
                del running[k]
                state_db.scheduler_job_finished(k, now, code)
                _log(f"{k} finished (code {code})")
                if code != 0:
                    _notify_failure(k, code)
        try:
            sched = load_schedule()
            for k in due_jobs(sched, state_db.get_scheduler_state(), last_tick, now, set(running)):
                running[k] = _launch(k, now)
            state_db.scheduler_heartbeat(now)
            last_tick = now
        except Exception as e:  # a DB hiccup must not kill the scheduler
            _log(f"tick error: {e!r}")
        time.sleep(TICK_SECONDS)
    # Children are deliberately left running (the unit uses KillMode=process):
    # restarting the scheduler mid-session must never kill a live intraday
    # engine. last_run_date stops the restarted scheduler re-launching it.
    _log(f"scheduler stopping; leaving running: {sorted(running) or 'none'}")


if __name__ == "__main__":
    run()
