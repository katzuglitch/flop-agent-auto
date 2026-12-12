#!/usr/bin/env python3
"""Status check — answer "how much voucher?" / "did the faucet pay?"

Read-only, one command, nothing signed or sent. This is the ONLY
thing an AI agent needs after setup: the scripts run themselves
under cron and never report; when the user asks, run this and
relay the answer.

    .venv/bin/python scripts/status.py

Prints the wallet address, free + voucher balance from the chain,
the last faucet grant and cooldown, and the watcher's last log
line. It reads address.txt only — never the mnemonic.
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# Sibling modules live next to this file.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from chain import ChainReadError, connect_rpc, read_balances  # noqa: E402
from config import load_settings  # noqa: E402
from faucet import (  # noqa: E402
    cooldown_until,
    format_wait,
    load_last_paid,
    load_receipt,
    receipt_path,
    state_path,
)
from feeguard import shoot_plan  # noqa: E402

REPO_DIR = Path(__file__).resolve().parent.parent


def last_watch_line() -> str | None:
    try:
        lines = (REPO_DIR / "logs" / "watch.log").read_text(
            encoding="utf-8", errors="replace"
        ).strip().splitlines()
        return lines[-1] if lines else None
    except OSError:
        return None


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read-only status: balances, faucet, watcher.",
    )
    parser.add_argument("--env", default=".env", help="path to the .env file")
    args = parser.parse_args()
    try:
        settings = load_settings(args.env)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None

    folder = Path(settings.wallet_dir)
    address_file = folder / "address.txt"
    if not address_file.is_file():
        print(f"wallet: no address.txt in {settings.wallet_dir} — not set up yet")
        return 2
    address = address_file.read_text(encoding="utf-8").strip()
    print(f"wallet : {address}")

    try:
        balances = read_balances(connect_rpc(settings), address, settings)
    except (ChainReadError, SystemExit) as exc:
        print(f"balance: unreadable ({exc})")
        balances = None
    if balances is not None:
        plan = shoot_plan(balances["free"], settings)
        mode = plan["mode"] if plan else "STOP (below 0.9)"
        print(f"free   : {balances['free']} FLOP")
        print(f"voucher: {balances['voucher']}")
        print(f"mode   : {mode}")

    if load_receipt(receipt_path(settings.wallet_dir)) is not None:
        print("faucet : grant PENDING — queued, the watcher resumes it")
    last_paid = load_last_paid(state_path(settings.wallet_dir))
    if last_paid is None:
        print("faucet : no PAID grant recorded yet")
    else:
        paid_at = datetime.fromtimestamp(last_paid, timezone.utc)
        until = cooldown_until(last_paid, settings.cooldown_buffer_minutes)
        left = until - time.time()
        if left > 0:
            print(f"faucet : last grant PAID {paid_at:%Y-%m-%d %H:%M} UTC; "
                  f"next claim in {format_wait(left)}")
        else:
            print(f"faucet : last grant PAID {paid_at:%Y-%m-%d %H:%M} UTC; "
                  "cooldown over, next watcher run claims")

    if (REPO_DIR / "logs" / "STOP").exists():
        print("watcher: PAUSED (logs/STOP exists)")
    line = last_watch_line()
    print(f"watcher: {line if line else 'no runs logged yet'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
