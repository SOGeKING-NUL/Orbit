"""Chat with the agent in this terminal: real clock, real model, the DynamoDB table in AWS.

  AWS_PROFILE=personal SARVAM_API_KEY=... uv run python -m orbit.local
"""
import logging
import queue
import threading
import time
import uuid

from . import agent, calls, clock, swiggy  # noqa: F401  swiggy adds its tools, which the live bot doesn't have yet
from .sarvam import Sarvam

UID = "owner"


def main():
    logging.basicConfig(level=logging.WARNING)
    chat, lab, files = queue.Queue(), queue.Queue(), {}  # files: gone with this window. The live bot's bucket is only for its own Lambda
    deps = agent.Deps(model=Sarvam(), send=lambda uid, t, choices=None: print(f"\n  bot> {t}{' (yes or no)' if choices else ''}\nyou> ", end="") or uuid.uuid4().hex,
                      enqueue=lambda ev: (lab if ev["type"] == "research" else chat).put(ev),
                      put=files.__setitem__, get=files.get, drop=lambda key: files.pop(key, None))

    def worker(q):
        while True:
            agent.handle(deps, q.get())

    def ticker():
        while True:
            clock.tick(deps, UID)
            calls.check_calls(deps, UID)
            time.sleep(60 - time.time() % 60)

    for target, args in ((worker, (chat,)), (worker, (lab,)), (ticker, ())):
        threading.Thread(target=target, args=args, daemon=True).start()
    print("type to chat, ctrl+c to stop")
    while True:
        chat.put({"id": uuid.uuid4().hex, "type": "message", "uid": UID, "text": input("you> ")})


if __name__ == "__main__":
    main()
