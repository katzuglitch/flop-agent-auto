#!/usr/bin/env bash
# watch.sh — the watcher (hook) for flop-agent-auto.
#
# Who does what (read this first — it is the design of the whole repo):
#   cron + THIS script execute. The AI agent only reports.
#   Cron calls this script every 15 minutes. This script decides, on
#   its own, whether to run faucet.py and settle.py, runs them, and
#   writes one log line per run to logs/watch.log. No AI agent is in
#   the loop: the system keeps working even if the agent is offline,
#   and the agent can never fire a shot by mistake — only this script
#   and the guards inside faucet.py / settle.py can.
#   The agent's job is only to read logs/watch.log and tell the user
#   what happened: PAID, SETTLED, a fee-guard abort, a 429. On an
#   idle run (503 busy, PENDING, COOLDOWN, SKIP, TOTAL_FAIL) it
#   stays silent.
#
# What one run does, in order:
#   1. Stop file? If logs/STOP (or logs/settle/STOP) exists, do
#      nothing and log STOP. The stop file is the kill-switch: the
#      USER creates it by hand to pause everything
#      (touch logs/STOP) and deletes it by hand to resume
#      (rm logs/STOP). Scripts only ever READ it.
#   2. Already running? If another watch.sh is still going (a settle
#      can take up to ~25 minutes), log SKIP and exit — cron fires
#      every 15 minutes, so overlap is normal, not an error.
#   3. Faucet: one quick check of /limits (one curl, silent if the
#      faucet is down), then faucet.py once. faucet.py claims on the
#      async receipt lane: it polls the grant status itself, saves
#      the receipt if the grant is still queued (exit code 2 =
#      PENDING, a handled outcome), and resumes that receipt on the
#      next run before claiming again. After a PAID grant it stays
#      silent for 24h + a 10 minute buffer (exit code 3 = COOLDOWN,
#      no request sent). It never retries a 429.
#   4. Settle: settle.py --check-only reads the balance (read-only,
#      no scan, no fee estimate, nothing signed). Only if the wallet
#      can shoot in NORMAL mode (free >= 1.6) does it run settle.py
#      once. Starter mode (0.9 <= free < 1.6) is MANUAL by design
#      and the watcher never fires it: one failed auto starter shot
#      can strand a brand-new wallet below 0.9 forever (fee spent,
#      no settled spend, no refill). The user runs settle.py by hand
#      once for the first settle; after that the loop runs in normal
#      mode. settle.py itself refuses a locked escrow, enforces the
#      fee guard, scans miners live, and verifies the settle
#      on-chain — this script does not duplicate any of that, it
#      just reads the verdict.
#
# Exit code is always 0 for a handled outcome (PAID, NOT PAID, 503,
# 429, SKIP, TOTAL_FAIL, FEE GUARD, STOP, SETUP). Cron must not send
# error mail for a normal busy day. Exit code 2 means only a usage
# error (bad flags).
#
# Logs: one line per run in logs/watch.log, with a timestamp:
#   2026-12-05 09:15:00 UTC FAUCET PAID tx=0x... | SETTLE SKIP free=0.4
# Full output of each script run goes to logs/watch-<date>.out (kept
# for debugging, git-ignored like everything under logs/).
# Never printed here: a mnemonic, seed, or keystore password. The
# scripts never print them either; the log may hold a public wallet
# address or a tx hash, which is why logs/ is git-ignored.
#
# Usage:
#   bash scripts/watch.sh [--env .env] [--dry-run] [--help]
#   --dry-run prints what it WOULD do (faucet dry-run + settle
#   --check-only) and signs/sends nothing.

set -u
umask 077

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
LOG_DIR="$REPO_DIR/logs"
LOG_FILE="$LOG_DIR/watch.log"
LOCK_DIR="$LOG_DIR/watch.lock"
STOP_FILE="$LOG_DIR/STOP"
STOP_FILE_ALT="$LOG_DIR/settle/STOP"
ENV_FILE="$REPO_DIR/.env"
DRY_RUN=0

usage() {
    sed -n '2,30p' "$0"
    echo "Usage: bash scripts/watch.sh [--env PATH] [--dry-run] [--help]"
    echo "  --env PATH   .env file to use (default: .env in the repo root)"
    echo "  --dry-run    show what it would do; sign/send nothing"
    echo "  --help       show this help"
}

while [ $# -gt 0 ]; do
    case "$1" in
        --env) ENV_FILE="$2"; shift 2 ;;
        --env=*) ENV_FILE="${1#--env=}"; shift ;;
        --dry-run) DRY_RUN=1; shift ;;
        --help|-h) usage; exit 0 ;;
        *) echo "watch.sh: unknown flag: $1 (see --help)" >&2; exit 2 ;;
    esac
done

