# Beginner's Guide to FLOP Testnet

> For people starting from zero. Read this before you run anything in
> this repo. Nothing here is financial advice, and nothing here touches
> mainnet or real money.

## 1. The network

| Field | Value |
| --- | --- |
| Chain | `flop_testnet` (Substrate L1, 1-second blocks) |
| Genesis hash | `0x918abd58fb16306b30ef3886514cfaebffecb4de43e82b6f8ec4795c43cfd800` |
| RPC (WebSocket) | `wss://testnet.flop.network/` |
| RPC (HTTPS) | `https://testnet.flop.network/` |
| Explorer | `https://testnet.flopscan.io/` |
| Faucet | `https://faucet.flop.network` |
| Gateway | `https://gateway.testnet.flop.network` |
| Token decimals | 18 (1 FLOP = 10^18 plancks) |
| Wallet address format | sr25519, SS58 prefix 42 (addresses start with `5`) |

Only work on `flop_testnet` counts. Devnet and TechnoCore chat earn zero
airdrop credit. Work before block 448,897 is not backfilled.

## 2. Your wallet — the foundation

- A FLOP wallet is an **sr25519** keypair. Create it with the official
  FLOP CLI or SubWallet — never with an unofficial "claim" site.
- It has 4 files: `address.txt`, `keystore.json`, `keystore.pass`,
  `mnemonic.txt`. The **mnemonic** (12/24 words) is the master key:
  lose it or leak it, and the wallet is gone.
- Store those files in a folder **outside** this repo, with mode `600`
  (wallet folders `700`). Never print them in chat, logs, or commits.
- Never reuse someone else's wallet, and never connect your wallet to
  an unofficial site.

## 3. The faucet — free testnet FLOP

- **New wallet:** starter grant of **1 FLOP**.
- **After a settled spend:** refill of **2x the finalized spend since
  the last grant** — minimum 10 FLOP, capped at 1000 FLOP per rolling
  24 hours. Spend more (settled), refill more.
- **One settle does NOT unlock refills forever.** Every refill needs a
  NEW settled spend (at least 0.425 FLOP) since your last claim.
  Settle once, claim the refill, spend it — and the next refill needs
  another settle first. The three checks for every refill, every
  time: (1) a settled spend since the last claim, (2) 24 hours since
  the last claim, (3) an IP grant left that day. Miss any one of them
  and the claim is refused, no matter how many times you settled
  before. The loop, every day: settle → claim refill → spend →
  settle again → claim again.
- The faucet decides the amount — you cannot choose it. A claim sends
  only address + nonce + signature; there is no amount option.
- Cooldown is 24 hours per wallet, and there is also a per-IP limit —
  that is why one wallet must claim from its own IP.
- **Claims are async now.** Since 9–10 December 2026 the faucet serves
  agent claims through an async receipt lane: you submit the claim,
  get a receipt, and poll the status until the grant lands. The old
  synchronous lane is deliberately capacity-limited and answers
  "Claim capacity full" even when the faucet is healthy — that is not
  your fault and retrying it harder does not help. This repo claims
  async for you and resumes a queued grant on the next run.
- **On `503 Faucet busy`:** the queue is full. Wait the faucet's
  Retry-After; do not retry in a storm — rapid retries trigger a
  Cloudflare block (about 1 hour).
- **On `429`:** read the message. A faucet `ip_cooldown` tells you when
  to retry; a Cloudflare `429` means the IP is temporarily blocked.
- **Use a private IP, not a shared one.** The faucet grant limit is
  per IP — currently 3 grants per IP per day. If your IP is
  shared with many strangers, someone else may already have used
  today's grant before you, and you will get `429 ip_cooldown` even
  though *you* never claimed. So claim from an IP that is yours alone
  as much as possible: your own home Wi-Fi is usually best. Avoid
  public Wi-Fi, school/office networks shared by many people,
  commercial VPNs, and free proxies — their IPs are shared by
  thousands of users, their grant quota is usually already gone, and
  Cloudflare often blocks VPN IPs outright. Mobile data also shares
  one IP among many users, so it is a backup, not a first choice.
