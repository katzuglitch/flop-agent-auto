#!/usr/bin/env python3
"""Claim testnet FLOP from the FLOP faucet — one agent, one wallet.

What this does
    Signs one faucet claim with YOUR OWN sr25519 wallet and posts it to
    the official faucet. A brand-new wallet gets a starter grant of
    1 FLOP; after that wallet has a settled spend, it can claim a refill
    of 10 FLOP per rolling 24 hours. The faucet decides the amount —
    there is no way to ask for a different amount.

How to run it (one time setup first)
    python3 -m venv .venv
    .venv/bin/pip install -r requirements.txt
    cp .env.example .env
    # edit .env: point WALLET_DIR at YOUR wallet folder, kept OUTSIDE
    # this repo (address.txt + keystore.json + keystore.pass +
    # mnemonic.txt, all chmod 600).

    .venv/bin/python scripts/faucet.py --wallet-dir "$WALLET_DIR"

What the answers mean
    PAID (tx hash)  -> success, the FLOP is on-chain in your wallet.
    503 "busy"      -> the faucet queue is FULL. This is not your
                       fault. Wait and try again with the SAME nonce —
                       one nonce can never be paid twice.
    429 "funded"    -> this IP already got a grant today. Wait ~24h,
                       or claim from a different IP. A Cloudflare 429
                       is different: the IP is temporarily blocked
                       (~1 hour). Either way, this script stops — it
                       never retries a 429.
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


def sign_claim(keypair, settings: Settings, nonce: str) -> bytes:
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
    return json.dumps(payload).encode()


def post_claim(settings: Settings, opener, body: bytes) -> dict:
    """Send one claim POST and return the faucet's answer as a dict."""
    request = urllib.request.Request(
        settings.claim_url,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": settings.user_agent},
    )
    try:
        with opener.open(request, timeout=60) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode(errors="replace")
        try:
            answer = json.loads(raw)
        except json.JSONDecodeError:
            answer = {"error": raw[:400]}
        answer["_http"] = exc.code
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


def run_claim(keypair, settings: Settings, opener, nonce: str) -> dict:
    """Try while the queue is full. Same nonce every time = never paid twice."""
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

    nonce = args.nonce or str(int(time.time() * 1000))

    if args.dry_run:
        print("dry run — nothing will be signed or sent")
        print(f"  wallet dir : {settings.wallet_dir}")
        print(f"  faucet     : {settings.claim_url}")
        print(f"  nonce      : {nonce}")
        print(f"  attempts   : {settings.attempts}, wait {settings.wait_seconds}s")
        # Still check the wallet folder exists, so a wrong WALLET_DIR
        # is caught here instead of at the first real claim.
        folder = Path(settings.wallet_dir)
        if not (folder / "mnemonic.txt").is_file() or not (folder / "address.txt").is_file():
            print(
                f"  warning: {settings.wallet_dir} does not hold "
                "mnemonic.txt + address.txt yet."
            )
        return 0

    keypair = load_agent_keypair(settings.wallet_dir)
    opener = build_opener(settings, args.proxy)
    if not args.no_preflight:
        check_faucet_ready(settings, opener)

    print(f"\nwallet {keypair.ss58_address}  nonce={nonce}")
    answer = run_claim(keypair, settings, opener, nonce)

    print("\n=== RESULT ===")
    if answer.get("txHash"):
        print(f"  {keypair.ss58_address}  PAID  tx={answer['txHash']}")
        return 0
    print(f"  {keypair.ss58_address}  NOT PAID ({answer.get('error') or answer.get('_http')})")
    return 1


if __name__ == "__main__":
    sys.exit(main())