# Python: the repo venv first (setup.md installs it), system python
# second. Both must have substrate-interface (requirements.txt).
if [ -x "$REPO_DIR/.venv/bin/python" ]; then
    PY="$REPO_DIR/.venv/bin/python"
else
    PY="python3"
fi

# log LINE: one timestamped line to logs/watch.log, and to stdout in
# dry-run mode only (in a cron run, stdout is quiet — cron mail is
# for real crashes, not for a normal busy day).
log() {
    local line
    line="$(date -u '+%Y-%m-%d %H:%M:%S UTC') $*"
    mkdir -p "$LOG_DIR"
    printf '%s\n' "$line" >> "$LOG_FILE"
    if [ "$DRY_RUN" -eq 1 ]; then
        printf '%s\n' "$line"
    fi
}

# One line, truncated: the first informative line of a script's
# output, so the log stays one line per run.
first_line() {
    grep -v '^$' | head -n 1 | cut -c1-200
}

# The log directory must exist before anything else: the lock below
# is mkdir without -p, and on a fresh clone there is no logs/ yet —
# without this line the very first run would wrongly log SKIP.
mkdir -p "$LOG_DIR"

# --- 1. stop file (the kill-switch; the user owns it) ----------------------
if [ -f "$STOP_FILE" ] || [ -f "$STOP_FILE_ALT" ]; then
    log "STOP stop-file present ($STOP_FILE) — doing nothing. Remove it to resume."
    exit 0
fi

# --- lock: never run two watchers at once ----------------------------------
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    log "SKIP another watch.sh is still running — cron fires every 15 min, overlap is normal."
    exit 0
fi
trap 'rmdir "$LOCK_DIR" 2>/dev/null || true' EXIT

# --- setup sanity (handled, not fatal) --------------------------------------
# The .env check comes first (dry-run needs it too). The
# substrate-interface check comes AFTER the dry-run branch below: a
# dry-run with no wallet never imports it, so it must not stop at
# SETUP before showing the plan.
if [ ! -f "$ENV_FILE" ]; then
    log "SETUP no .env file ($ENV_FILE) — copy .env.example to .env first (see docs/setup.md)."
    exit 0
fi

if [ "$DRY_RUN" -eq 1 ]; then
    log "DRY-RUN would check /limits, run faucet.py --dry-run, then settle.py --check-only. Signing/sending nothing."
    "$PY" "$REPO_DIR/scripts/faucet.py" --env "$ENV_FILE" --dry-run 2>&1 | first_line | while IFS= read -r l; do log "DRY-RUN faucet: $l"; done
    CHECK_OUT="$("$PY" "$REPO_DIR/scripts/settle.py" --env "$ENV_FILE" --check-only 2>&1)"
    log "DRY-RUN settle: $(printf '%s' "$CHECK_OUT" | first_line)"
    DRY_MODE="$(printf '%s' "$CHECK_OUT" | grep -o 'mode=[a-zA-Z]*' | head -n 1 | cut -d= -f2)"
    if [ "$DRY_MODE" = "starter" ]; then
        log "DRY-RUN settle: starter mode — would SKIP (manual only, run settle.py by hand)"
    elif [ "$DRY_MODE" = "normal" ]; then
        log "DRY-RUN settle: normal mode — would run settle.py once"
    fi
    log "DRY-RUN done."
    exit 0
fi

if ! "$PY" -c "import substrateinterface" 2>/dev/null; then
    log "SETUP substrate-interface is missing — run: python3 -m venv .venv && .venv/bin/pip install -r requirements.txt"
    exit 0
fi

OUT_FILE="$LOG_DIR/watch-$(date '+%Y%m%d-%H%M%S').out"
SUMMARY=""

# --- 2. faucet: one /limits check, then faucet.py once -----------------------
LIMITS_OK=0
if curl -s -m 15 "https://faucet.flop.network/limits" -o /dev/null 2>/dev/null; then
    LIMITS_OK=1
fi

if [ "$LIMITS_OK" -eq 0 ]; then
    log "FAUCET-DOWN /limits unreachable — skipping the faucet claim this run, still checking settle."
    SUMMARY="FAUCET-DOWN"
