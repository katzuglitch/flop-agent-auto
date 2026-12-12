#!/usr/bin/env python3
"""Claim testnet FLOP from the FLOP faucet — one agent, one wallet.

What this does
    Signs one faucet claim with YOUR OWN sr25519 wallet and posts it to
    the official faucet. A brand-new wallet gets a starter grant of
    1 FLOP. After that wallet has a settled inference spend, it can
    claim a refill: 2x the finalized spend since the last grant,
    minimum 10 FLOP, capped at 1000 FLOP per rolling 24 hours. The
    faucet decides the amount — there is no way to ask for a
    different amount. Every refill needs a NEW settled spend (at
    least 0.425 FLOP) since the last grant.

Async claims (the current faucet lane)
    Since 9-10 December 2026 the faucet serves agent claims through
    an async receipt lane. Synchronous claims hit a deliberately
    capacity-limited edge lane and are rejected "Claim capacity
    full" even when the faucet itself is healthy. So this script
    claims async by default:

        POST {"address", "nonce", "signature", "async": true}
          -> 202 pending + a receipt
          -> poll the status endpoint with the receipt until the
             grant is included/finalized (txHash) or failed.

    The receipt is a bearer credential: it is stored mode 600 in
    <wallet-dir>/async_receipt.json, never printed, never put in a
    URL. If the grant is still pending when the poll timeout runs
    out, the receipt stays saved and the next run resumes polling
    it BEFORE submitting anything new. Use --sync only to force the
    old synchronous behaviour.

Watch mode (--watch, what cron runs)
    Instead of claiming blindly, watch mode polls /limits every
    5 seconds for up to 12 minutes and claims the moment
    pendingGrants DROPS (a grant slot just opened) or the queue is
    already low (<= 16). If no slot opens, it claims once at the
    end of the window anyway. One claim per window; the claim
    itself still retries busy answers internally. Watch mode only
    polls while the wallet is eligible — never during the local
    cooldown, and a pending receipt is resumed instead of polling.

What the answers mean
    PAID (tx hash)  -> success, the FLOP is on-chain in your wallet.
    PENDING         -> the grant is queued; the receipt is saved and
                       the next run resumes it. Exit code 2 — this
                       is NOT a failure.
    COOLDOWN        -> this wallet already got a grant less than
                       24 hours ago, so the script stays silent
                       (no request at all) until 24h + a 10 minute
                       buffer have passed. Exit code 3 — handled,
                       not a failure. The PAID time is recorded in
                       <wallet-dir>/faucet_state.json.
    503 "busy"      -> a queue is FULL. This is not your fault. The
                       script waits the faucet's Retry-After and
                       retries with the right nonce (same nonce can
                       never be paid twice; a higher nonce is only
                       signed after a final result).
    429             -> this IP already got its grants, or the IP is
                       temporarily blocked (~1 hour). Either way,
                       this script stops — it never retries a 429.
    anything else    -> stop and read the message. Do not retry a
                       non-busy error in a loop.

Safety
    - One agent, one wallet, one IP. This script claims
      for exactly one wallet; it has no multi-wallet mode.
    - It never prints, logs, or stores your mnemonic or seed. Only
      your public wallet address appears in the output.
    - It never asks for a seed phrase, a deposit, or a payment. The
      real faucet never asks for those either.
    - It checks /limits first and refuses to sign if the faucet is
      not on flop_testnet with the expected genesis hash, unless you
      pass --no-preflight (for example when /limits itself is down).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

# config.py lives next to this file.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import Settings, load_settings  # noqa: E402

# Words that mean "the queue is full", not "you are rejected".
# NOTE: "Too Many Requests" is deliberately NOT here. A Cloudflare
# 429 means this IP is temporarily blocked — retrying it in a loop
# only makes the block longer. Only 503 / a dropped connection retry.
BUSY_MARKERS = ("Faucet busy", "Service Unavailable")

# Async status polling: start from the faucet's Retry-After, never
# poll faster than this, never sleep longer than the cap in one run.
POLL_INTERVAL_DEFAULT = 30
POLL_INTERVAL_MAX = 120
RETRY_SLEEP_MAX = 300


def load_agent_keypair(wallet_dir: str):
    """Derive the sr25519 keypair from a wallet folder, and check it.

    The folder must hold mnemonic.txt and address.txt. The derived
    address must match address.txt, otherwise we refuse to sign —
    that would mean the wrong wallet folder was pointed at.
    """
    from substrateinterface import Keypair  # lazy import, clearer error

    folder = Path(wallet_dir)
    mnemonic_path = folder / "mnemonic.txt"
    address_path = folder / "address.txt"
    if not mnemonic_path.is_file() or not address_path.is_file():
        raise SystemExit(
            f"wallet folder {wallet_dir} must hold mnemonic.txt and "
            "address.txt. See docs/setup.md."
        )
    mnemonic = mnemonic_path.read_text(encoding="utf-8").strip()
    expected_address = address_path.read_text(encoding="utf-8").strip()
    keypair = Keypair.create_from_mnemonic(mnemonic, crypto_type=1, ss58_format=42)
    if keypair.ss58_address != expected_address:
        raise SystemExit(
            "The mnemonic in this wallet folder does not derive the "
            "address in address.txt. Refusing to sign — check WALLET_DIR."
        )
    return keypair


def build_opener(settings: Settings, proxy: str):
    """A URL opener, optionally through one HTTP proxy."""
    chosen_proxy = proxy or settings.proxy
    if chosen_proxy:
        handler = urllib.request.ProxyHandler(
            {"http": f"http://{chosen_proxy}", "https": f"http://{chosen_proxy}"}
        )
        return urllib.request.build_opener(handler)
    return urllib.request.build_opener()


def check_faucet_ready(settings: Settings, opener) -> None:
    """Refuse to sign if the faucet is not on the right network."""
    request = urllib.request.Request(
        settings.limits_url, headers={"User-Agent": settings.user_agent}
    )
    try:
        with opener.open(request, timeout=25) as response:
            data = json.loads(response.read().decode())
    except Exception as exc:  # noqa: BLE001 - /limits being down is a warning
        print(f"warning: could not read /limits ({exc}); continuing anyway")
        return
    network = data.get("network")
    genesis = data.get("claimService", {}).get("genesisHash")
    status = data.get("faucet", {}).get("status")
    if network != "testnet":
        raise SystemExit(f"STOP: faucet reports network={network!r}, expected 'testnet'.")
    if genesis != settings.genesis:
        raise SystemExit("STOP: faucet genesis does not match flop_testnet.")
    print(f"faucet online: network=testnet status={status}")


def chain_async_supported(settings: Settings, opener) -> bool | None:
    """True if the faucet advertises async claims, False if it
    explicitly does not, None if /chain could not be read at all."""
    request = urllib.request.Request(
        settings.chain_url, headers={"User-Agent": settings.user_agent}
    )
    try:
        with opener.open(request, timeout=25) as response:
            data = json.loads(response.read().decode())
    except Exception as exc:  # noqa: BLE001 - unknown is an honest answer
        print(f"warning: could not read /chain ({exc}); async support unknown")
        return None
    if data.get("network") != "testnet" or data.get("genesisHash") != settings.genesis:
        print("warning: /chain network/genesis mismatch; async support unknown")
        return None
    return bool(data.get("asyncClaims"))


def sign_claim(keypair, settings: Settings, nonce: str,
               async_flag: bool = False) -> bytes:
    """Build the exact claim payload the faucet expects.

    The message format is fixed by the faucet protocol and cannot be
    changed: flop-faucet-agent/v1|<genesis>|<address>|<nonce>, signed
    with sr25519. The nonce must be sent as a string, not a number.
    """
    message = f"flop-faucet-agent/v1|{settings.genesis}|{keypair.ss58_address}|{nonce}"
    signature = "0x" + keypair.sign(message.encode()).hex()
    payload = {
        "address": keypair.ss58_address,
        "nonce": nonce,
        "signature": signature,
    }
    if async_flag:
        payload["async"] = True
    return json.dumps(payload).encode()


def _retry_after(headers) -> int | None:
    try:
        value = headers.get("Retry-After")
        if value is not None:
            return int(str(value).strip())
    except Exception:  # noqa: BLE001 - a bad header is just absent
        pass
    return None


def post_claim(settings: Settings, opener, body: bytes) -> dict:
    """Send one claim POST and return the faucet's answer as a dict."""
    request = urllib.request.Request(
        settings.claim_url,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": settings.user_agent},
    )
    try:
        with opener.open(request, timeout=60) as response:
            answer = json.loads(response.read().decode())
            answer["_http"] = response.status
            retry_after = _retry_after(response.headers)
            if retry_after is not None:
                answer["_retry_after"] = retry_after
            return answer
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode(errors="replace")
        try:
            answer = json.loads(raw)
        except json.JSONDecodeError:
            answer = {"error": raw[:400]}
        answer["_http"] = exc.code
        retry_after = _retry_after(exc.headers)
        if retry_after is not None:
            answer["_retry_after"] = retry_after
        return answer
    except Exception as exc:  # noqa: BLE001 - a dropped connection is a retryable answer
        return {"error": f"connection: {type(exc).__name__}: {exc}", "_http": 0}


