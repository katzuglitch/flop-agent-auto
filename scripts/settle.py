#!/usr/bin/env python3
"""Settle one inference session and earn vouchers — one agent, one wallet.

What this does, in order
    1. Loads YOUR OWN sr25519 wallet from a folder outside this repo
       (mnemonic.txt + address.txt, plus keystore.json + keystore.pass
       for the official CLI). The derived address must match
       address.txt, or the script refuses to run.
    2. Reads your free FLOP balance live from the chain (RPC). Below
       0.9 FLOP it stops cleanly — no shot. Between 0.9 and 1.6 it
       shoots in STARTER mode (see step 3); at 1.6 or more, normal mode.
    3. Works out the escrow and the mode. Normal: balance - 1.0 buffer,
       capped at 9.0, floor 0.6 (10.6 -> 9.0, 7.48 -> 6.48, 2.0 -> 1.0).
       Starter: balance - 0.3 buffer, floor 0.6 (1.0 -> 0.7, 0.9 -> 0.6).
       Starter mode is a low-balance mode (0.9 to under 1.6 FLOP): it
       applies to any wallet in that range — a brand-new wallet with
       only the 1 FLOP starter grant, or an older wallet whose
       balance fell that low — without it, such a wallet could never
       settle and never unlock its refill.
    4. Scans miners LIVE (settled feed + miner directory + a live
       endpoint check). No whitelist, no hard-coded miner names — a
       miner only counts if it passes every check right now.
    5. FEE GUARD — before each shot, estimates the exact force_open fee
       with paymentInfo (read-only, no transaction sent). If the fee is
       above the mode's guard (0.3 FLOP normal, about a 33x multiplier;
       0.2 FLOP starter, about a 22x multiplier) or cannot be estimated
       at all, the shot is ABORTED before anything is sent. This guard
       exists because on a congested chain a failed open can cost
       several FLOP in fees — the fee is about 0.0090 x the live
       multiplier, so when the network is congested the fee explodes
       and no shot is worth it. When the guard aborts, wait and retry
       later; the fee is chain-wide, not the miner's fault.
    6. Opens a payment channel with the official FLOP CLI
       (pinned local install in cli/, SDK optimistic-open patch —
       see scripts/setup_cli.py) and runs ONE inference session
       with a long prompt and a 1024-token budget. The prompt is
       long on purpose: vouchers pay for compute actually done,
       min(escrow, compute x fixed price), so a one-word answer
       would earn almost nothing.
    7. SAVES THE CHANNEL ID to a file the moment the channel opens —
       a background watcher reads ChannelOpened and ForceOpenRequested
       events straight from the chain and writes
       logs/settle/channel-<tag>.id (fsync) within seconds. --via force
       emits ForceOpenRequested when the channel is requested, and
       ChannelOpened only once the miner ACKs — so the id is saved even
       if the miner never ACKs. The CLI log is never the source of truth
       for the id: its output can stay buffered if the process is killed.
       The run's own output (including the watcher's) is saved to
       logs/settle/settle-<tag>.log, so a failed run can be diagnosed
       afterwards instead of leaving a blank screen.
    8. Verifies the settle ON-CHAIN: the voucher balance must have
       grown (by any amount — vouchers pay min(escrow, compute x
       fixed price), not the full escrow) AND the channel must be
       Closed (or the explorer must say settled, with a settle
       transaction). The CLI verdict is a hint only — a CLI
       "failure" with an on-chain settle still counts as SETTLED.
       If the chain does not confirm after a re-check delay, the
       result is reported honestly as NOT CONFIRMED, never as success.
    9. Recovers a stuck channel automatically: if a previous shot
       left escrow locked in a PendingAck channel past its ack
       deadline (miner never ACKed) or an Open channel past its max
       duration (miner never served), the script expires it on-chain
       (expire_force_open / timeout, fee-guarded) and the escrow
       comes back. Before the deadline it stops and says when
       recovery becomes possible — it never shoots over a locked
       escrow.

What the answers mean
    SETTLED       -> voucher grew, channel Closed, settle_tx
                     present. The refill is unlocked.
    NOT CONFIRMED -> the chain did not confirm a settle after a
                     re-check. The escrow may still be locked in the
                     channel — the report says which, and the channel
                     id file tells you where it is. A locked channel
                     past its deadline is expired automatically on
                     the next run.
    TOTAL_FAIL    -> every miner that passed the scan failed or was
                     blocked by the fee guard. Nothing was settled;
                     try again later (usually 30 minutes).
    FEE GUARD     -> fee too high or unmeasurable. Nothing was sent.

Safety
    - One agent, one wallet, one IP. No pooling, no transfers.
    - Never prints, logs, or stores your mnemonic or seed. Only your
      public wallet address appears in the output.
    - Never shoots below 0.9 free (starter floor), never above the
      escrow cap, never past the fee guard for its mode.
    - If the CLI dies because the RPC is unreachable (429), that is
      NOT the miner's fault — the script stops and tells you to retry
      the SAME miner in 5 minutes, instead of blaming the miner.

Usage
    python3 -m venv .venv
    .venv/bin/pip install -r requirements.txt   # substrate-interface
    # Node.js 20+ and curl are also needed, plus the pinned local
    # CLI with its SDK patch (one-time setup):
    #   .venv/bin/python scripts/setup_cli.py
    # (curl reads the miner feeds — the plain Python fetcher truncates
    # large feed responses on some networks.)
    .venv/bin/python scripts/settle.py --wallet-dir "$WALLET_DIR"
    .venv/bin/python scripts/settle.py --wallet-dir "$WALLET_DIR" --dry-run
    .venv/bin/python scripts/settle.py --wallet-dir "$WALLET_DIR" --check-only
    # --check-only prints one CHECK line (free/voucher/mode/escrow) and
    # exits 0 if shootable. Read-only, for scripts/watch.sh.
    # Daily runs go through the watcher, not by hand:
    #   bash scripts/watch.sh   (cron calls this every 15 minutes)
"""


