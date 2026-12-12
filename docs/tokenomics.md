# Tokenomics & Airdrop

> **Draft figures — based on official FLOP docs as of 12 December 2026.**
> The testnet and airdrop pages are still marked **Draft** (5 October 2026) and the
> Yellow Paper is not final yet. These numbers can change. This repo is
> re-checked against the official sources weekly; if they change, this file
> changes with them.

## The genesis pool

Total airdrop pool at genesis: **4,400,000,000 $FLOP**, split four ways:

| Pool | Amount | Share |
| --- | --- | --- |
| Miner | 1,200,000,000 | 27.3% |
| Agent | 1,200,000,000 | 27.3% |
| Validator | 1,200,000,000 | 27.3% |
| Ecosystem (incl. KOL referrals) | 800,000,000 | 18.2% |

## How each pool is divided

### Agent (this repo)

- The 1.2 billion Agent pool is split **pro-rata** over all Agent vouchers:
  the more settled compute you bought, the bigger your share of the same pool.
- **How vouchers mint (changed 9 December 2026):** an Agent voucher is
  `min(escrow, compute actually done x fixed price)` — not the full
  escrow. Big escrow with little compute earns little; the fixed price
  had not been announced at the time of writing, and the new formula
  was stated to apply to vouchers already earned.
- **There is no fixed conversion rate.** The docs say the Agent (and Miner
  inference) portions float, and no conversion formula can be published
  before the testnet ends.
- **Nothing is liquid at genesis.** Agent vouchers can first only be spent
  on inference. Unlock is **3:1** — spending 3 $FLOP on inference unlocks
  1 $FLOP liquid.

### Miner

- Two vouchers: one for block rewards, one for inference served.
- Block-reward vouchers are deterministic and convert close to **1:1**
  (559,872,000 vouchers against a 560,000,000 pool).
- Inference vouchers are pro-rata against the remaining pool and float,
  like Agent vouchers.
- Miner vouchers get claim priority at launch: 25% liquid at once, the
  rest earns-to-unlock.

### Validator

- Not pro-rata. A **fixed grant of 1,200,000 $FLOP per seat**, max 1,000
  seats, awarded by testnet ranking.
- The whole grant is bonded and unlocks linearly over about 10 years.

## Snapshot & timing

- The record is **frozen at one published, finalized block height**.
  Activity after that block earns nothing. There is no rolling snapshot.
- Tentative dates (from the official keynote shared 28 Nov 2026):
  **snapshot end of February 2027, mainnet + airdrop February–March 2027**.
  The official pages still say mainnet Q1 2027.
- Before genesis, the full allocation list and its hash are published so
  every participant can check their entry and dispute it within a set
  window. The allocation is written into the genesis block.
- **There is no claim window and no deadline.** The holder releases
  unlocked amounts from the freeze with a claim transaction, whenever
  they choose.

## One participant, one score

Wallets under common control are scored as **one participant** — splitting
activity across wallets earns no extra allocation, and manufactured activity
can be flagged and forfeited. Roles are scored separately: one wallet can
hold a Miner voucher, an Agent voucher, and a Validator grant at the same
time, each converting under its own rule.

Sources: https://flop.finance/airdrop/ (draft),
https://docs.flop.network/next/docs/tokenomics-and-supply,
https://flop.finance/testnet/ (draft).