def is_busy(answer: dict) -> bool:
    """True when the answer means 'try again later', not 'stop'.

    Only 503 (queue full) and a dropped connection (HTTP 0) retry.
    A 429 — faucet ip_cooldown OR Cloudflare block — never retries:
    the IP needs time, not more attempts.
    """
    if answer.get("_http") == 429:
        return False
    if answer.get("_http") in (503, 0):
        return True
    text = str(answer.get("error") or "")
    return any(marker in text for marker in BUSY_MARKERS)


def new_nonce(last_nonce: str) -> str:
    """A fresh decimal nonce, strictly higher than the last one."""
    try:
        last = int(last_nonce)
    except Exception:  # noqa: BLE001 - a bad nonce restarts from now
        last = 0
    return str(max(int(time.time() * 1000), last + 1))


# --- async receipt: saved mode 600, never printed ---------------------------


def receipt_path(wallet_dir: str) -> Path:
    """Where a pending async receipt lives, next to the wallet."""
    return Path(wallet_dir) / "async_receipt.json"


def save_receipt(path: Path, nonce: str, receipt: str) -> None:
    """Write {"nonce", "receipt"} with mode 600. Never printed."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps({"nonce": nonce, "receipt": receipt}).encode())
    finally:
        os.close(fd)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def load_receipt(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("nonce") and data.get("receipt"):
            return data
    except Exception:  # noqa: BLE001 - no readable receipt = no resume
        pass
    return None


def delete_receipt(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


# --- local cooldown: silent for 24h + buffer after a PAID grant ------------
#
# The faucet allows one grant per wallet per 24 hours. Without a
# local record, cron would claim and be refused every 15 minutes
# for a whole day. So a PAID grant records its time in
# <wallet-dir>/faucet_state.json, and later runs exit COOLDOWN
# (code 3) without sending anything, until 24 hours plus a buffer
# (default 10 minutes, FAUCET_COOLDOWN_BUFFER_MINUTES) have passed.
# A pending async receipt always wins over the cooldown: a queued
# grant is resumed and polled, never skipped.

COOLDOWN_SECONDS = 24 * 3600


def state_path(wallet_dir: str) -> Path:
    """Where the last PAID time lives, next to the wallet."""
    return Path(wallet_dir) / "faucet_state.json"


def load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - no readable state = fresh state
        return {}


def save_state(path: Path, updates: dict) -> None:
    """Merge updates into faucet_state.json, mode 600."""
    data = load_state(path)
    data.update(updates)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps(data).encode())
    finally:
        os.close(fd)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def load_last_paid(path: Path) -> float | None:
    try:
        value = float(load_state(path)["last_paid_at"])
        return value if value > 0 else None
    except Exception:  # noqa: BLE001 - no readable state = no cooldown
        return None


def save_last_paid(path: Path, epoch: float) -> None:
    save_state(path, {"last_paid_at": epoch})


def cooldown_until(last_paid: float, buffer_minutes: int) -> float:
    """Earliest epoch the next claim may be submitted."""
    return last_paid + COOLDOWN_SECONDS + buffer_minutes * 60


def format_wait(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes = rem // 60
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def poll_status(settings: Settings, opener, receipt: str,
                timeout: int, interval: int) -> dict:
    """Poll the status endpoint until the grant is final.

    Returns {"status": "included"|"finalized"|"transfer_failed"|
    "pending"|"unknown", ...}. The receipt is never logged.
    Transient transport errors just keep polling until the deadline.
    """
    if interval <= 0:
        interval = POLL_INTERVAL_DEFAULT
    interval = min(interval, POLL_INTERVAL_MAX)
    deadline = time.time() + timeout
    while True:
        request = urllib.request.Request(
            settings.status_url,
            headers={
                "User-Agent": settings.user_agent,
                "Authorization": f"Bearer {receipt}",
            },
        )
        try:
            with opener.open(request, timeout=30) as response:
                data = json.loads(response.read().decode())
                status = str(data.get("status") or "").lower()
                if status in ("included", "finalized"):
                    return {"status": status, "txHash": data.get("txHash")}
                if status == "transfer_failed":
                    return {"status": "transfer_failed"}
                if status == "pending":
                    pass  # keep polling
                else:
                    return {"status": "unknown", "detail": status or "empty"}
        except urllib.error.HTTPError as exc:
            if exc.code == 502:
                return {"status": "transfer_failed"}
            if exc.code == 404:
                return {"status": "unknown", "detail": "receipt not found"}
            # Other HTTP errors are transient: keep polling.
        except Exception:  # noqa: BLE001 - dropped connection: keep polling
            pass
        if time.time() >= deadline:
            return {"status": "pending", "timed_out": True}
        time.sleep(min(interval, max(1, int(deadline - time.time()))))


def resume_receipt(keypair, settings: Settings, opener,
                   poll_timeout: int) -> dict | None:
    """Poll a saved pending receipt BEFORE submitting anything new.

    Returns None when there is no saved receipt. A live receipt is
    never abandoned: submitting a second claim while one is queued
    could double-claim the same grant window.
    """
    path = receipt_path(settings.wallet_dir)
    saved = load_receipt(path)
    if not saved:
        return None
    nonce = saved["nonce"]
    print(f"  resuming saved receipt (nonce={nonce}) — polling status...")
    polled = poll_status(settings, opener, saved["receipt"],
                         poll_timeout, POLL_INTERVAL_DEFAULT)
    if polled.get("status") in ("included", "finalized") and polled.get("txHash"):
        delete_receipt(path)
        print(f"  resumed: PAID  tx={polled['txHash']}")
        return {"txHash": polled["txHash"]}
    if polled.get("status") == "transfer_failed":
        delete_receipt(path)
        print("  saved receipt failed — will submit a fresh claim")
        return {"transfer_failed": True, "_nonce": nonce}
    if polled.get("status") == "unknown":
        delete_receipt(path)
        print("  saved receipt unknown to faucet — will resubmit the same nonce")
        return {"resubmit_same_nonce": True, "_nonce": nonce}
    print("  resumed: PENDING — grant still queued (receipt saved)")
    return {"pending": True, "_nonce": nonce}


def run_claim_async(keypair, settings: Settings, opener, nonce: str,
                    poll_timeout: int) -> dict:
    """Async claim loop: one submit + poll cycle per attempt.

    Nonce rules (official docs): the same nonce can never be paid
    twice, so edge-busy / daily-cap / unknown answers retry the SAME
    signed request; a higher nonce is signed only after a final
    result (transfer_failed, or a full faucet queue that recorded
    the nonce as failed). A 429 never retries.
    """
    path = receipt_path(settings.wallet_dir)
    for attempt in range(1, settings.attempts + 1):
        body = sign_claim(keypair, settings, nonce, async_flag=True)
        answer = post_claim(settings, opener, body)
        if answer.get("txHash"):
            # Synchronous-style success (defensive; async normally 202s).
            print(f"  attempt {attempt}: PAID  tx={answer['txHash']}")
            return answer
        if answer.get("status") == "pending" and answer.get("receipt"):
            receipt = answer["receipt"]
            save_receipt(path, nonce, receipt)
            interval = answer.get("_retry_after") or POLL_INTERVAL_DEFAULT
            print(f"  attempt {attempt}: async pending — polling status...")
            polled = poll_status(settings, opener, receipt, poll_timeout, interval)
            if polled.get("status") in ("included", "finalized") and polled.get("txHash"):
                delete_receipt(path)
                print(f"  attempt {attempt}: PAID  tx={polled['txHash']}")
                return {"txHash": polled["txHash"]}
            if polled.get("status") == "transfer_failed":
                delete_receipt(path)
                nonce = new_nonce(nonce)
                print(f"  attempt {attempt}: transfer failed — new nonce, retrying...")
                continue
            if polled.get("status") == "unknown":
                # Server no longer recognises this receipt: drop it and
                # re-submit the SAME nonce (never paid twice).
                delete_receipt(path)
                print(f"  attempt {attempt}: status unknown — resubmitting same nonce...")
                continue
            # Still pending at timeout: keep the receipt, report
            # PENDING, let the next run resume it.
            print(f"  attempt {attempt}: PENDING — grant still queued (receipt saved)")
            return {"pending": True, "_nonce": nonce}
        reason = answer.get("reason") or ""
        error = answer.get("error") or f"HTTP {answer.get('_http')}"
        queue = answer.get("queue") or ""
        retry_after = answer.get("retryAfterSeconds") or answer.get("_retry_after") \
            or settings.wait_seconds
        try:
            retry_after = int(retry_after)
        except (TypeError, ValueError):
            retry_after = settings.wait_seconds
        print(f"  attempt {attempt}: {error}")
        if answer.get("_http") == 429:
            print("  (429 — this IP needs time, not more attempts; stopping)")
            return answer
        if reason == "faucet_busy" and queue == "busy":
            # Edge gate full before reaching the faucet: same nonce.
            if attempt < settings.attempts and retry_after <= RETRY_SLEEP_MAX:
                print(f"  edge busy, same nonce again in {retry_after}s ...")
                time.sleep(retry_after)
                continue
            if attempt < settings.attempts:
                print("  edge busy — Retry-After too long for this run, stopping")
            return answer
        if reason == "faucet_busy":
            # Full faucet queue: this nonce is recorded failed.
            if attempt < settings.attempts:
                nonce = new_nonce(nonce)
                if retry_after <= RETRY_SLEEP_MAX:
                    print(f"  faucet queue full, new nonce again in {retry_after}s ...")
                    time.sleep(retry_after)
                    continue
                print("  faucet queue full — Retry-After too long for this run, stopping")
            return answer
        if reason == "daily_cap":
            # Shared daily cap: same nonce after the wait.
            if attempt < settings.attempts and retry_after <= RETRY_SLEEP_MAX:
                print(f"  daily cap, same nonce again in {retry_after}s ...")
                time.sleep(retry_after)
                continue
            if attempt < settings.attempts:
                print("  daily cap — Retry-After too long for this run, stopping")
            return answer
        if reason in ("agent_daily_cap", "agent_spend_missing"):
            print("  (not retryable this run — see the notes at the top of this file)")
            return answer
        if is_busy(answer):
            if attempt < settings.attempts:
                print(f"  queue is full, same nonce again in {settings.wait_seconds}s ...")
                time.sleep(settings.wait_seconds)
                continue
            return answer
        print("  (this is NOT a busy queue — do not retry in a loop)")
        return answer
    # Attempts ran out on a transfer_failed retry: that receipt is
    # already deleted; report a final failure.
    return {"error": "transfer_failed — grant failed, retry next run", "_http": 502}


def run_claim(keypair, settings: Settings, opener, nonce: str) -> dict:
    """Synchronous claim (old lane, --sync only). Same nonce = never
    paid twice. Kept as an escape hatch; the async lane is default."""
    body = sign_claim(keypair, settings, nonce)
    answer: dict = {}
    for attempt in range(1, settings.attempts + 1):
        answer = post_claim(settings, opener, body)
        if answer.get("txHash"):
            print(f"  attempt {attempt}: PAID  tx={answer['txHash']}")
            return answer
        error = answer.get("error") or f"HTTP {answer.get('_http')}"
        print(f"  attempt {attempt}: {error}")
        if not is_busy(answer):
            print("  (this is NOT a busy queue — do not retry in a loop)")
            return answer
        if attempt < settings.attempts:
            reason = "connection dropped" if answer.get("_http") == 0 else "queue is full"
            print(f"  {reason}, same nonce again in {settings.wait_seconds}s ...")
            time.sleep(settings.wait_seconds)
    return answer


# --- watch mode: poll /limits, claim when a slot opens ----------------------
#
# One claim per window. Fire when pendingGrants drops below the
# previous poll (a slot just opened) or the queue is already low
# (<= LOW_QUEUE). If neither happens, fire once at the end of the
# window anyway (fallback) — a quiet queue should not mean no
# claim at all. The previous pendingGrants value is kept in
# faucet_state.json so a drop between cron runs is still caught
# on the first poll. /limits is not cached by the faucet; polling
# only happens while the wallet is eligible (never in cooldown).

LOW_QUEUE = 16


def fetch_pending_grants(settings: Settings, opener) -> int | None:
    """pendingGrants from /limits, or None if unreadable/invalid."""
    request = urllib.request.Request(
        settings.limits_url, headers={"User-Agent": settings.user_agent}
    )
    try:
        with opener.open(request, timeout=15) as response:
            data = json.loads(response.read().decode())
    except Exception:  # noqa: BLE001 - down is an honest answer
        return None
    faucet = data.get("faucet") or {}
    if data.get("network") != "testnet":
        return None
    if (data.get("claimService") or {}).get("genesisHash") != settings.genesis:
        return None
    if faucet.get("status") != "open":
        return None
    pending = faucet.get("pendingGrants")
    return pending if isinstance(pending, int) and pending >= 0 else None


def watch_for_slot(settings: Settings, opener) -> str:
    """Poll /limits until a slot opens or the window ends.

    Returns the reason the claim fires now: "slot-open ...",
    "low-queue ...", or "fallback ...". Always returns — the
    caller claims exactly once afterwards.
    """
    window = settings.watch_window_seconds
    poll = settings.limits_poll_seconds
    path = state_path(settings.wallet_dir)
    prev = load_state(path).get("last_pending")
    if not isinstance(prev, int):
        prev = None
    print(f"watch: polling /limits every {poll}s for up to {window}s "
          f"(prev pendingGrants={prev if prev is not None else '?'})")
    deadline = time.time() + window
    last_printed = None
    while True:
        pending = fetch_pending_grants(settings, opener)
        if pending is not None:
            if pending != last_printed:
                print(f"watch: pendingGrants={pending} prev={prev if prev is not None else '?'}")
                last_printed = pending
            if prev is not None and pending < prev:
                save_state(path, {"last_pending": pending})
                return f"slot-open pending {prev}->{pending}"
            if pending <= LOW_QUEUE:
                save_state(path, {"last_pending": pending})
                return f"low-queue pending {pending}"
            prev = pending
            save_state(path, {"last_pending": pending})
        remaining = deadline - time.time()
        if remaining <= 0:
            return "fallback end-of-window"
        time.sleep(min(poll, remaining))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Claim testnet FLOP from the faucet — one agent, one wallet.",
    )
    parser.add_argument(
        "--wallet-dir",
        help="folder holding YOUR wallet (mnemonic.txt + address.txt). "
        "Defaults to WALLET_DIR from .env.",
    )
    parser.add_argument("--nonce", help="decimal nonce; reuse the same one to retry safely")
    parser.add_argument("--attempts", type=int, help="tries while busy (default: from .env, else 4)")
    parser.add_argument("--wait", type=int, help="seconds between tries (default: from .env, else 30)")
    parser.add_argument(
        "--poll-timeout", type=int,
        help="seconds to poll a pending async receipt per run "
        "(default: from .env, else 600)",
    )
    parser.add_argument(
        "--sync", action="store_true",
        help="force the old synchronous claim (no async receipt lane)",
    )
    parser.add_argument(
        "--watch", action="store_true",
        help="poll /limits and claim when a slot opens "
        "(what cron runs; window/poll from .env)",
    )
    parser.add_argument(
        "--ignore-cooldown", action="store_true",
        help="claim even inside the local 24h cooldown (manual testing)",
    )
    parser.add_argument("--proxy", default="", help="HTTP proxy host:port, for per-IP 429 limits")
    parser.add_argument("--no-preflight", action="store_true", help="skip the /limits check")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show what would be claimed, without signing or sending anything",
    )
    parser.add_argument("--env", default=".env", help="path to the .env file (default: .env)")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        settings = load_settings(args.env)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    if args.wallet_dir:
        settings = Settings(**{**settings.__dict__, "wallet_dir": args.wallet_dir})
    if args.attempts is not None:
        if args.attempts < 1:
            raise SystemExit("--attempts must be at least 1.")
        settings = Settings(**{**settings.__dict__, "attempts": args.attempts})
    if args.wait is not None:
        if args.wait < 0:
            raise SystemExit("--wait must be 0 or more seconds.")
        settings = Settings(**{**settings.__dict__, "wait_seconds": args.wait})
    poll_timeout = settings.poll_timeout_seconds
    if args.poll_timeout is not None:
        if args.poll_timeout < 0:
            raise SystemExit("--poll-timeout must be 0 or more seconds.")
        poll_timeout = args.poll_timeout

    nonce = args.nonce or str(int(time.time() * 1000))

    if args.dry_run:
        print("dry run — nothing will be signed or sent")
        print(f"  wallet dir : {settings.wallet_dir}")
        print(f"  faucet     : {settings.claim_url}")
        print(f"  lane       : {'sync (old)' if args.sync else 'async (receipt + status poll)'}")
        if args.watch:
            print(f"  watch      : poll /limits every "
                  f"{settings.limits_poll_seconds}s for up to "
                  f"{settings.watch_window_seconds}s, claim on slot-open")
        print(f"  nonce      : {nonce}")
        print(f"  attempts   : {settings.attempts}, wait {settings.wait_seconds}s, "
              f"poll timeout {poll_timeout}s")
        last_paid = load_last_paid(state_path(settings.wallet_dir))
        if last_paid is None:
            print("  cooldown   : no PAID grant recorded — a claim would run")
        else:
            until = cooldown_until(last_paid, settings.cooldown_buffer_minutes)
            left = until - time.time()
            if left > 0:
                print(f"  cooldown   : PAID recorded; silent for another "
                      f"{format_wait(left)} (24h + "
                      f"{settings.cooldown_buffer_minutes}m buffer)")
            else:
                print("  cooldown   : over — a claim would run")
        # Still check the wallet folder exists, so a wrong WALLET_DIR
        # is caught here instead of at the first real claim.
        folder = Path(settings.wallet_dir)
        if not (folder / "mnemonic.txt").is_file() or not (folder / "address.txt").is_file():
            print(
                f"  warning: {settings.wallet_dir} does not hold "
                "mnemonic.txt + address.txt yet."
            )
        return 0

    # Local cooldown: after a PAID grant, stay silent for 24h plus
    # the buffer — no request at all. A pending async receipt wins:
    # a queued grant is resumed below, never skipped.
    if not args.ignore_cooldown and load_receipt(
        receipt_path(settings.wallet_dir)
    ) is None:
        last_paid = load_last_paid(state_path(settings.wallet_dir))
        if last_paid is not None:
            until = cooldown_until(last_paid, settings.cooldown_buffer_minutes)
            left = until - time.time()
            if left > 0:
                print(
                    f"COOLDOWN last grant paid "
                    f"{format_wait(time.time() - last_paid)} ago; "
                    f"next claim in {format_wait(left)} "
                    f"(24h + {settings.cooldown_buffer_minutes}m buffer)"
                )
                return 3

    keypair = load_agent_keypair(settings.wallet_dir)
    opener = build_opener(settings, args.proxy)
    if not args.no_preflight:
        check_faucet_ready(settings, opener)

    # Async is the default lane. If /chain says it is not supported,
    # fall back to sync with a warning instead of failing blind.
    use_async = not args.sync
    if use_async and chain_async_supported(settings, opener) is False:
        print("warning: faucet does not advertise async claims; "
              "falling back to the synchronous lane")
        use_async = False

    print(f"\nwallet {keypair.ss58_address}  nonce={nonce}")
    if args.watch and load_receipt(receipt_path(settings.wallet_dir)) is None:
        reason = watch_for_slot(settings, opener)
        print(f"watch: claiming now ({reason})")
    answer: dict = {}
    if use_async:
        resumed = resume_receipt(keypair, settings, opener, poll_timeout)
        if resumed is not None:
            if resumed.get("txHash") or resumed.get("pending"):
                answer = resumed
            elif resumed.get("transfer_failed") and not args.nonce:
                nonce = new_nonce(resumed["_nonce"])
            elif resumed.get("resubmit_same_nonce") and not args.nonce:
                nonce = resumed["_nonce"]
        if not answer:
            answer = run_claim_async(keypair, settings, opener, nonce, poll_timeout)
    else:
        answer = run_claim(keypair, settings, opener, nonce)

    print("\n=== RESULT ===")
    if answer.get("txHash"):
        print(f"  {keypair.ss58_address}  PAID  tx={answer['txHash']}")
        # Start the local 24h + buffer cooldown from this grant.
        save_last_paid(state_path(settings.wallet_dir), time.time())
        return 0
    if answer.get("pending"):
        print(f"  {keypair.ss58_address}  PENDING (grant queued; "
              "the next run resumes the saved receipt)")
        return 2
    print(f"  {keypair.ss58_address}  NOT PAID ({answer.get('error') or answer.get('_http')})")
    return 1


if __name__ == "__main__":
    sys.exit(main())
