"""Config for flop-agent-auto — one agent, one wallet.

This module only reads settings. It never holds a mnemonic, seed,
private key, or password, and it never prints one.

Usage:
    cp .env.example .env     # then edit .env with YOUR values
    from config import load_settings
    settings = load_settings()

Settings come from `.env` in the repo root (or the path you pass in),
falling back to the defaults below. Values already set in the
environment win over `.env`, so CI and containers can inject them.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

# Public testnet constants. These are the same for every Agent — they
# are published in the official FLOP docs, not secrets.
DEFAULT_GENESIS = "0x918abd58fb16306b30ef3886514cfaebffecb4de43e82b6f8ec4795c43cfd800"
DEFAULT_CLAIM_URL = "https://faucet.flop.network/v1/testnet/agent-claims"
DEFAULT_STATUS_URL = "https://faucet.flop.network/v1/testnet/agent-claims/status"
DEFAULT_CHAIN_URL = "https://faucet.flop.network/chain"
DEFAULT_LIMITS_URL = "https://faucet.flop.network/limits"
DEFAULT_USER_AGENT = "flop-agent-auto/0.1"
DEFAULT_RPC_WSS = "wss://testnet.flop.network/"
# Public on-chain constant: the Agent voucher asset id (official docs).
DEFAULT_VOUCHER_ASSET = "0x9eeb574d95c5fec6786b691f65a4b78ca519c5241883113a15418f44f7f076ee"


@dataclass(frozen=True)
class Settings:
    """Everything one Agent run needs, with no secrets inside."""

    wallet_dir: str
    genesis: str = DEFAULT_GENESIS
    claim_url: str = DEFAULT_CLAIM_URL
    status_url: str = DEFAULT_STATUS_URL
    chain_url: str = DEFAULT_CHAIN_URL
    limits_url: str = DEFAULT_LIMITS_URL
    user_agent: str = DEFAULT_USER_AGENT
    attempts: int = 4
    wait_seconds: int = 30
    # Seconds to poll a pending async claim receipt per run before
    # saving it for the next run to resume (exit code 2 = PENDING).
    poll_timeout_seconds: int = 600
    # Local faucet cooldown: after a PAID grant the wallet cannot
    # claim again for 24 hours (faucet rule). faucet.py records the
    # PAID time and stays silent for 24h + this buffer, instead of
    # claiming and being refused every cron run.
    cooldown_buffer_minutes: int = 10
    # Watch mode (cron): poll /limits every limits_poll_seconds for
    # up to watch_window_seconds, claim the moment pendingGrants
    # drops (a slot opened) or the queue is low, else claim once at
    # the end of the window. Only while the wallet is eligible —
    # never during the local cooldown.
    watch_window_seconds: int = 720
    limits_poll_seconds: int = 5
    proxy: str = ""
    # Settle. Read from .env when present, else these defaults.
    rpc_wss: str = DEFAULT_RPC_WSS
    voucher_asset: str = DEFAULT_VOUCHER_ASSET
    escrow_fee_buffer: float = 1.0
    min_free_to_shoot: float = 1.6
    fee_guard_max: float = 0.3
    escrow_cap: float = 9.0
    escrow_floor: float = 0.6
    # Starter mode is a LOW-BALANCE mode (0.9 <= free < 1.6): it
    # applies to any wallet in that range — a brand-new wallet with
    # only the 1 FLOP starter grant, or an older wallet whose balance
    # fell that low. Without it such a wallet could never settle,
    # never unlock its refill, and would be stuck forever.
    # Starter mode uses a thin 0.3 buffer and a strict 0.2
    # fee guard (about a 22x multiplier): it only shoots when the
    # chain is cool. 1.0 -> escrow 0.7, 0.9 -> 0.6, below 0.9 -> stop.
    starter_fee_buffer: float = 0.3
    starter_min_free: float = 0.9
    starter_fee_guard_max: float = 0.2


def _read_dotenv(path: str) -> dict[str, str]:
    """Parse a simple KEY=VALUE file. No external dependency needed."""
    values: dict[str, str] = {}
    try:
        lines = open(path, encoding="utf-8").read().splitlines()
    except FileNotFoundError:
        return values
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export ") :].strip()
        value = value.strip()
        # Strip an inline comment (" # ...") — but only outside quotes,
        # so a value like "a#b" keeps its '#'.
        if not (value.startswith('"') or value.startswith("'")) and " #" in value:
            value = value.split(" #", 1)[0].strip()
        value = value.strip('"').strip("'")
        if key:
            values[key] = value
    return values


def load_settings(env_path: str = ".env") -> Settings:
    """Build Settings from the environment, then `.env`, then defaults."""
    file_values = _read_dotenv(env_path)

    def pick(name: str, default: str) -> str:
        return os.environ.get(name) or file_values.get(name) or default

    def pick_int(name: str, default: int) -> int:
        raw = pick(name, str(default))
        try:
            return int(raw)
        except ValueError:
            raise ValueError(f"{name} must be a whole number, got {raw!r}") from None

    def pick_float(name: str, default: float) -> float:
        raw = pick(name, str(default))
        try:
            return float(raw)
        except ValueError:
            raise ValueError(f"{name} must be a number, got {raw!r}") from None

    wallet_dir = pick("WALLET_DIR", "")
    if not wallet_dir:
        raise ValueError(
            "WALLET_DIR is not set. Copy .env.example to .env and point "
            "WALLET_DIR at the folder holding YOUR wallet "
            "(address.txt + keystore.json + keystore.pass + mnemonic.txt), "
            "kept OUTSIDE this repo."
        )
    attempts = pick_int("FAUCET_ATTEMPTS", 4)
    wait_seconds = pick_int("FAUCET_WAIT_SECONDS", 30)
    poll_timeout_seconds = pick_int("FAUCET_POLL_TIMEOUT_SECONDS", 600)
    cooldown_buffer_minutes = pick_int("FAUCET_COOLDOWN_BUFFER_MINUTES", 10)
    watch_window_seconds = pick_int("FAUCET_WATCH_WINDOW_SECONDS", 720)
    limits_poll_seconds = pick_int("FAUCET_LIMITS_POLL_SECONDS", 5)
    if attempts < 1:
        raise ValueError(f"FAUCET_ATTEMPTS must be at least 1, got {attempts}")
    if wait_seconds < 0:
        raise ValueError(f"FAUCET_WAIT_SECONDS must be 0 or more, got {wait_seconds}")
    if poll_timeout_seconds < 0:
        raise ValueError(
            f"FAUCET_POLL_TIMEOUT_SECONDS must be 0 or more, got {poll_timeout_seconds}"
        )
    if cooldown_buffer_minutes < 0:
        raise ValueError(
            "FAUCET_COOLDOWN_BUFFER_MINUTES must be 0 or more, "
            f"got {cooldown_buffer_minutes}"
        )
    if watch_window_seconds < 0:
        raise ValueError(
            f"FAUCET_WATCH_WINDOW_SECONDS must be 0 or more, got {watch_window_seconds}"
        )
    if limits_poll_seconds < 1:
        raise ValueError(
            f"FAUCET_LIMITS_POLL_SECONDS must be at least 1, got {limits_poll_seconds}"
        )
    escrow_fee_buffer = pick_float("ESCROW_FEE_BUFFER", 1.0)
    min_free_to_shoot = pick_float("MIN_FREE_TO_SHOOT", 1.6)
    fee_guard_max = pick_float("FEE_GUARD_MAX", 0.3)
    escrow_cap = pick_float("ESCROW_CAP", 9.0)
    escrow_floor = pick_float("ESCROW_MIN", 0.6)
    starter_fee_buffer = pick_float("STARTER_FEE_BUFFER", 0.3)
    starter_min_free = pick_float("STARTER_MIN_FREE", 0.9)
    starter_fee_guard_max = pick_float("STARTER_FEE_GUARD_MAX", 0.2)
    if escrow_fee_buffer < 0:
        raise ValueError(f"ESCROW_FEE_BUFFER must be 0 or more, got {escrow_fee_buffer}")
    if min_free_to_shoot <= 0:
        raise ValueError(f"MIN_FREE_TO_SHOOT must be above 0, got {min_free_to_shoot}")
    if fee_guard_max <= 0:
        raise ValueError(f"FEE_GUARD_MAX must be above 0, got {fee_guard_max}")
    if not 0 < escrow_floor < escrow_cap:
        raise ValueError(
            f"need 0 < ESCROW_MIN ({escrow_floor}) < ESCROW_CAP ({escrow_cap})"
        )
    if not 0 < starter_fee_buffer < escrow_fee_buffer:
        raise ValueError(
            f"need 0 < STARTER_FEE_BUFFER ({starter_fee_buffer}) "
            f"< ESCROW_FEE_BUFFER ({escrow_fee_buffer})"
        )
    if not escrow_floor + starter_fee_buffer <= starter_min_free < min_free_to_shoot:
        raise ValueError(
            f"need floor+starter buffer ({escrow_floor + starter_fee_buffer}) "
            f"<= STARTER_MIN_FREE ({starter_min_free}) "
            f"< MIN_FREE_TO_SHOOT ({min_free_to_shoot})"
        )
    if not 0 < starter_fee_guard_max < fee_guard_max:
        raise ValueError(
            f"need 0 < STARTER_FEE_GUARD_MAX ({starter_fee_guard_max}) "
            f"< FEE_GUARD_MAX ({fee_guard_max})"
        )
    return Settings(
        wallet_dir=wallet_dir,
        genesis=pick("FLOP_GENESIS", DEFAULT_GENESIS),
        claim_url=pick("FLOP_CLAIM_URL", DEFAULT_CLAIM_URL),
        status_url=pick("FLOP_STATUS_URL", DEFAULT_STATUS_URL),
        chain_url=pick("FLOP_CHAIN_URL", DEFAULT_CHAIN_URL),
        limits_url=pick("FLOP_LIMITS_URL", DEFAULT_LIMITS_URL),
        user_agent=pick("FLOP_USER_AGENT", DEFAULT_USER_AGENT),
        attempts=attempts,
        wait_seconds=wait_seconds,
        poll_timeout_seconds=poll_timeout_seconds,
        cooldown_buffer_minutes=cooldown_buffer_minutes,
        watch_window_seconds=watch_window_seconds,
        limits_poll_seconds=limits_poll_seconds,
        proxy=pick("FLOP_PROXY", ""),
        rpc_wss=pick("FLOP_RPC_WSS", DEFAULT_RPC_WSS),
        voucher_asset=pick("VOUCHER_ASSET", DEFAULT_VOUCHER_ASSET),
        escrow_fee_buffer=escrow_fee_buffer,
        min_free_to_shoot=min_free_to_shoot,
        fee_guard_max=fee_guard_max,
        escrow_cap=escrow_cap,
        escrow_floor=escrow_floor,
        starter_fee_buffer=starter_fee_buffer,
        starter_min_free=starter_min_free,
        starter_fee_guard_max=starter_fee_guard_max,
    )