from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from pathlib import Path

# config.py and the sibling modules live next to this file.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import Settings, load_settings  # noqa: E402
from chain import (
    ChainReadError,
    connect_rpc,
    newest_channel_for_agent,
    read_balances,
    recover_channel,
)
from channel import (
    CLI_PACKAGE,
    CLI_TIMEOUT_SECS,
    MAX_DURATION_SECS,
    MAX_TOKENS,
    ChannelWatcher,
    rpc_unreachable_in,
    run_cli_session,
)
from feeguard import (
    FeeEstimateError,
    calc_escrow,
    estimate_open_fee,
    fee_ok,
    shoot_plan,
)
from scan import (
    ALLOWED_MODELS,
    SCAN_MAX_LAST_SETTLED_MIN,
    SCAN_MAX_WAITING,
    SCAN_MIN_SETTLES,
    SCAN_MIN_SUCCESS,
    SCAN_MIN_WALLETS,
    ScanError,
    scan_miners,
)
from verify import (
    RPC_RETRY_WAIT_SECS,
    VERIFY_WAIT_SECS,
    escrow_still_locked,
    verify_settle,
)

# --- run log (tee) --------------------------------------------------------


class _Tee:
    """Write to the console and to a log file at the same time.

    Everything settle.py prints (stdout and stderr) goes to both, so a
    run can be diagnosed afterwards from its log file. The log file is
    flushed on every write, so even a killed run leaves a trace.
    """

    def __init__(self, console, log_file):
        self.console = console
        self.log_file = log_file

    def write(self, data: str) -> int:
        try:
            self.console.write(data)
        except Exception:
            pass
        if self.log_file is not None:
            try:
                self.log_file.write(data)
                self.log_file.flush()
            except Exception:
                pass
        return len(data)

    def flush(self) -> None:
        try:
            self.console.flush()
        except Exception:
            pass
        if self.log_file is not None:
            try:
                self.log_file.flush()
            except Exception:
                pass


# --- wallet -----------------------------------------------------------------


