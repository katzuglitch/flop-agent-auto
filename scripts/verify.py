"""On-chain verification for flop-agent-auto.

A session counts only if the chain confirms it: the voucher balance
grew AND the channel is Closed (or the explorer says settled, with
a settle transaction). The voucher gain is NOT expected to equal
the escrow — vouchers pay min(escrow, compute x fixed price), so a
real settle can mint less than the escrow. Any increase counts;
zero increase with a closed channel means no compute was paid for.
The first pass can be too early — the explorer can lag — so a
non-confirmation waits and checks once more before the verdict is
NOT CONFIRMED, never success.
"""

from __future__ import annotations

import sys
import time

from pathlib import Path

# config.py and the sibling modules live next to this file.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import Settings  # noqa: E402
from chain import (
    ChainReadError,
    channel_has_transcript,
    newest_channel_for_agent,
    read_balances,
    read_channel_state,
    read_flopscan_channel,
)

VERIFY_WAIT_SECS = 120       # delay before the settle re-check
RPC_RETRY_WAIT_SECS = 300    # wait before retrying the SAME miner on RPC 429

# --- on-chain verification ----------------------------------------------------


def verify_settle(sub, agent: str, channel_id: str | None, escrow: float,
                  voucher_before: float | None, settings: Settings,
                  wait_secs: int = VERIFY_WAIT_SECS) -> dict:
    """Verify a settle on-chain, with one re-check after a delay.

    The first pass can be too early — the explorer can lag behind the
    chain — so a non-confirmation waits and checks once more before
    the script calls it NOT CONFIRMED.
    """
    adopted_id = channel_id
    for attempt in (1, 2):
        if attempt == 2:
            print(f"  verify: not confirmed yet — re-checking in {wait_secs}s ...")
            time.sleep(wait_secs)
        try:
            balances = read_balances(sub, agent, settings)
            voucher_after = balances["voucher"]
        except ChainReadError:
            voucher_after = None
        gain = None
        if voucher_before is not None and voucher_after is not None:
            gain = round(voucher_after - voucher_before, 5)
        # Vouchers pay min(escrow, compute x fixed price): a real
        # settle may mint less than the escrow. Any increase counts;
        # demanding gain == escrow would call real settles failures.
        gain_ok = gain is not None and gain > 0

        rpc_state = None
        transcript = False
        flopscan = {"status": None, "settle_tx": None}
        if adopted_id:
            rpc_state = read_channel_state(sub, adopted_id)
            transcript = channel_has_transcript(sub, adopted_id)
            flopscan = read_flopscan_channel(adopted_id)
        elif gain_ok:
            # No id from the watcher — look the channel up by agent.
            newest = newest_channel_for_agent(agent)
            if newest.get("status") == "settled":
                adopted_id = newest.get("channel_id")
                flopscan = read_flopscan_channel(adopted_id) if adopted_id else flopscan
                rpc_state = read_channel_state(sub, adopted_id) if adopted_id else None
        print(f"  verify (pass {attempt}): channel={rpc_state} "
              f"explorer={flopscan.get('status')} voucher "
              f"{voucher_before}->{voucher_after} (gain {gain}, escrow {escrow}) "
              f"tx={flopscan.get('settle_tx') or 'not-indexed-yet'}")

        settled = False
        if gain_ok and (rpc_state in ("Closed", "gone") or flopscan.get("status") == "settled"):
            settled = True
        elif (
            voucher_after is None
            and rpc_state in ("Closed", "gone")
            and flopscan.get("status") == "settled"
            and flopscan.get("settle_tx")
        ):
            settled = True  # voucher unreadable, but two channel proofs agree
        if settled:
            return {
                "settled": True, "reason": "",
                "settle_tx": flopscan.get("settle_tx") or "explorer-not-indexed-yet",
                "channel_id": adopted_id, "voucher_after": voucher_after,
                "gain": gain,
            }
        if attempt == 1:
            continue
        # Final verdict: explain honestly why it did not confirm.
        if not adopted_id:
            reason = "channel never opened"
        elif rpc_state == "PendingAck":
            reason = "miner never ACKed the channel"
        elif rpc_state == "Open" and not transcript:
            reason = "miner never served (channel still Open, no proof submitted)"
        elif rpc_state in ("Closed", "gone"):
            reason = "channel closed but the voucher did not increase"
        elif rpc_state == "unreadable":
            reason = "channel state could not be read"
        else:
            reason = f"channel state is {rpc_state}, no settle confirmed"
        return {
            "settled": False, "reason": reason,
            "settle_tx": flopscan.get("settle_tx"),
            "channel_id": adopted_id, "voucher_after": voucher_after,
        }


def escrow_still_locked(free_before: float, free_after: float | None,
                        escrow: float) -> bool | None:
    """Is the escrow still locked after a failed shot?

    A drop of about the escrow size means the money is still in the
    channel (a fee alone can never be that big). A small drop means
    it already came back. None = the balance could not be re-read,
    so the answer is honestly unknown.
    """
    if free_after is None:
        return None
    drop = round(free_before - free_after, 4)
    return drop >= max(0.5, escrow - 0.3)


