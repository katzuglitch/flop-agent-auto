"""Live miner scan for flop-agent-auto — settled feed, directory, endpoint check.

No whitelist, no hard-coded miner names: a miner only counts if it
passes every check right now, on live data.
"""

from __future__ import annotations

import random
import sys

from pathlib import Path

# config.py and the sibling modules live next to this file.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import Settings  # noqa: E402
from chain import (
    GENESIS_NOPREFIX,
    FLOPSCAN_BASE,
    TRACKINGPORT_URL,
    ENDPOINT_SOURCES,
    _http_get,
    _http_post_json,
    fetch_json,
)
from feeguard import escrow_zone

# --- live miner scan: strict standards (measured on the live system) -------
SCAN_FEED_LIMIT = 2600       # settled-feed rows per scan (~1 hour)
SCAN_MIN_SETTLES = 5         # >= 5 settles in the escrow zone
                             # (was 7; at 7 the filter found zero
                             # miners for hours when miner activity
                             # thinned out — 5 keeps the bar real
                             # without starving the agent)
SCAN_MIN_WALLETS = 5         # from >= 5 different wallets
SCAN_MAX_LAST_SETTLED_MIN = 10  # last settle <= 10 minutes ago
SCAN_MAX_WAITING = 20        # queue <= 20
SCAN_MIN_SUCCESS = 0.7       # 24h success rate >= 0.7
SCAN_TOP_VERIFY = 8          # top candidates get a live endpoint check
ALLOWED_MODELS = (
    "qwen/qwen3-14b",
    "qwen/qwen3-8b",
    "qwen/qwen3-4b",
    "qwen/qwen3-1.7b",
    "qwen/qwen2.5-14b-instruct",
)
MODEL_RANK = {name: i for i, name in enumerate(ALLOWED_MODELS)}

class ScanError(Exception):
    """The live miner scan failed completely (feeds down)."""


# --- live miner scan ----------------------------------------------------------


def ss58_from_pubkey(pubkey_hex: str) -> str | None:
    """Decode a 32-byte hex public key to its SS58 address (prefix 42)."""
    from substrateinterface import Keypair

    try:
        return Keypair(public_key=bytes.fromhex(pubkey_hex), ss58_format=42).ss58_address
    except Exception:
        return None


def fetch_endpoint_map() -> dict[str, str]:
    """Miner address -> endpoint, from the live endpoint directories.

    Only live directory data — never a hard-coded list of miners.
    """
    endpoints: dict[str, str] = {}
    for url in ENDPOINT_SOURCES:
        data = fetch_json(url, tries=2)
        if not data:
            continue
        items = data.get("miners") if isinstance(data, dict) else data
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            address = item.get("address") or item.get("miner") or item.get("ss58")
            endpoint = item.get("endpoint") or item.get("url")
            if address and endpoint and address not in endpoints:
                endpoints[address] = endpoint
    return endpoints


def verify_endpoint(endpoint: str, address: str, expected_model: str) -> tuple[bool, str | None, str]:
    """Live-check one miner endpoint. Returns (ok, model, note).

    GET / must answer 401 (healthy) or 404 (one known miner's pattern);
    anything else means the endpoint is down. Then POST
    /session/info-proof must say ready, on the right genesis, with an
    account_id that decodes to exactly this miner's address.
    """
    base = endpoint.rstrip("/")
    code, _body = _http_get(base + "/", timeout=15)
    if code is None:
        return False, None, "GET / error: no response"
    if code not in ("401", "404"):
        return False, None, f"GET / HTTP {code}"
    challenge = "".join(random.choice("0123456789abcdef") for _ in range(64))
    proof = _http_post_json(base + "/session/info-proof",
                            {"challenge": challenge}, timeout=15)
    if proof is None:
        return False, None, "info-proof error: no answer"
    if not proof.get("ready"):
        return False, None, "info-proof ready=false"
    if str(proof.get("genesis_hash", "")).lstrip("0x").lower() != GENESIS_NOPREFIX.lower():
        return False, None, "info-proof genesis mismatch"
    decoded = ss58_from_pubkey(str(proof.get("account_id", "")))
    if decoded is None:
        return False, None, "info-proof account_id is not hex"
    if decoded != address:
        return False, None, "info-proof account_id != miner address"
    model = (proof.get("model_identity") or {}).get("requested_slug") or ""
    if not model:
        return False, None, "info-proof has no model"
    return True, model, f"GET / {code}"


