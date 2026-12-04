"""Escrow math and the fee guard for flop-agent-auto.

shoot_plan() is the single place that picks the mode: normal
(balance >= 1.6, buffer 1.0, fee guard 0.3) or starter
(0.9 <= balance < 1.6, buffer 0.3, fee guard 0.2). The fee guard
estimates the exact force_open fee with paymentInfo (read-only) and
aborts before anything is sent when the fee is over the guard or
cannot be measured.
"""

from __future__ import annotations

import os
import random
import sys

from pathlib import Path

# config.py and the sibling modules live next to this file.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import Settings  # noqa: E402
from channel import MAX_DURATION_SECS


class FeeEstimateError(Exception):
    """The force_open fee could not be estimated (fail closed)."""


# --- pure helpers: escrow math and the fee guard (easy to unit-test) -------


def shoot_plan(free: float, settings: Settings) -> dict | None:
    """Which mode a free balance shoots in, or None if it cannot shoot.

    Two modes, one rule each — this is the single place that decides:
    - normal:  free >= 1.6, buffer 1.0, fee guard 0.3 (~38x).
    - starter: 0.9 <= free < 1.6, buffer 0.3, fee guard 0.2 (~25x).
      Starter mode is a LOW-BALANCE mode, not a new-wallet mode: it
      applies to ANY wallet holding 0.9 to under 1.6 FLOP — for
      example a brand-new wallet with only the 1 FLOP starter grant,
      or an older wallet whose balance has fallen that low. Without
      starter mode such a wallet could never settle, never unlock
      its 10 FLOP refill, and would be stuck at 1 FLOP forever.
      Starter mode only shoots when the chain is cool (fee <= 0.2) —
      when the network is congested it waits, like everyone else.
    Below 0.9 there is not enough for the 0.6 escrow floor plus even
    the thin starter buffer, so there is no shot at all.
    """
    if free >= settings.min_free_to_shoot:
        mode, buffer, guard = "normal", settings.escrow_fee_buffer, settings.fee_guard_max
    elif free >= settings.starter_min_free:
        mode, buffer, guard = (
            "starter",
            settings.starter_fee_buffer,
            settings.starter_fee_guard_max,
        )
    else:
        return None
    escrow = round(min(settings.escrow_cap, free - buffer), 2)
    if escrow < settings.escrow_floor:
        return None
    return {"mode": mode, "buffer": buffer, "guard": guard, "escrow": escrow}


def calc_escrow(free: float, settings: Settings) -> float | None:
    """Escrow for a free balance, or None if there is not enough to shoot.

    Normal: escrow = min(cap, free - 1.0), floor 0.6.
    Starter (0.9 <= free < 1.6): escrow = free - 0.3, floor 0.6.
    10.6 -> 9.0 (capped), 7.48 -> 6.48, 2.0 -> 1.0,
    1.5 -> 1.2 (starter), 1.0 -> 0.7 (starter), 0.9 -> 0.6 (starter),
    0.89 -> None.
    """
    plan = shoot_plan(free, settings)
    return plan["escrow"] if plan else None


def escrow_zone(escrow: float) -> tuple[float, float]:
    """The settled-feed window that counts as evidence for this escrow.

    Big escrows (>= 5): evidence from [escrow-1, 10.5] — a miner that
    settles 9.5 also settles 7.8 well. Small escrows: a narrow window
    [max(0.5, escrow-1), escrow+1.5] — a 9.5 settle says nothing
    about a 0.8 settle.
    """
    if escrow >= 5:
        return (round(escrow - 1, 2), 10.5)
    return (max(0.5, round(escrow - 1, 2)), round(escrow + 1.5, 2))


def fee_ok(fee: float | None, settings: Settings, guard: float | None = None) -> bool:
    """True only if the fee was measured AND is within the guard.

    An unmeasurable fee (None) is an abort, not a guess — fail closed.
    `guard` is the mode's guard (0.3 normal, 0.2 starter); it defaults
    to the normal guard when no mode was worked out.
    """
    limit = settings.fee_guard_max if guard is None else guard
    return fee is not None and fee <= limit