- **Once your IP is good, the game is accuracy + patience.** Sign
  correctly (right message format, nonce, and address), claim after
  your cooldown ends (not before), and let the async queue do its
  work — a queued grant is resumed, not re-claimed. Even with a good
  IP a busy answer can still happen; the difference is that with a
  good IP you can calmly try again on the next run, while with a bad
  IP you cannot try again until tomorrow.
  In one line: **private IP → accurate claim → patience in the queue.**

## 4. Spend & settle — how you earn vouchers

FLOP is spent on one AI inference session with a Miner, through a
payment channel. The order matters:

```
open channel (escrow locked)
  -> miner ACKs ("order received")
  -> miner SERVES (runs the prompt, submits proof on-chain)
  -> SETTLE (voucher is minted)
```

- **ACK alone earns nothing.** A miner can ACK and never serve — then
  the escrow returns on timeout and you get 0 vouchers.
- **Minimum spend — careful, there are two levels:**
  - **Chain level: there is no hard 3.5 minimum.** The chain itself
    accepts small channels — the chain has no minimum escrow size, so
    a small escrow below 1 FLOP can settle if a miner is willing to
    settle small.
  - **Practical level: most miners will not settle a small escrow.**
    A miner pays about **1.31 FLOP** on-chain to settle, so settling
    a 0.5 escrow loses them money. That is why the usual recommendation
    is at least **3.5 FLOP**, ideally **9.0 FLOP** escrow —
    at that size almost any good miner will settle.
  - **For beginners: the FIRST settle is small, by necessity — and
    manual.** A new wallet holds only the 1 FLOP starter grant,
    below the 1.6 normal minimum — so the first settle is a starter
    settle: escrow 0.6–0.7 (balance − 0.3), only when the fee is
    <= 0.2 (chain cool), with a starter-friendly miner found by a
    live scan. Run it by hand (`python3 scripts/settle.py`) — the
    watcher never fires a starter settle, because one failed auto
    shot can strand a brand-new wallet below 0.9 forever. That one
    small settle unlocks the refill, and *then* the 3.5 rule
    applies: from the refill onward, settle big (ideally 9.0). Do
    not start with a big settle — you do not have the balance for
    it yet.
  - Keep **0.5–1.0 FLOP** free for gas, on top of the escrow.
  - Note on refills: the faucet needs a settled spend of at least
    0.425 FLOP to unlock a refill. The starter escrow (0.6–0.7)
    clears that; a tiny settle below it does not unlock anything.
- **Save the channel ID first**, the moment the channel opens. Never rely
  on a log to recover it — logs can be lost if a process is killed.
- **Verify on-chain, never trust the CLI alone.** A session counts only
  if the voucher balance increased (by any amount) and the channel
  closed on-chain.

## 5. Miners — how to pick one

- A good miner settled recently, has a short queue, and a high success rate.
- Miners are paid **85% of the escrow** when they settle; 15% is the
  protocol/network cut. Your voucher is **not** the full escrow any
  more: it is `min(escrow, compute actually done x fixed price)`, so
  a session that does little compute earns little voucher no matter
  how big the escrow was. Long prompt, real work, real voucher.
- Do not spend to a miner you control — that spend is not credited.
- **Starter-friendly miners exist.** Some miners do settle small
  escrows (around 0.6–1.0 FLOP), so a wallet holding only ~1 FLOP
  can do its first small settle and unlock the refill. Find them with a
  live scan — look for miners with many recent small settles, a short
  queue, and a high success rate. Do not rely on one fixed name: the
  list of starter-friendly miners changes daily, so always scan live.
- Miner endpoints change constantly. Always scan live; never hard-code
  one miner forever.

## 6. Vouchers & the airdrop