def scan_miners(escrow: float, settings: Settings) -> list[dict]:
    """Scan miners LIVE and return the verified ones, best first.

    Steps: (1) settled feed from Flopscan, aggregated per miner in
    the escrow zone; (2) miner directory for success rate, queue and
    last settle; (3) strict filter — >= 5 settles in zone, >= 5
    different wallets, last settle <= 10 min, queue <= 20,
    success >= 0.7; (4) live endpoint check of the top 8, keeping
    only models on the allowlist; (5) rank: success desc, settles
    desc, queue asc, closest min escrow to the target, model order.
    Raises ScanError if a feed fails completely — a blind shot from
    stale data is worse than no shot.
    """
    zone_min, zone_max = escrow_zone(escrow)
    rows: list[dict] = []
    for offset in range(0, SCAN_FEED_LIMIT, 100):
        data = fetch_json(
            f"{FLOPSCAN_BASE}/compute-channels/?status=settled&limit=100&offset={offset}",
            tries=2,
        )
        if not data:
            continue
        items = data.get("data") or data.get("results") or []
        if isinstance(items, list):
            rows.extend(items)
    if not rows:
        raise ScanError("settled feed is empty — Flopscan is down, not shooting blind.")
    print(f"  scan: {len(rows)} settled rows, escrow zone [{zone_min}, {zone_max}]")

    per_miner: dict[str, dict] = {}
    for row in rows:
        miner = row.get("miner") or row.get("minerAddress")
        if not miner:
            continue
        try:
            amount = float(row.get("escrow", 0)) / 1e18
        except (TypeError, ValueError):
            continue
        slot = per_miner.setdefault(
            miner, {"n_zone": 0, "wallets": set(), "min_escrow": None}
        )
        if zone_min <= amount <= zone_max:
            slot["n_zone"] += 1
            if row.get("agent"):
                slot["wallets"].add(row.get("agent"))
            slot["min_escrow"] = (
                amount if slot["min_escrow"] is None else min(slot["min_escrow"], amount)
            )

    directory = fetch_json(TRACKINGPORT_URL, tries=3)
    if not directory:
        raise ScanError("miner directory is down — not shooting blind.")
    by_address = {
        item["address"]: item
        for item in directory.get("miners", [])
        if isinstance(item, dict) and item.get("address")
    }
    print(f"  scan: directory lists {len(by_address)} miners")

    extra_endpoints = fetch_endpoint_map()
    candidates: list[dict] = []
    for address, slot in per_miner.items():
        if slot["n_zone"] < SCAN_MIN_SETTLES:
            continue
        if len(slot["wallets"]) < SCAN_MIN_WALLETS:
            continue
        entry = by_address.get(address)
        if entry is None:
            continue
        success = entry.get("successRate24h")
        if success is None or success < SCAN_MIN_SUCCESS:
            continue
        last_settled = entry.get("lastSettledMin")
        if last_settled is None or last_settled > SCAN_MAX_LAST_SETTLED_MIN:
            continue
        waiting = entry.get("waiting")
        if waiting is None or waiting > SCAN_MAX_WAITING:
            continue
        endpoint = entry.get("endpoint") or extra_endpoints.get(address)
        if not endpoint:
            continue
        candidates.append({
            "address": address,
            "endpoint": endpoint,
            "model": entry.get("latestModel") or "qwen/qwen3-14b",
            "success": success,
            "accept": entry.get("acceptRate24h"),
            "settled1h": entry.get("settled1h"),
            "waiting": waiting,
            "last_settled_min": last_settled,
            "n_zone": slot["n_zone"],
            "wallets": len(slot["wallets"]),
            "min_escrow": slot["min_escrow"],
        })

    def rank_key(candidate: dict):
        return (
            -candidate["success"],
            -candidate["n_zone"],
            candidate["waiting"] if candidate["waiting"] is not None else 9999,
            abs((candidate["min_escrow"] or escrow) - escrow),
            MODEL_RANK.get(candidate["model"], 99),
        )

    candidates.sort(key=rank_key)
    print(f"  scan: {len(candidates)} passed the strict filter, "
          f"checking endpoints of the top {SCAN_TOP_VERIFY}")

    verified: list[dict] = []
    for candidate in candidates[:SCAN_TOP_VERIFY]:
        ok, model, note = verify_endpoint(
            candidate["endpoint"], candidate["address"], candidate["model"]
        )
        short = candidate["address"][:12]
        if not ok:
            print(f"  scan: reject {short}.. endpoint failed: {note}")
            continue
        if model not in ALLOWED_MODELS:
            print(f"  scan: reject {short}.. model {model} is not on the allowlist")
            continue
        candidate["model"] = model
        candidate["verified"] = True
        verified.append(candidate)
        print(f"  scan: OK {short}.. success {candidate['success']} "
              f"n_zone={candidate['n_zone']} waiting={candidate['waiting']} "
              f"model={model} ({note})")
    verified.sort(key=rank_key)
    return verified