# --- fee guard: estimate the exact force_open fee before shooting ------------


def resolve_model_identity(sub, model_slug: str) -> dict:
    """Find the model's on-chain identity, exactly like the official SDK.

    The model must be Verified, have exactly one allowed decode
    policy, and exactly one measured root across its supported
    precisions. Anything else means the fee cannot be trusted, so
    the guard must abort.
    """
    wanted = model_slug.split("/")[-1].lower()
    found: list[dict] = []
    for key, raw in sub.query_map("ModelRegistry", "Models"):
        # query_map values are ScaleType objects — the decoded dict is
        # under .value (a plain dict has no .value, so take it as-is).
        value = raw.value if hasattr(raw, "value") else raw
        model_hash = "0x" + bytes(key).hex() if isinstance(key, (bytes, bytearray)) else str(key)
        name_bytes = value.get("model_name") or b""
        try:
            name = bytes(name_bytes).decode("utf-8", "replace")
        except Exception:
            name = str(name_bytes)
        if not (
            model_hash.lower() == model_slug.lower()
            or name.lower() == model_slug.lower()
            or name.split("/")[-1].lower() == wanted
        ):
            continue
        if str(value.get("status")) != "Verified":
            continue
        policies = sub.query("ModelRegistry", "AllowedDecodePolicies", [model_hash])
        if not policies.value or len(policies.value) != 1:
            continue
        for precision in value.get("supported_precisions") or []:
            root = sub.query("ModelRegistry", "MeasuredRoots", [model_hash, str(precision)])
            if root.value:
                found.append({
                    "model_hash": model_hash,
                    "measured_root": root.value,
                    "decode_policy_hash": policies.value[0],
                    "precision": str(precision),
                    "registry_model": name,
                })
    if len(found) != 1:
        raise FeeEstimateError(
            f"model identity for {model_slug}: {len(found)} candidates (need exactly 1)"
        )
    return found[0]


def estimate_open_fee(sub, keypair, miner: str, model: str, escrow: float,
                      settings: Settings) -> tuple[float, float | None]:
    """Estimate the force_open fee with paymentInfo (read-only).

    Builds the exact call the CLI would send (same miner, model,
    escrow, SLA) with a random agent key and nonce — the fee does not
    depend on their values — and asks the chain what it would cost,
    multiplier included. Returns (fee in FLOP, multiplier or None).
    Raises FeeEstimateError on any failure: an unmeasurable fee is an
    abort, never a guess.
    """
    identity = resolve_model_identity(sub, model)
    try:
        block_ms = int(sub.get_constant("Babe", "ExpectedBlockTime").value)
        if block_ms <= 0:
            raise ValueError("block time <= 0")
    except Exception as exc:
        raise FeeEstimateError(f"could not read block time: {exc}") from None
    max_duration_blocks = (MAX_DURATION_SECS * 1000 + block_ms - 1) // block_ms
    try:
        call = sub.compose_call(
            call_module="ComputeChannel",
            call_function="force_open",
            call_params={
                "miner": miner,
                "model_hash": identity["model_hash"],
                "measured_root": identity["measured_root"],
                "decode_policy_hash": identity["decode_policy_hash"],
                "precision": identity["precision"],
                "agent_key": "0x" + os.urandom(32).hex(),
                "sla": {"max_turns": 1, "max_duration": max_duration_blocks,
                        "reattest_every": 1},
                "escrow": int(escrow * 1e18),
                "nonce": random.getrandbits(64),
            },
        )
    except Exception as exc:
        raise FeeEstimateError(f"could not build force_open call: {exc}") from None
    try:
        info = sub.get_payment_info(call=call, keypair=keypair)
        fee = info["partialFee"] / 1e18
    except Exception as exc:
        raise FeeEstimateError(f"paymentInfo failed: {exc}") from None
    try:
        multiplier = int(sub.query("TransactionPayment", "NextFeeMultiplier").value) / 1e18
    except Exception:
        multiplier = None
    return round(fee, 6), (round(multiplier, 2) if multiplier is not None else None)

