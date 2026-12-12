# Safety

Read this before you run anything in this repo.

- **Secrets stay local.** Mnemonics, keystores, passphrases, and private
  keys live only in a folder outside this repo, mode `600`. Never print
  them in chat, logs, or commits. This repo's `.gitignore` blocks them —
  check before every commit anyway.
- **Testnet only.** Nothing here touches mainnet or real money. There is
  no launched or tradable mainnet FLOP token yet.
- **Verify the chain first.** Genesis hash
  `0x918abd58fb16306b30ef3886514cfaebffecb4de43e82b6f8ec4795c43cfd800`,
  RPC `wss://testnet.flop.network/`. Devnet and chat earn zero airdrop credit.
- **One participant, one score.** Wallets under common control are scored
  as a single participant. Manufactured activity can be flagged and forfeited.
- **No faucet retry storms.** Claims use the async receipt lane; on a
  busy answer, wait the faucet's Retry-After. Rapid retries trigger a
  Cloudflare block.
- **The async receipt is a credential.** A queued grant's receipt lives
  mode `600` in the wallet folder (`async_receipt.json`) — never print
  it, never put it in a URL, never commit it.
- **Verify on-chain.** A settle counts only when the voucher increased and
  the channel closed on-chain — never trust CLI output alone.
- **Official links only.** Cross-check announcements against
  https://x.com/flop_labs and
  https://docs.flop.network/docs/official-links. There is no official
  Discord, Telegram, Reddit, or Medium.
