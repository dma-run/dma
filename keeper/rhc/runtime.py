"""Common options for observation, official RPC submission and loopback fork tests."""
import argparse
from contextlib import contextmanager, ExitStack
import json
from pathlib import Path
import sys
import threading
import time

from .deployment import Deployment
from .journal import Journal, Sender, exclusive, signer_from_fd
from .rpc import Failure, PUBLIC, Rpc, require
from .storage import locked

_output = threading.Lock()


def emit(event, **fields):
    line = json.dumps({"atMs": time.time_ns() // 1_000_000, "event": event, **fields},
                      separators=(",", ":"), allow_nan=False)
    with _output:
        print(line, flush=True)


def arguments(role):
    p = argparse.ArgumentParser(prog=role)
    p.add_argument("--deployment", type=Path, required=True)
    p.add_argument("--state", type=Path, required=True)
    p.add_argument("--rpc", default=PUBLIC)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--send", action="store_true")
    mode.add_argument("--submit-to-fork", action="store_true")
    p.add_argument("--wallet", type=Path)
    p.add_argument("--pass-fd", type=int)
    p.add_argument("--daily-wei", type=int)
    if role == "relay":
        p.add_argument("--daily-announcements", type=int)
    return p


@contextmanager
def session(args, role, report):
    with ExitStack() as stack:
        stack.enter_context(locked(args.state))
        d = Deployment.load(args.deployment)
        rpc = Rpc(args.rpc)
        stack.callback(rpc.close)
        sender = None
        if args.send or args.submit_to_fork:
            require(args.submit_to_fork == (d.data["fork"] is not None), "submission_disabled")
            require(args.wallet and args.pass_fd is not None and args.pass_fd >= 0 and
                    args.daily_wei and args.daily_wei > 0 and
                    (role != "relay" or args.daily_announcements and args.daily_announcements > 0),
                    "explicit_settings_required")
            d.verify(rpc, send=True)
            signer = signer_from_fd(args.wallet, args.pass_fd)
            stack.enter_context(exclusive(signer.address))
            j = Journal(args.state, d, role, signer, limit=args.daily_wei,
                        announcements=getattr(args, "daily_announcements", 0))
            sender = Sender(rpc, d, j, signer, report=report)
        else:
            require(not args.wallet and args.pass_fd is None, "submission_disabled")
            d.verify(rpc)
        yield d, rpc, sender


def periodic(fn, period, stop, error):
    next_at = time.monotonic()
    while not stop.is_set():
        try:
            fn()
        except Exception as exc:
            error(exc.reason if isinstance(exc, Failure) else "unavailable")
        next_at += period
        now = time.monotonic()
        if now > next_at:
            next_at += (int((now - next_at) // period) + 1) * period
        stop.wait(max(0, next_at - time.monotonic()))


def cli(main):
    try:
        main()
    except Exception as exc:
        print(exc.reason if isinstance(exc, Failure) else "unavailable", file=sys.stderr)
        raise SystemExit(1) from None
