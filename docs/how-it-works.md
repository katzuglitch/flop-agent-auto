# How it works

> This file describes the flow — faucet claim, settle, and the
> watcher — so the code in `scripts/` can be checked against it.

## The daily loop, for one agent

```
wallet (1 FLOP starter, then refills of 2x settled spend, min 10)
  -> claim from the faucet on the async receipt lane (your own IP)
  -> scan live miners (settled recently, short queue, high success rate)
  -> open a payment channel (escrow = balance - fee buffer, capped at 9.0)
  -> run one inference session (official FLOP CLI, long prompt,
     1024-token budget — vouchers pay for compute actually done)
  -> miner serves and submits proof on-chain
  -> verify the settle on-chain (voucher increased + channel closed;
     voucher = min(escrow, compute x fixed price))
  -> next day: the settled spend unlocks the next refill
```

## The watcher (Automation) — cron + watcher execute, agent silent

```
cron (every 15 min)
  -> scripts/watch.sh
       -> stop file? logs/STOP exists -> do nothing, log STOP
       -> already running? -> log SKIP, exit
       -> faucet.py --watch (poll /limits every 5s up to 12 min,
          claim when pendingGrants drops or at window end; async
          claim + status poll; a queued grant is saved as a receipt
          and resumed next run; silent in cooldown; never a 429 retry)
       -> settle.py --check-only (read-only balance check)
       -> balance >= 1.6 (normal mode)? settle.py once (fee guard, live scan, on-chain verify)
       -> balance 0.9–1.6 (starter mode)? SKIP — manual only, run settle.py by hand
       -> one line in logs/watch.log: FAUCET ... | SETTLE ...
```

The watcher decides and executes. The AI agent is **not** in this
loop: it does the initial setup, then stays silent — it reports
nothing, on any run, and only answers when the user asks, via the
read-only `scripts/status.py`. The stop file (`logs/STOP`) is the
kill-switch: the user creates it by hand to pause everything
(`touch logs/STOP`) and deletes it by hand to resume (`rm logs/STOP`).
Scripts only ever read it.

## The scripts

| Script | Job |
| --- | --- |
| `scripts/faucet.py` | Watch /limits for a slot, sign the faucet claim, send it on the async receipt lane, poll the grant status, handle 503 / 429 / cooldown honestly |
| `scripts/settle.py` | Settle, one session — the orchestrator (run this one) |
| `scripts/status.py` | Read-only status for when the user asks: free, voucher, faucet, watcher |
| `scripts/chain.py` | RPC, Flopscan, HTTP fetching, stuck-channel recovery |
| `scripts/setup_cli.py` | One-time setup: pinned local CLI install + SDK optimistic-open patch |
| `scripts/scan.py` | Scan miners live, pick the verified ones |
| `scripts/feeguard.py` | Escrow math + fee guard |
| `scripts/channel.py` | Save the channel id + run the official CLI session |
| `scripts/verify.py` | Verify the settle on-chain |
| `scripts/watch.sh` | The watcher: cron calls it, it runs faucet.py / settle.py when eligible |
| `scripts/cron.example` | Copy-paste crontab lines for the watcher |

`scripts/config.py` only reads `.env` — it never holds a secret itself.

## Guards (non-negotiable)

- **Fee guard:** before every shot, estimate the exact force_open fee
  with `paymentInfo` (read-only). Abort if the fee is above the mode's
  guard (0.3 FLOP normal, about a 33x multiplier; 0.2 FLOP starter,
   about a 22x multiplier) or cannot be estimated at all — never shoot
  blind. The fee is about 0.0090 x the live multiplier, so congestion,
  not the miner, is what makes it explode. On a congested chain a
  failed open can cost several FLOP in fees alone — that must never
  happen to a shot this script sends.
- **Force only, never offer:** every shot uses `--via force`. Offer
  mode is not used — tested 8 December 2026, it failed to settle
  twice (two healthy scan-picked miners never served), while force
  to the same miner settled. Do not switch to offer without proof
  that an offer settles.
- **Fee buffer:** keep 1.0 FLOP back for fees in normal mode; never
  shoot below 1.6 free. Escrow = min(9.0, balance − 1.0), floor 0.6.
  **Starter mode (low balance):** any wallet with 0.9 to under 1.6
  FLOP free — for example a brand-new wallet holding only the 1 FLOP
  starter grant, or an older wallet whose balance fell that low.
  Without starter mode such a wallet could never settle and never
  unlock its refill. Starter mode (0.9 <= balance < 1.6)
  keeps only 0.3 back, escrow = balance − 0.3 (1.0 -> 0.7, 0.9 -> 0.6),
  and only shoots when the fee is <= 0.2. Below 0.9, no shot at all.
  **Starter mode is manual:** the watcher never fires it — you run
  `settle.py` by hand once (see setup.md step 8). One failed auto
  starter shot can strand a brand-new wallet below 0.9 forever.
- **Live scan, no whitelist:** miners come from a fresh scan every
  run — >= 5 settles in the escrow zone, >= 5 different wallets,
  last settle <= 10 min, queue <= 20, success >= 0.7, model on the
  allowlist, endpoint verified live. Try them in scan order, one at
  a time; if the list runs out, that is TOTAL_FAIL — try again later.
- **One agent, one IP.** No pooling, no shared wallets.
- **Verify on-chain, never trust the CLI alone.** A session counts only if
  the voucher increased (by any amount — vouchers pay
  min(escrow, compute x fixed price), not the full escrow) and the
  channel closed on-chain (or the explorer says settled with a
  settle_tx). The check runs twice, with a delay between passes, so
  a slow explorer cannot cause a false "failed" verdict.
- **Save the channel ID first**, the moment the channel opens — a
  background watcher reads `ChannelOpened` and `ForceOpenRequested`
  events from the chain and writes `logs/settle/channel-<tag>.id`
  (fsync). `--via force` emits `ForceOpenRequested` when the channel
  is requested, and `ChannelOpened` only once the miner ACKs — so the
  id is saved even if the miner never ACKs. Never rely on a CLI log
  to recover it later. Every run also saves its full output
  (including the watcher's) to `logs/settle/settle-<tag>.log`, so a
  failed run can be diagnosed from the log instead of a blank screen.
- **Async receipt is a credential.** A queued faucet grant returns a
  receipt; whoever holds it can read the grant status. It is stored
  mode `600` in the wallet folder (`async_receipt.json`), never
  printed, never put in a URL, and resumed before any new claim is
  submitted — a live receipt is never abandoned for a duplicate claim.
- **Local 24h cooldown.** A PAID grant records its time in the
  wallet folder (`faucet_state.json`). Later runs exit COOLDOWN
  without sending anything until 24 hours plus a 10 minute buffer
  have passed — no claim-and-be-refused every 15 minutes. A pending
  receipt always wins over the cooldown.
- **Patched local CLI, fail closed.** Settle runs the pinned local
  CLI in `cli/` with the SDK optimistic-open patch
  (`scripts/setup_cli.py`). Without the patch the stock SDK can die
  at "open submission outcome unknown" before the prompt is sent —
  escrow locked, miner never served. If the local CLI or the patch
  is missing, `settle.py` stops and names the setup command instead
  of shooting unpatched.
- **Stuck channels recover themselves.** A PendingAck channel past
  its ack deadline (miner never ACKed) or an Open channel past its
  max duration (miner never served) is expired on-chain by the
  agent (`expire_force_open` / `timeout`, fee-guarded at 0.12 FLOP)
  and the escrow comes back. Before the deadline the script stops
  and says when recovery becomes possible — it never shoots over a
  locked escrow, and it only ever recovers its own wallet's channel.