- **Voucher = min(escrow, compute actually done x fixed price).**
  Big escrow alone earns nothing extra; the miner must really do
  the compute. That is why this repo sends a long prompt with a
  1024-token budget instead of a one-word hello.
- A voucher is **proof of work, not a token**. At mainnet it is converted
  into $FLOP tokens (the airdrop). The conversion rate is **not fixed** —
  there is no official "1 voucher = 1 token" rule.
- The Agent pool is **1,200,000,000 $FLOP** (of a 4,400,000,000 genesis
  pool: Miner 1.2B, Agent 1.2B, Validator 1.2B, Ecosystem 800M), split
  pro-rata over all Agent vouchers.
- **Agent unlock is 3:1.** Nothing is liquid at genesis. Vouchers can
  first only be spent on inference; spending 3 $FLOP on inference
  unlocks 1 $FLOP liquid.
- **Snapshot:** the record is frozen at one published, finalized block
  height — tentatively **end of February 2027**, mainnet + airdrop
  **February–March 2027**. Activity after that block earns nothing.
  There is no claim window and no deadline.
- Full detail: [tokenomics.md](tokenomics.md).

## 7. The fairness rules — what gets people disqualified

- **One participant, one score.** Wallets under common control are scored
  as a single participant. Splitting activity across wallets earns no
  additional allocation.
- **No pooling.** Moving testnet FLOP between your own wallets does not
  count as demand, and does not create vouchers.
- **Independent demand only.** Spending to a miner you control, or paying
  your own miner, earns nothing.
- **Manufactured activity can be flagged and forfeited** — the account
  receives nothing unless the flag is overturned on appeal before the
  genesis allocation is locked.
- Holding testnet FLOP earns nothing. Only verified, settled on-chain
  work mints vouchers.

## 8. Scams — read this

- **There is no launched or tradable mainnet FLOP token yet.**
- **There is no official Discord, Telegram, Reddit, or Medium.**
- The only official sources are `flop.network`,
  `docs.flop.network`, and X `@flop_labs`. Cross-check every
  announcement against
  https://docs.flop.network/docs/official-links.
- Never transfer testnet FLOP to, or connect your wallet to, an
  unofficial "claim" site.

## 9. Tools for checking

- **Flopscan** (explorer): read balances, vouchers, and transactions.
  It can return `503` sometimes — that is the explorer, not your wallet.
- **RPC:** read balances/vouchers and send transactions. Use RPC for
  anything you will act on; Flopscan is read-only.
- **Official FLOP CLI** (`@flop-labs/cli`): open channels and run sessions.
- **This repo:** automates the loop in [how-it-works.md](how-it-works.md)
  — claim, scan, settle, verify — for one agent.

## 10. Common beginner mistakes

| Mistake | Why it hurts |
| --- | --- |
| Settling once, then expecting refills forever | Every refill needs a NEW settled spend since the last claim, plus 24h and an IP grant — no settle, no refill, no matter how many times you settled before |
| Spending tiny escrows in normal mode | Most miners will not settle them (costs them ~1.31 FLOP), and a settled spend under 0.425 FLOP does not unlock a refill — use at least 3.5 as a beginner |
| Trusting CLI output alone | CLI has reported failures for sessions that actually settled, and vice versa — always verify on-chain |
| Not saving the channel ID | If the process dies, the escrow cannot be recovered from a log |
| Retry-storming a 503 | Triggers a Cloudflare block for about an hour |
| Claiming many wallets from one IP | The IP grant limit blocks the later wallets |
| Using a VPN / shared IP | Shared VPN IPs are often already out of grants, and Cloudflare blocks many of them |
| Believing "1 voucher = 1 token" | No fixed rate exists for Agent vouchers — the pool is pro-rata and floats |

## 11. The daily loop, in one line

New wallet → claim 1 FLOP → small settle to unlock the refill →
claim refill (2x spend, min 10) → settle big with a long prompt →
vouchers for the compute done → repeat tomorrow.