else
    "$PY" "$REPO_DIR/scripts/faucet.py" --env "$ENV_FILE" > "$OUT_FILE.faucet" 2>&1
    FAUCET_RC=$?
    # ": PAID" (with the colon) is the success line "attempt 1: PAID".
    # A plain "PAID" would also match "NOT PAID" — that mistake would
    # log a failed claim as paid, so the colon matters.
    if grep -q ": PAID" "$OUT_FILE.faucet"; then
        TX="$(grep -o 'tx=[0-9a-zA-Z]*' "$OUT_FILE.faucet" | head -n 1)"
        SUMMARY="FAUCET PAID ${TX:-tx=?}"
    elif grep -qi "429\|ip_cooldown\|funded recently\|Too Many Requests" "$OUT_FILE.faucet"; then
        SUMMARY="FAUCET 429 $(grep -m 1 -i '429\|ip_cooldown\|funded' "$OUT_FILE.faucet" | cut -c1-120)"
    elif grep -qi "wallet folder\|WALLET_DIR\|ModuleNotFound\|No module" "$OUT_FILE.faucet"; then
        SUMMARY="SETUP faucet cannot run: $(first_line < "$OUT_FILE.faucet")"
        log "$SUMMARY"
        exit 0
    elif [ "$FAUCET_RC" -eq 2 ] || grep -q "PENDING" "$OUT_FILE.faucet"; then
        # Async grant still queued: the receipt is saved in the wallet
        # folder and the next run resumes it. Handled, not an error.
        SUMMARY="FAUCET PENDING grant queued — next run resumes the receipt"
    elif [ "$FAUCET_RC" -eq 3 ] || grep -q "COOLDOWN" "$OUT_FILE.faucet"; then
        # Local 24h + buffer cooldown after a PAID grant: faucet.py
        # sent nothing. Handled idle outcome, not an error.
        SUMMARY="FAUCET COOLDOWN $(grep -m 1 'COOLDOWN' "$OUT_FILE.faucet" | cut -c1-100)"
    elif grep -q "NOT PAID" "$OUT_FILE.faucet"; then
        if grep -q "503" "$OUT_FILE.faucet"; then
            SUMMARY="FAUCET NOT-PAID 503 busy — next run in 15 min"
        else
            SUMMARY="FAUCET NOT-PAID $(grep -m 1 'NOT PAID' "$OUT_FILE.faucet" | cut -c1-120)"
        fi
    else
        SUMMARY="FAUCET UNKNOWN rc=$FAUCET_RC — see $OUT_FILE.faucet"
    fi
fi

# --- 3. settle: check first (read-only), shoot only if eligible ------------
CHECK_OUT="$("$PY" "$REPO_DIR/scripts/settle.py" --env "$ENV_FILE" --check-only 2>&1)"
CHECK_RC=$?
# CHECK line looks like: CHECK free=10.6 voucher=9.0 mode=normal escrow=9.0
FREE="$(printf '%s' "$CHECK_OUT" | grep -o 'free=[0-9.]*' | head -n 1 | cut -d= -f2)"
MODE="$(printf '%s' "$CHECK_OUT" | grep -o 'mode=[a-zA-Z]*' | head -n 1 | cut -d= -f2)"

if [ "$CHECK_RC" -ne 0 ] || [ "$MODE" = "STOP" ] || [ -z "$MODE" ]; then
    if [ -n "$FREE" ] && [ "$MODE" = "STOP" ]; then
        SUMMARY="$SUMMARY | SETTLE SKIP free=${FREE} (< 0.9, need a refill first)"
    else
        SUMMARY="$SUMMARY | SETTLE SKIP check failed: $(printf '%s' "$CHECK_OUT" | first_line)"
    fi
    log "$SUMMARY"
    exit 0
fi

# Starter mode is MANUAL by design: the watcher never fires it. One
# failed auto starter shot can strand a brand-new wallet below 0.9
# forever (fee spent, no settled spend, no refill unlocked). Run
# settle.py by hand once for the first settle — after that the loop
# runs in normal mode on its own.
if [ "$MODE" = "starter" ]; then
    SUMMARY="$SUMMARY | SETTLE SKIP starter mode free=${FREE} — manual only, run settle.py by hand"
    log "$SUMMARY"
    exit 0
fi

"$PY" "$REPO_DIR/scripts/settle.py" --env "$ENV_FILE" > "$OUT_FILE.settle" 2>&1
if grep -q "=== RESULT: SETTLED ===" "$OUT_FILE.settle"; then
    SUMMARY="$SUMMARY | SETTLE SETTLED mode=$MODE free=${FREE}"
elif grep -q "TOTAL_FAIL" "$OUT_FILE.settle"; then
    if grep -q "FEE GUARD" "$OUT_FILE.settle"; then
        SUMMARY="$SUMMARY | SETTLE TOTAL_FAIL fee-guard aborted every miner — try again later"
    else
        SUMMARY="$SUMMARY | SETTLE TOTAL_FAIL no miner settled — try again later"
    fi
elif grep -q "NOT CONFIRMED" "$OUT_FILE.settle"; then
    SUMMARY="$SUMMARY | SETTLE NOT-CONFIRMED — escrow may still be locked, check logs/settle/"
elif grep -q "STOP:" "$OUT_FILE.settle"; then
    SUMMARY="$SUMMARY | SETTLE STOP $(grep -m 1 'STOP:' "$OUT_FILE.settle" | cut -c1-120)"
else
    SUMMARY="$SUMMARY | SETTLE UNKNOWN — see $OUT_FILE.settle"
fi

log "$SUMMARY"
exit 0
