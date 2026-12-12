# Setup — from zero to a running Agent

> This guide is written so a stranger can follow it alone. A fresh
> clone must work by following this file only. If any step is missing
> or unclear here, the file is wrong — fix the file, not the user.

## Who does what

Before you install anything, know the split — it is the design of
this repo, and it never changes:

- **Cron + `scripts/watch.sh` execute.** Cron calls the watcher every
  15 minutes. The watcher decides whether to claim or settle, runs
  `faucet.py` / `settle.py`, and writes one log line per run to
  `logs/watch.log`. The system keeps working even if no AI agent is
  running at all.
- **The AI agent only reports.** It never fires a shot or a claim
  itself. It reads `logs/watch.log` and tells you what happened —
  PAID, SETTLED, a fee-guard abort, a 429 — and stays silent on idle
  runs (503 busy, PENDING, COOLDOWN, SKIP, TOTAL_FAIL). If you use an AI agent, see
  [If you use an AI agent](#if-you-use-an-ai-agent) below; the agent
  is a reporter, not the executor.

One agent, one wallet, one IP. Nothing here claims or settles for
more than one wallet, and nothing here pools or transfers FLOP
between wallets.

## 0. Before you start

You need:

- A computer that stays on (a laptop that sleeps will miss cron
  runs — that is fine, it just resumes when it wakes up).
- **Your own IP address.** The faucet grant limit is per IP —
  currently 3 grants per IP per day. Claim from your own home Wi-Fi
  if you can. Do not use public Wi-Fi, a shared school/office
  network, a commercial VPN, or a free proxy: their IPs are shared
  with thousands of strangers, the day's grant is usually already
  spent, and Cloudflare often blocks VPN IPs outright. See
  [beginners-guide.md](beginners-guide.md) for the full IP advice.
- About 30 minutes, and no real money. Everything here is FLOP
  testnet, with free testnet FLOP.

## 1. Install the tools

Python 3.11 or newer, Node.js 20 or newer, and `curl`:

```bash
python3 --version   # want 3.11 or newer
node --version      # want v20 or newer
curl --version      # any recent version
```

If any of them is missing, install it with your system package
manager (`apt`, `brew`, `winget` — whichever your computer uses),
then run the three checks again.

The official FLOP CLI is installed locally inside the repo in
step 3 (pinned version + a small SDK patch) — no global install,
and no `npx` cache that could silently lose the patch.

## 2. Get the code

```bash
git clone https://github.com/katzuglitch/flop-agent-auto.git
cd flop-agent-auto
```

> If you were given the folder another way (a zip, a USB stick),
> `cd` into it instead and skip the clone.

## 3. Install the dependencies (Python venv + local CLI)

Never install Python packages into your system Python — use a
virtual environment (a private folder of packages for this repo
only, created by one command):

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Check it worked:

```bash
.venv/bin/python -c "import substrateinterface; print('ok')"
```

That should print `ok`. (The `.venv/` folder is git-ignored; it
holds about 100 MB of libraries and is never uploaded.)

Then install the official FLOP CLI locally, with its SDK patch:

```bash
.venv/bin/python scripts/setup_cli.py
```

That installs the pinned CLI (`@flop-labs/cli@0.11.1`) into `cli/`
(git-ignored, recreated by the same command any time) and applies
the **optimistic-open patch** to its SDK. Without the patch, the
stock CLI can die at "open submission outcome unknown" before the
prompt is ever sent — escrow locked, miner never served, no
voucher. `settle.py` refuses to shoot with a missing or unpatched
CLI and names this setup command instead. Verify any time with:

```bash
.venv/bin/python scripts/setup_cli.py --check
```

## 4. Create your own wallet

Your wallet is an **sr25519** keypair. Create it with the official
FLOP CLI — never with an unofficial "claim" site. Pick a folder for
it **outside** this repo (for example `~/my-flop-wallet` — never
inside the repo, never in a cloud-synced folder):

```bash
mkdir -p ~/my-flop-wallet
chmod 700 ~/my-flop-wallet
```

Choose a strong password and keep it somewhere safe (a password
manager, not a chat message). Then generate the wallet. The command
prints the address and the 24-word mnemonic — **write the mnemonic
down on paper, or save it straight into the file below, and never
show it to anyone or paste it anywhere**:

```bash
export FLOP_KEYSTORE_PASS='choose-a-strong-password-here'
cli/node_modules/.bin/flop keys generate \
  --type sr25519 \
  --out ~/my-flop-wallet/keystore.json \
  --password-env FLOP_KEYSTORE_PASS \
  --show-secret
```

The output looks like this (yours will be different):

```text
  address   YOUR_WALLET_ADDRESS_HERE
  name      flop-key
  type      sr25519
  keystore  /home/YOU/my-flop-wallet/keystore.json
  mnemonic  word1 word2 word3 ... (24 words)
```

Now put the four files in place, all mode `600` (readable only by
you), in that folder:

```bash
# 1. mnemonic.txt — the 24 words, exactly as printed, one line.
#    Type them in yourself (or paste them once, then clear your
#    clipboard). This is the master key: lose it or leak it and the
#    wallet is gone.
printf '%s\n' 'word1 word2 word3 ... word24' > ~/my-flop-wallet/mnemonic.txt

# 2. address.txt — the address from the output above.
printf '%s\n' 'YOUR_WALLET_ADDRESS_HERE' > ~/my-flop-wallet/address.txt

# 3. keystore.pass — the same password you used above.
printf '%s\n' 'choose-a-strong-password-here' > ~/my-flop-wallet/keystore.pass

# 4. keystore.json — already created by the generate command.

chmod 600 ~/my-flop-wallet/mnemonic.txt ~/my-flop-wallet/address.txt \
  ~/my-flop-wallet/keystore.json ~/my-flop-wallet/keystore.pass
ls -l ~/my-flop-wallet
```

You should see exactly four files. Unset the password from your
shell when you are done, so it does not sit in the environment:

```bash
unset FLOP_KEYSTORE_PASS
```

> Never reuse someone else's wallet, never share these four files,
> and never commit them — `.gitignore` blocks them, but do not rely
> on that alone. Back the mnemonic up offline (paper, in a safe
> place). If you lose it, no one can recover the wallet.

## 5. Configure the repo

```bash
cp .env.example .env
```

Edit `.env` and point `WALLET_DIR` at your wallet folder:

```text
WALLET_DIR=/home/YOU/my-flop-wallet
```

Use the **absolute** path (starting with `/home/...`), not a
relative one — cron runs from no particular folder, so a relative
path will break under cron even though it works by hand. Leave the
other values alone for now: the defaults are the safe ones (fee
guard 0.3 normal / 0.2 starter, escrow buffer 1.0 normal / 0.3
starter, 4 faucet tries at 30 seconds). Never commit `.env`.

## 6. Dry-run first — sign/send nothing

```bash
.venv/bin/python scripts/faucet.py --dry-run
.venv/bin/python scripts/settle.py --dry-run
```

Both should exit `0` and print a plan. The faucet dry-run shows
the wallet folder, the faucet URL, and the attempts. The settle
dry-run shows the escrow table (for example: balance 1.0 → escrow
0.7 starter; balance 10.6 → escrow 9.0 normal), the fee guard, and
the miner-scan rules. If either one prints a warning about the
wallet folder, fix `WALLET_DIR` in `.env` before going on.

## 7. Claim once, by hand

```bash
.venv/bin/python scripts/faucet.py
```

What you should see:

Claims go through the faucet's **async receipt lane**: the script
submits the claim, then polls the grant status until it lands.

- `PAID tx=0x...` — success. A brand-new wallet gets a starter
  grant of **1 FLOP**.
- `PENDING` — the grant is queued. The receipt is saved in your
  wallet folder (mode `600`, never printed) and the next run
  resumes polling it before claiming again — so a queued grant is
  never double-claimed. Exit code 2; this is not a failure.
- `COOLDOWN` — this wallet already got a grant less than 24 hours
  ago. The script records the PAID time and stays silent (no
  request at all) until 24 hours plus a 10 minute buffer have
  passed, then claims again. Exit code 3; handled, not a failure.
- Busy answers (`503`, "capacity full", daily cap) — a queue is
  full. That is not your fault. The script waits the faucet's
  Retry-After and retries with the correct nonce by itself.
- `429` — this IP already got its grants today (faucet) or is
  temporarily blocked (Cloudflare). The script stops — never retry
  a 429 in a loop. Wait ~24 hours (faucet) or ~1 hour (Cloudflare),
  or claim from a different IP.

Check the result on-chain (never trust a script's word alone):
open `https://testnet.flopscan.io` and look up your address — the
free balance should have grown by the grant.

## 8. Settle once, by hand

This step is **manual by design, and it stays manual**: the watcher
never fires a starter settle. A brand-new wallet holds only 1 FLOP,
and one failed auto starter shot can strand it below 0.9 forever
(fee spent, no settled spend, no refill). So the first settle is
yours to run, once, when the dry-run looks right.

Only when the faucet gave you FLOP. First check the plan for your
real balance (read-only — this one does the live miner scan and a
fee estimate, but still signs and sends nothing):

```bash
.venv/bin/python scripts/settle.py --dry-run
```

Then, only if the dry-run looks right (an escrow, miners passing
the scan, a fee estimate inside the guard), run it once:

```bash
.venv/bin/python scripts/settle.py
```

What you should see:

- `=== RESULT: SETTLED ===` — the voucher balance grew (by
  min(escrow, compute x fixed price), not necessarily the full
  escrow), the channel closed, and a settle transaction exists.
  That one settle unlocks the refill (after 24 hours).
- `FEE GUARD` — the estimated fee was above the guard (0.3 normal,
  0.2 starter) or could not be estimated. Nothing was sent. Wait
  and try again later; the fee is chain-wide, not the miner's
  fault. When the network is congested the fee explodes — a shot
  then is not worth it.
- `TOTAL_FAIL` — every miner that passed the scan failed or was
  blocked by the fee guard. Nothing was settled; the FLOP is still
  in the wallet. Try again in about 30 minutes.
- `NOT CONFIRMED` — the chain did not confirm a settle after a
  re-check. Read the line underneath it: it says whether the
  escrow is still locked in the channel or has returned. A locked
  channel past its deadline is expired automatically (escrow
  refunded); before the deadline the script says when recovery
  becomes possible. Do not shoot again until the escrow is back.
- If the CLI fails on the keystore, check `keystore.pass` first —
  the setup check only confirms the files exist, not that the
  password inside is the right one.

Check the result on-chain: on Flopscan, your voucher balance
should have grown, and the channel should be Closed
with a settle transaction. A starter wallet (1 FLOP) settles a
small escrow first (0.6–0.7) — that one small settle is what
unlocks the refill; the big settles (ideally 9.0) come after the
refill, not before. See
[beginners-guide.md](beginners-guide.md) for the whole loop.

## 9. Turn on the daily automation

Only after steps 7 and 8 worked by hand. The automation is
`scripts/watch.sh`, run by cron every 15 minutes:

```bash
crontab -e
```

Paste this line (with **your** absolute path — cron has no working
directory, so a relative path will not work):

```text
*/15 * * * * cd /home/YOU/flop-agent-auto && bash scripts/watch.sh
```

Save and quit. Do **not** add `>> logs/watch.log` to the line:
`watch.sh` already writes its own log, and a second redirect would
log every run twice. With no redirect, cron only mails you if
`watch.sh` itself crashes — a normal busy day is quiet, by design.

What happens now, every 15 minutes, with no one watching:

1. `watch.sh` checks the stop file (see below). If it exists, it
   does nothing.
2. It refuses to run twice at once (a settle can take up to ~25
   minutes, so a cron fire landing mid-settle logs `SKIP` — normal,
   not an error).
3. It runs `faucet.py --watch`: poll `/limits` every 5 seconds
   for up to 12 minutes and claim the moment `pendingGrants`
   drops (a slot opened) or the queue is low — otherwise claim
   once at the end of the window. During the 24h cooldown it
   sends nothing at all.
4. It runs `settle.py --check-only` (read-only balance check). Only
   if the wallet can shoot in **normal mode** (free >= 1.6) does it
   run `settle.py` once. Starter mode (free 0.9–1.6) is **manual
   only** — the watcher logs `SETTLE SKIP starter mode — manual
   only` and does nothing; you run `settle.py` by hand for that.
   `settle.py` itself recovers a stuck channel past its deadline
   (never shoots over a locked escrow), enforces the fee guard,
   scans miners live, and verifies on-chain.
5. It writes **one line** to `logs/watch.log`, for example:

```text
2026-12-05 09:15:00 UTC FAUCET PAID tx=0x... | SETTLE SKIP free=0.4
2026-12-05 09:30:00 UTC FAUCET PENDING grant queued — next run resumes the receipt | SETTLE SKIP free=0.4
2026-12-05 10:00:00 UTC FAUCET 429 ip_cooldown — retry ... | SETTLE SETTLED mode=normal free=10.6
```

Check it any time with:

```bash
tail -n 20 logs/watch.log
```

### Stop it

- **Pause now, keep cron installed:** `touch logs/STOP`. The
  watcher sees the stop file and does nothing. Resume with
  `rm logs/STOP`. Scripts only ever *read* this file — only you
  create or delete it.
- **Remove it for good:** `crontab -e`, delete the line, save,
  quit.

### Test the watcher first (no claim, no settle)

```bash
bash scripts/watch.sh --dry-run
```

That prints what it would do (faucet dry-run + settle
`--check-only`) and signs/sends nothing. Also test the stop file
before you trust it:

```bash
touch logs/STOP
bash scripts/watch.sh          # should log STOP and do nothing
rm logs/STOP
```

## 10. If you use an AI agent

Copy-paste this to your agent. It is the whole job — the agent
reports, it does not execute:

> You are my reporter for flop-agent-auto, not the executor. Never
> run faucet.py or settle.py yourself, and never fire a shot or a
> claim. Every 15 minutes, read logs/watch.log (cron + scripts/
> watch.sh do the actual claiming and settling). Tell me only when
> something worth knowing happened: FAUCET PAID, SETTLE SETTLED, a
> fee-guard abort, or a 429. Stay silent on idle runs (503 busy,
> PENDING, COOLDOWN, SKIP, TOTAL_FAIL). If logs/STOP exists, the system is
> paused by me — say so once and stay quiet until I remove it. If a
> run says SETUP or UNKNOWN, tell me the exact log line and what
> file I should check. Never ask me for my mnemonic, seed, or
> keystore password, and never print them.

If you have no AI agent, skip this section — cron + the watcher
already do the work, and `tail logs/watch.log` is your report.

## Test before you trust it

A fresh clone must work by following this file alone. If any step
is missing or unclear here, the file is wrong — fix the file, not
the user. That test was run during development: clone to an empty
folder, install into a fresh venv, run `scripts/setup_cli.py`
(install + patch + `--check`), run both `--dry-run`s, run
`watch.sh --dry-run` and the stop-file test. If you find a step that
does not work as written, that is a bug in this file — report it with
the exact command and the exact error.
