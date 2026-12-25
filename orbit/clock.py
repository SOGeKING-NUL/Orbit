"""Runs once a minute. Hands out due wakes, rescues stuck ones, retries undelivered messages."""
import logging
import os
import urllib.request
from datetime import timedelta

from . import agent, store

log = logging.getLogger("orbit")
STUCK = timedelta(minutes=12)   # longer than the Lambda limit (10 min), so the turn has crashed
HEARTBEAT = os.environ.get("HEARTBEAT_URL")  # healthchecks.io: alerts if the clock stops


def tick(deps, only=None):
    """only: one person's jobs and messages, for a local chat on the live table: it must not take the live bot's reminders."""
    now = deps.now()
    for job in store.due_jobs(now):
        if only and job["uid"] != only:
            continue
        retry = job.get("claimed_wake") == job["wake_at"]
        if retry and store.parse(job["claimed_at"][:19] + "Z") > now - STUCK:
            continue  # being handled
        if retry and job.get("attempts", 0) >= 2:
            try:  # third crash on the same wake: keep the promise without the model
                agent.fallback(deps, job, now, f"rescue#{job['id']}#{job['wake_at']}")
            except store.Duplicate:
                pass
            continue
        stamp = store.claim_wake(job, now, retry=retry)
        if stamp:
            deps.enqueue({"id": f"wake#{job['id']}#{job['wake_at']}#{stamp}", "type": "wake",
                          "uid": job["uid"], "job_id": job["id"], "wake_at": job["wake_at"]})
    for msg in store.pending_outbox(now - timedelta(minutes=1)):
        if not only or msg["uid"] == only:
            agent.deliver(deps, msg)
    if HEARTBEAT:
        try:
            urllib.request.urlopen(HEARTBEAT, timeout=5)
        except Exception:
            log.warning("heartbeat failed")
