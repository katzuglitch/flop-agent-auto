"""Chain reads for flop-agent-auto — RPC, Flopscan, and HTTP fetching.

One agent, one wallet. This module reads balances, channel state,
and explorer data. Its only write is channel recovery: expiring
THIS wallet's own stuck channel (expire_force_open / timeout) so a
locked escrow comes back instead of sitting there forever. It never
holds a mnemonic or seed — the caller passes the keypair in.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

from pathlib import Path

# config.py and the sibling modules live next to this file.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import Settings  # noqa: E402

# Public testnet constants. Same for every Agent — published in the
# official FLOP docs, not secrets.
GENESIS = "0x918abd58fb16306b30ef3886514cfaebffecb4de43e82b6f8ec4795c43cfd800"
GENESIS_NOPREFIX = GENESIS[2:]
FLOPSCAN_BASE = "https://testnet.flopscan.io/api"
TRACKINGPORT_URL = "https://flop.trackingport.com/api/miners"
# Extra endpoint directories (live data, no hard-coded miner addresses).
ENDPOINT_SOURCES = (
    "https://flopmesh.com/api/miners",
    "https://edge-01.f.tensormesh.app/api/miners",
)
# The feeds expect a browser user agent; this is only a fetch header.
FEED_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

class ChainReadError(Exception):
    """A chain read failed after retries."""


# --- chain reads (RPC first, Flopscan fallback for the free balance) --------


def connect_rpc(settings: Settings):
    """Open an RPC connection and refuse the wrong network."""
    from substrateinterface import SubstrateInterface

    try:
        sub = SubstrateInterface(url=settings.rpc_wss, ss58_format=42)
        genesis = sub.get_block_hash(0)
    except Exception as exc:
        raise ChainReadError(f"could not connect to RPC {settings.rpc_wss}: {exc}") from None
    if str(genesis).lower() != GENESIS.lower():
        raise SystemExit(f"STOP: RPC genesis {genesis} is not flop_testnet.")
    return sub


def _http_get(url: str, timeout: int = 30) -> tuple[str | None, str | None]:
    """GET a URL, returning (http status, body text).

    Uses curl when available: the plain stdlib fetcher truncates large
    responses from these feeds on this network (IncompleteRead at
    56 KB, every time), while curl reads them fine. Falls back to
    urllib when curl is missing OR when curl fails — a failed curl
    must never be the last word while another fetcher is available.
    (The urllib fallback can still truncate a large feed; that is why
    fetch_json retries and reports the failure instead of trusting a
    partial body.)
    """
    if shutil.which("curl"):
        try:
            proc = subprocess.run(
                ["curl", "-s", "-m", str(timeout), "-A", FEED_UA,
                 "-w", "\n%{http_code}", url],
                capture_output=True, text=True, timeout=timeout + 15,
            )
            body, _, code = proc.stdout.rpartition("\n")
            if proc.returncode == 0 and code.strip():
                return code.strip(), body
            print(f"  warning: curl GET {url[:60]}... failed "
                  f"(rc={proc.returncode}), trying urllib ...", file=sys.stderr)
        except Exception as exc:
            print(f"  warning: curl GET {url[:60]}... raised {exc}, "
                  "trying urllib ...", file=sys.stderr)
    try:
        request = urllib.request.Request(url, headers={"User-Agent": FEED_UA})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return str(response.status), response.read().decode(errors="replace")
    except urllib.error.HTTPError as exc:
        return str(exc.code), exc.read().decode(errors="replace")
    except Exception:
        return None, None


def _http_post_json(url: str, payload: dict, timeout: int = 15):
    """POST a JSON body, returning the parsed JSON answer or None.

    curl first, urllib second — same rule as _http_get: a failed curl
    falls through to urllib instead of giving up. (POST answers here
    are small, so the urllib truncation problem does not apply.)
    """
    body = json.dumps(payload)
    if shutil.which("curl"):
        try:
            proc = subprocess.run(
                ["curl", "-s", "-m", str(timeout), "-A", FEED_UA,
                 "-H", "Content-Type: application/json", "-d", body, url],
                capture_output=True, text=True, timeout=timeout + 15,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                try:
                    return json.loads(proc.stdout)
                except json.JSONDecodeError:
                    print(f"  warning: curl POST {url[:60]}... returned "
                          "bad JSON, trying urllib ...", file=sys.stderr)
            else:
                print(f"  warning: curl POST {url[:60]}... failed "
                      f"(rc={proc.returncode}), trying urllib ...", file=sys.stderr)
        except Exception as exc:
            print(f"  warning: curl POST {url[:60]}... raised {exc}, "
                  "trying urllib ...", file=sys.stderr)
    try:
        request = urllib.request.Request(
            url, data=body.encode(),
            headers={"Content-Type": "application/json", "User-Agent": FEED_UA},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except Exception:
        return None


def fetch_json(url: str, tries: int = 3, timeout: int = 30):
    """GET a JSON URL with retries. Returns a dict/list, or None."""
    last_error: str | None = None
    for attempt in range(1, tries + 1):
        code, body = _http_get(url, timeout=timeout)
        if code == "200" and body and body.strip():
            try:
                return json.loads(body)
            except json.JSONDecodeError as exc:
                last_error = f"bad JSON: {exc}"
        else:
            last_error = f"HTTP {code}"
        if attempt < tries:
            time.sleep(5)
    print(f"  warning: GET {url[:80]}... failed: {last_error}", file=sys.stderr)
    return None


def read_balances(sub, address: str, settings: Settings) -> dict:
    """Free FLOP + voucher balance for one address.

    RPC first (the chain itself). If RPC fails after retries, fall
    back to Flopscan for the free balance only — Flopscan cannot read
    vouchers, so voucher comes back as None (unknown, never 0: a
    voucher balance only ever goes up, so a 0 from a broken read
    must never overwrite a real one).
    """
    for attempt in range(1, 4):
        try:
            account = sub.query("System", "Account", [address])
            free = int(account.value["data"]["free"]) / 1e18
            voucher_entry = sub.query("Assets", "Account", [settings.voucher_asset, address])
            voucher = (
                int(voucher_entry.value["balance"]) / 1e18 if voucher_entry.value else 0.0
            )
            return {"free": round(free, 5), "voucher": round(voucher, 5),
                    "source": "rpc", "voucher_stale": False}
        except Exception as exc:  # noqa: BLE001 - retry, then fall back
            if attempt < 3:
                time.sleep(5)
            else:
                print(f"  warning: RPC balance read failed: {exc}", file=sys.stderr)
    data = fetch_json(f"{FLOPSCAN_BASE}/accounts/{address}", tries=2)
    if isinstance(data, dict) and "balance" in data:
        return {"free": round(int(data["balance"]) / 1e18, 5), "voucher": None,
                "source": "flopscan-fallback", "voucher_stale": True}
    raise ChainReadError("RPC and Flopscan both failed to read the balance.")


def read_channel_state(sub, channel_id: str) -> str:
    """On-chain state of one channel: Open, PendingAck, Closed, or gone."""
    try:
        channel = sub.query("ComputeChannel", "Channels", [channel_id])
    except Exception:
        return "unreadable"
    if channel.value is None:
        return "gone"
    state = channel.value.get("state")
    if isinstance(state, dict):
        return next(iter(state))
    return str(state)


def channel_has_transcript(sub, channel_id: str) -> bool:
    """True if the miner already submitted proof for this channel."""
    try:
        channel = sub.query("ComputeChannel", "Channels", [channel_id])
    except Exception:
        return False
    return bool(channel.value and channel.value.get("transcript_ref"))


def read_flopscan_channel(channel_id: str) -> dict:
    """One channel from the explorer: status, settle_tx, escrow."""
    data = fetch_json(f"{FLOPSCAN_BASE}/compute-channels/{channel_id}", tries=3)
    if not isinstance(data, dict):
        return {"status": None, "settle_tx": None, "escrow": None}
    channel = data.get("data") or data
    settlement = channel.get("settlement") or {}
    return {
        "status": channel.get("status"),
        "settle_tx": settlement.get("extrinsicHash") or channel.get("settle_tx"),
        "escrow": round(int(channel["escrow"]) / 1e18, 5) if channel.get("escrow") else None,
        "settled_block": settlement.get("blockNumber") or channel.get("closedBlock"),
    }


def newest_channel_for_agent(agent: str) -> dict:
    """The agent's newest channel from the explorer ({} if none)."""
    data = fetch_json(
        f"{FLOPSCAN_BASE}/compute-channels/?agent={agent}&limit=1", tries=2
    )
    rows = (data or {}).get("data") or [] if isinstance(data, dict) else []
    if not rows:
        return {}
    row = rows[0]
    return {
        "channel_id": row.get("channelId"),
        "status": row.get("status"),
        "miner": row.get("miner"),
        "escrow": round(int(row.get("escrow") or 0) / 1e18, 5),
    }


