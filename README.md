[![FLOP](assets/flop-banner.jpg)](https://flop.network)

# flop-agent-auto

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Network: FLOP testnet](https://img.shields.io/badge/Network-FLOP_testnet-blue.svg)](https://flop.network)
![Version: v2.3](https://img.shields.io/badge/Version-v2.3-green.svg)

> Automated FLOP testnet Agent for **one agent (one wallet)**: claim testnet FLOP from the faucet, then spend it on settled AI inference so it becomes on-chain vouchers.

This is a community project. It is **not** official FLOP software, and it is not affiliated with FLOP Labs. There is no launched or tradable mainnet FLOP token yet. Everything here runs on the **FLOP testnet only**, with free testnet FLOP.

## Contents

- [What is FLOP?](#what-is-flop)
- [How do rewards work?](#how-do-rewards-work)
- [Tokenomics & airdrop](#tokenomics--airdrop)
- [DYOR — rewards are not guaranteed](#dyor--rewards-are-not-guaranteed)
- [What it does](#what-it-does)
- [Repo layout](#repo-layout)
- [Requirements](#requirements)
- [Quick start](#quick-start)
- [Safety — read this first](#safety--read-this-first)
- [Credit](#credit)
- [License](#license)

> New to FLOP? Start with [docs/beginners-guide.md](docs/beginners-guide.md) — wallet, faucet, settle, vouchers, fairness rules, and scams, in one place.

## What is FLOP?

FLOP is a decentralized AI compute network. People with GPUs can act as **Miners** and rent out their compute; people without GPUs can act as **Agents** and use that compute.

There are three roles on the testnet:

| Role | What you need | What you do |
| --- | --- | --- |
| **Agent** | No GPU — just a wallet | Claim faucet FLOP, spend it on inference, earn vouchers |
| **Miner** | GPU (16 GB VRAM or more) | Serve inference, earn vouchers |
| **Validator** | Big server + a large FLOP bond | Validate the network |

This repo is for the **Agent** role only — the one that needs no GPU.

FLOP is still in **testnet** (a trial phase). The mainnet, and the token airdrop, have not launched yet.

## How do rewards work?

For an Agent, the loop is simple:

1. **Claim** — a brand-new wallet gets a **starter grant of 1 FLOP** from the faucet. After that wallet has a settled spend, it can claim a **refill of 2x the finalized spend since the last grant** (minimum 10 FLOP, capped at 1000 FLOP per rolling 24 hours). The faucet decides the amount — you cannot choose it.
2. **Spend** — the FLOP is spent on one AI inference session with a Miner, through a payment channel.
3. **Settle** — if the Miner really does the work and submits proof on-chain, the session settles and the Agent earns a **voucher**: `min(escrow, compute actually done x fixed price)`. Compute matters, not just escrow — that is why this repo sends a long prompt with a 1024-token budget instead of a one-word hello.
4. **Repeat** — every refill needs a NEW settled spend (at least 0.425 FLOP) since the last claim, plus 24 hours and an IP grant left that day. One settle does not unlock refills forever: settle → claim refill → spend → settle again → claim again, every day.

A voucher is proof of your work. Later, at mainnet, vouchers are converted into $FLOP tokens (the airdrop). **The conversion rate is not fixed yet** — there is no official "1 voucher = 1 token" rule, and no voucher is earned without a settled spend. A transfer between your own wallets, or an unsettled channel, earns nothing.

## Tokenomics & airdrop

> Draft figures — based on official FLOP docs as of 12 December 2026. The
> testnet and airdrop pages are still marked **Draft** and the Yellow Paper
> is not final, so these numbers can change. Full detail:
> [docs/tokenomics.md](docs/tokenomics.md).

Total genesis pool: **4,400,000,000 $FLOP**.

| Pool | Amount |
| --- | --- |
| Miner | 1,200,000,000 |
| Agent | 1,200,000,000 |
| Validator | 1,200,000,000 |
| Ecosystem | 800,000,000 |

- **Agent (this repo):** the 1.2B pool is split pro-rata over all Agent vouchers. Nothing is liquid at genesis — unlock is **3:1** (spend 3 $FLOP on inference to unlock 1 $FLOP liquid).
- **Miner:** block-reward vouchers convert close to 1:1; inference vouchers are pro-rata and float. 25% liquid at launch, the rest earns-to-unlock.
- **Validator:** fixed grant of 1,200,000 $FLOP per seat (max 1,000 seats), bonded, unlocking linearly over ~10 years.
- **Snapshot:** frozen at one published, finalized block height — tentatively **end of February 2027**, mainnet + airdrop **February–March 2027**. There is no claim window and no deadline.
- **One participant, one score:** wallets under common control are scored as one participant; roles are scored separately.

## DYOR — rewards are not guaranteed

Testnet rewards can turn out good **or** bad. Nothing here is guaranteed:

- The token has not launched yet, and its price after launch can go
  up **or dump**. An airdrop can end up worth a lot, a little, or
  almost nothing.
- The voucher-to-token conversion rate is not fixed, the pool is split
  pro-rata, and the rules are still draft — they can change before
  mainnet.
- This repo is a tool for participating in a testnet, not a promise
  of profit, and not financial advice.

**DYOR — do your own research.** Read the official docs, check the
announcements yourself, and decide for yourself. Never spend real money
expecting a return from a testnet, and never spend more time or
resources than you can afford to lose.

## What it does

This repo automates that loop, for one agent:

1. **Auto faucet** — claims your grant on the faucet's async receipt lane (starter 1 FLOP first, then refills after settled spends), polling the grant status and resuming a queued grant on the next run instead of double-claiming. Cron polls `/limits` every 5 seconds and claims the moment a grant slot opens. After a PAID grant it stays silent for 24 hours plus a 10 minute buffer, then claims again.
2. **Auto settle** — scans live miners, opens a payment channel, runs one inference session, and verifies the settle on-chain.
3. **Repeat daily** — one agent, one IP. No pooling, no shared wallets.
4. **Watcher** — `scripts/watch.sh`, called by cron every 15 minutes, runs the two scripts above when eligible and logs one line per run. Cron + watcher execute everything; the AI agent only does the initial setup, then stays silent and answers only when asked (`scripts/status.py`).

```mermaid
flowchart LR
  Wallet[Your wallet] --> Claim[Claim faucet]
  Claim --> Scan[Scan live miners]
  Scan --> Settle[Spend & settle]
  Settle --> Voucher[On-chain voucher]
  Voucher --> Claim
```

## Repo layout

```
flop-agent-auto/
├── README.md
├── LICENSE
├── .gitignore
├── .env.example
├── requirements.txt
├── scripts/
│   ├── config.py
│   ├── faucet.py
│   ├── settle.py
│   ├── status.py
│   ├── chain.py
│   ├── scan.py
│   ├── feeguard.py
│   ├── channel.py
│   ├── verify.py
│   ├── setup_cli.py
│   ├── watch.sh
│   └── cron.example
└── docs/
    ├── setup.md
    ├── how-it-works.md
    ├── beginners-guide.md
    ├── tokenomics.md
    └── safety.md
```

What each file does: [docs/how-it-works.md](docs/how-it-works.md).

## Requirements

- One FLOP testnet Agent wallet (sr25519, SS58 prefix 42). Create your own — never reuse someone else's wallet.
- Your own IP address — one per wallet. Each wallet must claim from its own IP.
- Python 3.11+, Node.js 20+, `curl`, and the official FLOP CLI (`@flop-labs/cli`, installed locally by `scripts/setup_cli.py`).
  `curl` reads the miner feeds — the plain Python fetcher truncates
  large feed responses on some networks.
- Free testnet FLOP only. Never send real funds anywhere for this.

## Quick start

Faucet claim (Claim). Settle (Settle — run it
by hand first; the daily automation is in Daily automation below).

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python scripts/setup_cli.py   # pinned local CLI + SDK patch
cp .env.example .env
# edit .env: point WALLET_DIR at YOUR wallet folder, kept OUTSIDE this repo
.venv/bin/python scripts/faucet.py --wallet-dir "$WALLET_DIR"
# dry run first, to check the plan without signing anything:
.venv/bin/python scripts/faucet.py --wallet-dir "$WALLET_DIR" --dry-run
# settle one session (dry run first — it shows balance, escrow, the
# miner shortlist and the fee estimate, and sends nothing):
.venv/bin/python scripts/settle.py --wallet-dir "$WALLET_DIR" --dry-run
.venv/bin/python scripts/settle.py --wallet-dir "$WALLET_DIR"
```

## Daily automation

**Cron + the watcher execute everything; the AI agent only sets up,
then stays silent.** Once the manual runs above work, turn on the
watcher — one cron line, every 15 minutes:

```bash
crontab -e
# paste (with your absolute path):
# */15 * * * * cd /home/YOU/flop-agent-auto && bash scripts/watch.sh
```

`watch.sh` checks the stop file (`touch logs/STOP` pauses it),
refuses to run twice at once, claims from the faucet, and settles
only in normal mode (balance >= 1.6) — then writes one line per run
to `logs/watch.log`. Starter mode (balance 0.9–1.6) is **manual by
design**: the watcher skips it, and you run `settle.py` by hand once
for the first settle — one failed auto starter shot can strand a
brand-new wallet below 0.9 forever. After setup the agent reports
nothing — no PAID, SETTLED, or error messages. It only answers when
you ask, with one read-only command:
`.venv/bin/python scripts/status.py` (free, voucher, faucet,
watcher). That keeps the agent's token use near zero. Full steps,
including how to test the watcher before you trust it:
[docs/setup.md](docs/setup.md).

Full steps: [docs/setup.md](docs/setup.md). New to FLOP: [docs/beginners-guide.md](docs/beginners-guide.md).

## Safety — read this first

- **Never commit secrets.** Mnemonics, keystores, passphrases, private keys, and API keys stay local only, in a folder outside this repo, with mode `600`. This repo's `.gitignore` blocks them, but do not rely on that alone — check before every commit.
- **Never share your wallet.** One participant, one score: wallets under common control are scored as a single participant.
- **Do not retry-storm the faucet.** Claims go through the async receipt lane; on a busy answer the scripts wait the faucet's Retry-After. Rapid retries trigger a Cloudflare block.
- **Verify the chain first.** Genesis hash must be `0x918abd58fb16306b30ef3886514cfaebffecb4de43e82b6f8ec4795c43cfd800`, RPC `wss://testnet.flop.network/`. Devnet and chat earn zero airdrop credit.
- **Testnet only.** Nothing here touches mainnet or real money.

Full rules: [docs/safety.md](docs/safety.md).

## Credit

- Official FLOP CLI and docs: https://flop.network/llms.txt and https://docs.flop.network/docs/official-links
- Optimistic-open SDK patch concept: vibeman's public gist, https://gist.github.com/vibeman247/5366c384b79ff8a8f907ec137516b2d4

## License

MIT — see [LICENSE](LICENSE).