def load_agent_keypair(wallet_dir: str):
    """Derive the sr25519 keypair from a wallet folder, and check it.

    The folder must hold mnemonic.txt and address.txt. The derived
    address must match address.txt, otherwise we refuse to run — that
    would mean the wrong wallet folder was pointed at.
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
            "address in address.txt. Refusing to run — check WALLET_DIR."
        )
    return keypair


def check_keystore_files(wallet_dir: str) -> None:
    """The official CLI needs keystore.json + keystore.pass to sign."""
    folder = Path(wallet_dir)
    missing = [n for n in ("keystore.json", "keystore.pass") if not (folder / n).is_file()]
    if missing:
        raise SystemExit(
            f"wallet folder {wallet_dir} is missing {', '.join(missing)} — "
            "the official CLI needs them to open a channel."
        )


# --- dry run ------------------------------------------------------------------


def print_plan_template(settings: Settings) -> None:
    """The plan, with worked escrow examples — no wallet needed."""
    print("dry run — nothing will be signed or sent (no wallet found, "
          "showing the plan only)")
    print(f"  rpc            : {settings.rpc_wss}")
    print(f"  fee buffer     : {settings.escrow_fee_buffer} FLOP (normal)")
    print(f"  starter buffer : {settings.starter_fee_buffer} FLOP "
          f"(0.9 <= balance < 1.6)")
    print(f"  min free       : {settings.min_free_to_shoot} FLOP (normal), "
          f"{settings.starter_min_free} FLOP (starter)")
    print(f"  fee guard max  : {settings.fee_guard_max} FLOP (~33x, normal), "
          f"{settings.starter_fee_guard_max} FLOP (~22x, starter)")
    print(f"  escrow cap     : {settings.escrow_cap} FLOP, floor {settings.escrow_floor}")
    print("  escrow: normal = min(cap, balance - 1.0); "
          "starter = balance - 0.3:")
    for balance, want in ((10.6, "9.0 (capped, normal)"), (7.48, "6.48 (normal)"),
                          (2.0, "1.0 (normal)"), (1.5, "1.2 (starter)"),
                          (1.0, "0.7 (starter)"), (0.9, "0.6 (starter)"),
                          (0.89, "STOP — below 0.9")):
        plan = shoot_plan(balance, settings)
        got = f"{plan['escrow']} ({plan['mode']})" if plan else "STOP"
        print(f"    balance {balance:>5} -> escrow {got}  (expect {want})")
    print("  fee guard: fee > guard (0.3 normal / 0.2 starter) -> ABORT, "
          "fee unknown -> ABORT")
    print(f"  miner scan: >= {SCAN_MIN_SETTLES} settles in zone, "
          f">= {SCAN_MIN_WALLETS} wallets, last settle <= "
          f"{SCAN_MAX_LAST_SETTLED_MIN} min, queue <= {SCAN_MAX_WAITING}, "
          f"success >= {SCAN_MIN_SUCCESS}, models: {', '.join(ALLOWED_MODELS)}")
    print(f"  CLI: local {CLI_PACKAGE} (cli/, SDK-patched) session run "
          f"--via force --max-flop <escrow> --max-tokens {MAX_TOKENS} "
          f"--max-duration {MAX_DURATION_SECS}")
    print("  verify on-chain: voucher grew (any amount) AND channel "
          "Closed + settle_tx")


def check_only(settings: Settings, wallet_dir: str) -> int:
    """Read-only balance check for the watcher (scripts/watch.sh).

    Loads the wallet (to derive the address) and reads the free +
    voucher balance from the chain, then prints one CHECK line in
    KEY=value form and exits: 0 if the wallet can shoot, 1 if not,
    2 if the check itself failed (no wallet folder, RPC unreachable).
    No scan, no fee estimate, no CLI, nothing signed or sent.
    """
    folder = Path(wallet_dir)
    if not (folder / "mnemonic.txt").is_file() or not (folder / "address.txt").is_file():
        print("CHECK error=no-wallet-folder free=? voucher=? mode=STOP escrow=0")
        return 2
    try:
        keypair = load_agent_keypair(wallet_dir)
    except SystemExit as exc:
        print(f"CHECK error={exc} free=? voucher=? mode=STOP escrow=0")
        return 2
    try:
        sub = connect_rpc(settings)
    except (ChainReadError, SystemExit) as exc:
        print(f"CHECK error=rpc-unreachable ({exc}) free=? voucher=? mode=STOP escrow=0")
        return 2
    try:
        balances = read_balances(sub, keypair.ss58_address, settings)
    except ChainReadError as exc:
        print(f"CHECK error=balance-unreadable ({exc}) free=? voucher=? mode=STOP escrow=0")
        return 2
    plan = shoot_plan(balances["free"], settings)
    if plan is None:
        print(f"CHECK free={balances['free']} voucher={balances['voucher']} "
              "mode=STOP escrow=0")
        return 1
    print(f"CHECK free={balances['free']} voucher={balances['voucher']} "
          f"mode={plan['mode']} escrow={plan['escrow']}")
    return 0


def dry_run(settings: Settings, wallet_dir: str) -> int:
    """Show the plan. Signs nothing, sends nothing, exits 0."""
    folder = Path(wallet_dir)
    if not (folder / "mnemonic.txt").is_file() or not (folder / "address.txt").is_file():
        print_plan_template(settings)
        return 0
    keypair = load_agent_keypair(wallet_dir)
    print("dry run — nothing will be signed or sent")
    print(f"  wallet         : {keypair.ss58_address}")
    print(f"  keystore files : {'yes' if (folder / 'keystore.json').is_file() and (folder / 'keystore.pass').is_file() else 'MISSING (the CLI needs keystore.json + keystore.pass)'}")
    try:
        sub = connect_rpc(settings)
    except (ChainReadError, SystemExit) as exc:
        print(f"  RPC: {exc} — balance, scan and fee estimate skipped")
        print_plan_template(settings)
        return 0
    try:
        balances = read_balances(sub, keypair.ss58_address, settings)
    except ChainReadError as exc:
        print(f"  balance: could not be read ({exc})")
        print_plan_template(settings)
        return 0
    print(f"  balance        : free {balances['free']} FLOP, "
          f"voucher {balances['voucher']} (source: {balances['source']})")
    escrow = calc_escrow(balances["free"], settings)
    plan = shoot_plan(balances["free"], settings)
    if escrow is None or plan is None:
        print(f"  escrow         : STOP — free {balances['free']} < "
              f"starter min {settings.starter_min_free}")
        return 0
    print(f"  mode           : {plan['mode']} (buffer {plan['buffer']}, "
          f"fee guard {plan['guard']})")
    print(f"  escrow         : {escrow} FLOP (balance - {plan['buffer']}, "
          f"capped at {settings.escrow_cap})")
    try:
        miners = scan_miners(escrow, settings)
    except ScanError as exc:
        print(f"  scan: {exc}")
        print("  fee estimate: skipped (no miners) — a real run would stop here")
        return 0
    if not miners:
        print("  scan: no miner passed the strict filter — a real run "
              "would stop with TOTAL_FAIL")
        return 0
    print(f"  scan: {len(miners)} miner(s) passed, shortlist:")
    for miner in miners[:3]:
        print(f"    {miner['address'][:16]}.. success {miner['success']} "
              f"n_zone={miner['n_zone']} waiting={miner['waiting']} "
              f"model={miner['model']}")
    top = miners[0]
    try:
        fee, multiplier = estimate_open_fee(
            sub, keypair, top["address"], top["model"], escrow, settings
        )
        verdict = "PASS" if fee_ok(fee, settings, plan["guard"]) else "ABORT (over guard)"
        print(f"  fee estimate   : {fee} FLOP (multiplier {multiplier}x) "
              f"for {top['address'][:12]}.. -> {verdict} "
              f"(guard {plan['guard']} in {plan['mode']} mode)")
        if not fee_ok(fee, settings, plan["guard"]):
            print("  a real run would abort this miner and try the next one")
    except FeeEstimateError as exc:
        print(f"  fee estimate   : could not be estimated ({exc})")
        print("  a real run would abort here (fail closed) — fee unknown = no shot")
    return 0


# --- main ---------------------------------------------------------------------


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Settle one inference session — one agent, one wallet.",
    )
    parser.add_argument(
        "--wallet-dir",
        help="folder holding YOUR wallet (mnemonic.txt + address.txt, "
        "keystore.json + keystore.pass). Defaults to WALLET_DIR from .env.",
    )
    parser.add_argument(
        "--escrow", type=float,
        help="escrow override in FLOP — still capped at 9.0, floored at "
        "0.6, and never above balance - fee buffer.",
    )
    parser.add_argument(
        "--miner",
        help="one miner address to try FIRST — it must still pass the "
        "live scan, or it will not be shot.",
    )
    parser.add_argument(
        "--no-preflight", action="store_true",
        help="skip the RPC genesis check.",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="show the plan (balance, escrow, miner shortlist, fee "
        "estimate) without signing or sending anything.",
    )
    parser.add_argument(
        "--check-only", action="store_true",
        help="read-only: print one CHECK line (free/voucher/mode/escrow) "
        "and exit 0 if the wallet can shoot, 1 if not, 2 if the check "
        "itself failed. No scan, no fee estimate, no CLI, nothing "
        "signed or sent. For the watcher (scripts/watch.sh).",
    )
    parser.add_argument(
        "--out-dir", default="logs/settle",
        help="where channel id files and CLI logs go (default: logs/settle).",
    )
    parser.add_argument(
        "--verify-wait", type=int, default=VERIFY_WAIT_SECS,
        help=f"seconds to wait before the settle re-check (default: {VERIFY_WAIT_SECS}).",
    )
    parser.add_argument("--env", default=".env", help="path to the .env file (default: .env)")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    out_dir = Path(args.out_dir)
    tag = time.strftime("%Y%m%d-%H%M%S")
    # Save this run's full output (stdout + stderr) to
    # logs/settle/settle-<tag>.log, as well as the console. The CLI
    # session has its own run-<tag>.log; this one covers settle.py
    # itself, including the channel watcher — without it, a failed run
    # leaves no trace of why the watcher did or did not save the
    # channel id. --check-only is skipped: the watcher runs it every
    # 15 minutes, and a log file per check would litter logs/settle/
    # (its one CHECK line already lands in logs/watch.log).
    log_file = None
    if not args.check_only:
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            log_file = open(out_dir / f"settle-{tag}.log", "w", encoding="utf-8")
        except OSError:
            log_file = None
    old_out, old_err = sys.stdout, sys.stderr
    if log_file is not None:
        sys.stdout = _Tee(old_out, log_file)
        sys.stderr = _Tee(old_err, log_file)
        print(f"run log: {out_dir / f'settle-{tag}.log'}")
    try:
        return _run(args, out_dir, tag)
    finally:
        sys.stdout, sys.stderr = old_out, old_err
        if log_file is not None:
            try:
                log_file.close()
            except Exception:
                pass


def _run(args: argparse.Namespace, out_dir: Path, tag: str) -> int:
    try:
        settings = load_settings(args.env)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    if args.wallet_dir:
        settings = Settings(**{**settings.__dict__, "wallet_dir": args.wallet_dir})
    if args.verify_wait < 0:
        raise SystemExit("--verify-wait must be 0 or more seconds.")

    if args.dry_run:
        return dry_run(settings, settings.wallet_dir)

    if args.check_only:
        return check_only(settings, settings.wallet_dir)

    keypair = load_agent_keypair(settings.wallet_dir)
    check_keystore_files(settings.wallet_dir)
    address = keypair.ss58_address

    sub = connect_rpc(settings) if not args.no_preflight else None
    if sub is None:
        from substrateinterface import SubstrateInterface

        sub = SubstrateInterface(url=settings.rpc_wss, ss58_format=42)
    print(f"\nwallet {address}")

    # Never shoot while escrow is already locked in an open channel.
    # If that channel is stuck past its deadline (miner never ACKed
    # or never served), recover the escrow on-chain first, then
    # continue with the fresh balance. Before the deadline, stop and
    # say when recovery becomes possible.
    newest = newest_channel_for_agent(address)
    if newest.get("status") in ("open", "pending_ack", "PendingAck", "Open") \
            and newest.get("escrow", 0) >= settings.escrow_floor:
        locked_id = newest.get("channel_id")
        print(f"escrow {newest.get('escrow')} is still locked in channel "
              f"{locked_id} ({newest.get('status')}) — checking recovery...")
        outcome = recover_channel(sub, keypair, locked_id) if locked_id else {
            "recovered": False, "reason": "channel id unknown from explorer"}
        if outcome["recovered"]:
            print(f"RECOVERED: {outcome['call']} refunded escrow "
                  f"{outcome['escrow']} FLOP (tx {outcome['tx']}, "
                  f"fee {outcome['fee']}) — continuing with the fresh balance.")
        elif outcome["reason"] == "not-yet":
            print(f"STOP: channel is {outcome['state']} until block "
                  f"{outcome['deadline']} (head {outcome['head']}) — escrow "
                  "stays locked until then; the next run after the "
                  "deadline recovers it automatically. Not shooting.")
            return 1
        else:
            print(f"STOP: could not recover the locked channel "
                  f"({outcome['reason']}) — recover it first, do not shoot.")
            return 1

    try:
        balances = read_balances(sub, address, settings)
    except ChainReadError as exc:
        print(f"STOP: could not read the balance ({exc}) — not shooting blind.")
        return 1
    free_before = balances["free"]
    voucher_before = balances["voucher"]
    print(f"balance: free {free_before} FLOP, voucher {voucher_before} "
          f"(source: {balances['source']})")
    plan = shoot_plan(free_before, settings)
    if plan is None:
        print(f"STOP: free {free_before} < starter min "
              f"{settings.starter_min_free} — claim a refill first, no shot.")
        return 1
    escrow = plan["escrow"]
    print(f"mode: {plan['mode']} (buffer {plan['buffer']}, "
          f"fee guard {plan['guard']})")
    if args.escrow is not None:
        if not settings.escrow_floor <= args.escrow <= settings.escrow_cap:
            raise SystemExit(
                f"--escrow must be between {settings.escrow_floor} and "
                f"{settings.escrow_cap} FLOP, got {args.escrow}."
            )
        if args.escrow > free_before - plan["buffer"]:
            raise SystemExit(
                f"--escrow {args.escrow} is more than balance - fee buffer "
                f"({free_before} - {plan['buffer']} in {plan['mode']} mode)."
            )
        escrow = round(args.escrow, 2)
    print(f"escrow: {escrow} FLOP (balance - {plan['buffer']}, "
          f"capped at {settings.escrow_cap})")

    try:
        miners = scan_miners(escrow, settings)
    except ScanError as exc:
        print(f"TOTAL_FAIL: {exc}")
        return 1
    if args.miner:
        miners = [m for m in miners if m["address"] == args.miner]
        if not miners:
            print(f"TOTAL_FAIL: miner {args.miner} did not pass the live scan — "
                  "it will not be shot.")
            return 1
    if not miners:
        print("TOTAL_FAIL: no miner passed the live scan — nothing settled, "
              "try again in about 30 minutes.")
        return 1
    print(f"scan: {len(miners)} verified miner(s), trying in order")

    for miner in miners:
        short = miner["address"][:12]
        print(f"\nminer {short}.. ({miner['endpoint']}) model {miner['model']} "
              f"success {miner['success']} waiting {miner['waiting']}")
        try:
            fee, multiplier = estimate_open_fee(
                sub, keypair, miner["address"], miner["model"], escrow, settings
            )
        except FeeEstimateError as exc:
            print(f"FEE GUARD: fee could not be estimated ({exc}) — aborting "
                  "this miner, NOT shooting blind. Trying the next miner.")
            continue
        print(f"FEE GUARD: fee {fee} FLOP (multiplier {multiplier}x), "
              f"max {plan['guard']} ({plan['mode']} mode)")
        if not fee_ok(fee, settings, plan["guard"]):
            print("FEE GUARD: fee is over the guard — aborting this miner. "
                  "The fee is chain-wide (about 0.0090 x multiplier), not "
                  "the miner's fault. Trying the next miner.")
            continue

        # Start the channel watcher BEFORE the CLI runs, so the id is
        # saved the moment the channel opens — even if the CLI dies.
        try:
            head_block = sub.get_block_number(sub.get_chain_head())
        except Exception:
            head_block = 0
        watcher = ChannelWatcher(settings, address, head_block, out_dir, tag,
                                 timeout_secs=CLI_TIMEOUT_SECS + 120)
        watcher.start()
        try:
            cli_rc, cli_log = run_cli_session(settings, settings.wallet_dir,
                                              miner, escrow, out_dir, tag)
        except KeyboardInterrupt:
            print("\nstopped by user — checking on-chain anyway before exiting")
            cli_rc, cli_log = 130, ""
        finally:
            watcher.stop()
            watcher.join(timeout=10)
        print(f"CLI finished rc={cli_rc} (verdict NOT used — checking on-chain)")

        channel_id = watcher.channel_id
        if channel_id is None and watcher.id_file and watcher.id_file.is_file():
            try:
                channel_id = json.loads(watcher.id_file.read_text(
                    encoding="utf-8"))["channel_id"]
            except Exception:
                channel_id = None
        if channel_id:
            print(f"channel id: {channel_id} (saved in {watcher.id_file})")
        else:
            print("channel id: none saved by the watcher — will look it up "
                  "from the explorer during verification")

        result = verify_settle(sub, address, channel_id, escrow, voucher_before,
                               settings, wait_secs=args.verify_wait)
        if result["settled"]:
            gain = result.get("gain")
            print("\n=== RESULT: SETTLED ===")
            print(f"  {address}  voucher {voucher_before} -> "
                  f"{result['voucher_after']} "
                  f"(+{gain if gain is not None else '?'} voucher, "
                  f"escrow was {escrow})")
            print(f"  channel: {result['channel_id']}")
            print(f"  settle_tx: {result['settle_tx']}")
            return 0

        print(f"\nNOT CONFIRMED for this miner: {result['reason']}")
        if rpc_unreachable_in(cli_log):
            print("The CLI verdict says the RPC was unreachable (429) — that "
                  "is NOT the miner's fault. Retry the SAME miner in 5 "
                  f"minutes ({RPC_RETRY_WAIT_SECS}s), do not blame the miner.")
            return 1
        # Report the escrow honestly: still locked, or already back?
        try:
            balances_after = read_balances(sub, address, settings)
            free_after = balances_after["free"]
        except ChainReadError:
            free_after = None
        locked = escrow_still_locked(free_before, free_after, escrow)
        if locked is None:
            print("  escrow: unknown (balance could not be re-read) — check "
                  f"channel {result['channel_id'] or 'unknown'} before shooting again")
        elif locked:
            print(f"  escrow: STILL LOCKED ({escrow} FLOP in channel "
                  f"{result['channel_id']})")
            # If the deadline already passed, recover right now;
            # otherwise the next run recovers it automatically.
            outcome = recover_channel(sub, keypair, result["channel_id"]) \
                if result["channel_id"] else {
                    "recovered": False, "reason": "channel id unknown"}
            if outcome["recovered"]:
                print(f"  RECOVERED: {outcome['call']} refunded escrow "
                      f"{outcome['escrow']} FLOP (tx {outcome['tx']}, "
                      f"fee {outcome['fee']}). Next run starts clean.")
            elif outcome["reason"] == "not-yet":
                print(f"  channel is {outcome['state']} until block "
                      f"{outcome['deadline']} (head {outcome['head']}) — "
                      "the next run after the deadline recovers it "
                      "automatically. Do NOT shoot again until then.")
            else:
                print(f"  recovery not possible yet ({outcome['reason']}) — "
                      "do NOT shoot again until the escrow is back.")
            return 1
        else:
            fee_spent = round(free_before - (free_after or free_before), 4)
            print(f"  escrow: returned (fee spent on this attempt: ~{fee_spent} FLOP)")
        free_before = free_after if free_after is not None else free_before
        print("  trying the next miner from the scan...")

    print("\nTOTAL_FAIL: every miner that passed the scan failed or was "
          "blocked by the fee guard. Nothing was settled; the FLOP is "
          "still in the wallet. Try again in about 30 minutes.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