# --- stuck-channel recovery (the one write in this module) ------------------
#
# A force-open the miner never ACKs leaves the escrow locked in a
# PendingAck channel until its ack_deadline passes; an Open channel
# the miner never serves locks it until opened_at + max_duration.
# After the deadline the AGENT can recover the escrow on-chain:
# expire_force_open (PendingAck) or timeout (Open). Before the
# deadline neither call is accepted, so recovery must check the
# head block first and never guess.

RECOVER_FEE_GUARD = 0.12  # FLOP; recovery must never cost real money


def read_channel_details(sub, channel_id: str) -> dict | None:
    """Full on-chain channel record, or None if gone/unreadable.

    Returns state, agent, escrow, opened_at, ack_deadline (PendingAck
    only) and max_duration (from the channel SLA), so the caller can
    decide whether recovery is due yet.
    """
    try:
        channel = sub.query("ComputeChannel", "Channels", [channel_id])
    except Exception:  # noqa: BLE001 - unreadable is an honest answer
        return None
    if not channel.value:
        return None
    value = channel.value
    state = value.get("state")
    state_name = next(iter(state)) if isinstance(state, dict) else str(state)
    ack_deadline = None
    if isinstance(state, dict) and isinstance(state.get("PendingAck"), dict):
        ack_deadline = state["PendingAck"].get("ack_deadline")
    sla = value.get("sla") or {}
    return {
        "state": state_name,
        "agent": value.get("agent"),
        "miner": value.get("miner"),
        "escrow": round(int(value.get("escrow") or 0) / 1e18, 5),
        "opened_at": value.get("opened_at"),
        "ack_deadline": ack_deadline,
        "max_duration": sla.get("max_duration") if isinstance(sla, dict) else None,
    }


def recover_channel(sub, keypair, channel_id: str) -> dict:
    """Expire THIS wallet's stuck channel and reclaim the escrow.

    Only ever signs for the caller's own wallet, and only when the
    channel is on-chain as that wallet's agent AND its deadline has
    passed. Returns {"recovered": bool, "reason": str, ...}; a
    not-yet-due channel is reported, never forced.
    """
    details = read_channel_details(sub, channel_id)
    if details is None:
        return {"recovered": False, "reason": "channel gone or unreadable"}
    if details["agent"] != keypair.ss58_address:
        return {"recovered": False,
                "reason": "channel belongs to a different agent — not ours to recover"}
    state = details["state"]
    if state == "PendingAck":
        call_name = "expire_force_open"
        deadline = details["ack_deadline"]
        if deadline is None and details["opened_at"] is not None:
            deadline = int(details["opened_at"]) + 600
    elif state == "Open":
        call_name = "timeout"
        if details["opened_at"] is not None and details["max_duration"] is not None:
            deadline = int(details["opened_at"]) + int(details["max_duration"])
        else:
            deadline = None
    else:
        return {"recovered": False,
                "reason": f"channel state is {state} (terminal), nothing to recover"}
    if deadline is None:
        return {"recovered": False,
                "reason": "channel deadline could not be read — not guessing"}
    try:
        head = sub.get_block_number(sub.get_chain_head())
    except Exception as exc:  # noqa: BLE001 - no head, no recovery decision
        return {"recovered": False, "reason": f"head block unreadable ({exc})"}
    if head <= int(deadline):
        return {"recovered": False, "reason": "not-yet",
                "deadline": int(deadline), "head": head, "state": state}
    # Fee guard first: recovery refunds the escrow, it must never
    # cost a meaningful slice of it.
    try:
        call = sub.compose_call(
            call_module="ComputeChannel",
            call_function=call_name,
            call_params={"channel_id": channel_id},
        )
        info = sub.get_payment_info(call=call, keypair=keypair)
        fee = info["partialFee"] / 1e18
        account = sub.query("System", "Account", [keypair.ss58_address])
        free = int(account.value["data"]["free"]) / 1e18
    except Exception as exc:  # noqa: BLE001 - fail closed, report honestly
        return {"recovered": False, "reason": f"recovery fee unreadable ({exc})"}
    if fee > RECOVER_FEE_GUARD or free < fee + 0.01:
        return {"recovered": False,
                "reason": f"recovery fee {fee:.6f} FLOP over guard "
                          f"{RECOVER_FEE_GUARD} or balance too low (free {free:.5f})"}
    try:
        extrinsic = sub.create_signed_extrinsic(call=call, keypair=keypair)
        receipt = sub.submit_extrinsic(
            extrinsic, wait_for_inclusion=True, wait_for_finalization=True
        )
    except Exception as exc:  # noqa: BLE001 - submission outcome reported as-is
        return {"recovered": False, "reason": f"{call_name} submission failed ({exc})"}
    return {
        "recovered": bool(receipt.is_success),
        "reason": "" if receipt.is_success else str(receipt.error_message),
        "call": call_name,
        "tx": receipt.extrinsic_hash,
        "fee": round(receipt.total_fee_amount / 1e18, 6),
        "escrow": details["escrow"],
    }

