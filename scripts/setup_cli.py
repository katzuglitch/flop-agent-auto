#!/usr/bin/env python3
"""Install the official FLOP CLI locally and patch its SDK.

Why a local install instead of npx
    settle.py shoots through the official CLI. Running it via npx
    downloads it into a cache folder whose path changes between
    versions — and the SDK patch below would silently vanish on the
    next download. A pinned local install in cli/ (git-ignored)
    keeps the exact CLI this repo was tested with, patch included.

Why patch the SDK at all (the "optimistic open" patch)
    `session run --via force` computes the channel id, submits the
    force-open, then waits for confirmation. Over a slow RPC that
    confirmation can fail even though the open landed on-chain. The
    stock SDK then throws "open submission outcome unknown" and
    aborts BEFORE sending the prompt: the channel sits open, escrow
    locked, the miner never sees a turn, no voucher is earned.
    (Still true in the newest CLI at the time of writing.)

    The patch makes the SDK proceed optimistically with the
    pre-computed channel id when confirmation fails, then watch the
    chain for the channel to appear (up to 5 minutes). A genuinely
    failed open still fails cleanly — nothing is re-submitted, so
    there is no double spend. Concept from vibeman's public gist:
    https://gist.github.com/vibeman247/5366c384b79ff8a8f907ec137516b2d4

What this script does
    1. Writes cli/package.json pinning @flop-labs/cli@0.11.1 and
       runs `npm install` inside cli/.
    2. Applies the optimistic-open patch to the SDK's
       direct-session.js (three anchored edits; idempotent — safe
       to run again).
    3. Verifies the patch marker is present and the file parses
       (`node --check`).

    If the SDK code has changed so an anchor no longer matches,
    this script stops and says so instead of guessing. settle.py
    refuses to shoot with an unpatched CLI, so a failed setup can
    never silently burn escrow on the stock behaviour.

Usage
    .venv/bin/python scripts/setup_cli.py            # install + patch
    .venv/bin/python scripts/setup_cli.py --check    # verify only
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
CLI_DIR = REPO_DIR / "cli"
CLI_PACKAGE = "@flop-labs/cli"
CLI_VERSION = "0.11.1"
SDK_SESSION_JS = (
    CLI_DIR / "node_modules" / "@flop-labs" / "sdk"
    / "dist" / "compute-channel" / "direct-session.js"
)
CLI_BIN = CLI_DIR / "node_modules" / ".bin" / "flop"
PATCH_MARKER = "optimisticOpen"

# The three anchored edits. Each anchor must match exactly once in
# the stock SDK file; anything else means the SDK changed and a
# human must look before patching.
PATCH_EDITS: list[tuple[str, str]] = [
    (
        "    let channelId;\n"
        "    let expectedEnclave;\n"
        "    let ackDeadline;\n",
        "    let channelId;\n"
        "    let expectedEnclave;\n"
        "    let ackDeadline;\n"
        "    // Patched (optimistic open)\n"
        "    let optimisticOpen = false;\n",
    ),
    (
        "        let opened;\n"
        "        try {\n"
        "            opened = await rt.chain.forceOpen(open);\n"
        "        }\n"
        "        catch (cause) {\n"
        "            throw new DirectSessionError(\"open submission outcome unknown; "
        "retain the original intent and reconcile before retrying\", preparedId, { cause });\n"
        "        }\n"
        "        if (options.onPrepared && !u8aEq(opened.channelId, preparedId)) {\n"
        "            throw new DirectSessionError(\"opened channel differs from the "
        "persisted intent\", preparedId);\n"
        "        }\n"
        "        channelId = opened.channelId;\n"
        "        ackDeadline = opened.ackDeadline;\n",
        "        let opened;\n"
        "        try {\n"
        "            opened = await rt.chain.forceOpen(open);\n"
        "        }\n"
        "        catch (cause) {\n"
        "            // Patched (optimistic open): the submission may have landed even though\n"
        "            // confirmation failed over a slow RPC. Proceed with the pre-computed\n"
        "            // channel id; the ack loop snapshots the chain and fails cleanly if\n"
        "            // the channel is absent, so nothing is spent on a failed open.\n"
        "            opened = null;\n"
        "            optimisticOpen = true;\n"
        "        }\n"
        "        if (opened) {\n"
        "            if (options.onPrepared && !u8aEq(opened.channelId, preparedId)) {\n"
        "                throw new DirectSessionError(\"opened channel differs from the "
        "persisted intent\", preparedId);\n"
        "            }\n"
        "            channelId = opened.channelId;\n"
        "            ackDeadline = opened.ackDeadline;\n"
        "        }\n"
        "        else {\n"
        "            channelId = preparedId;\n"
        "            ackDeadline = undefined;\n"
        "        }\n",
    ),
    (
        "    try {\n"
        "        let opened;\n"
        "        for (;;) {\n"
        "            const { block, channel } = await rt.snapshot(channelId);\n"
        "            if (!channel)\n"
        "                throw new Error(\"opened channel missing from finalized state\");\n",
        "    try {\n"
        "        let opened;\n"
        "        // Patched (optimistic open): the channel may not be finalized yet when we\n"
        "        // start polling. Wait up to 5 minutes for it to appear before giving up.\n"
        "        const optimisticWaitUntil = optimisticOpen ? Date.now() + 300_000 : 0;\n"
        "        for (;;) {\n"
        "            const { block, channel } = await rt.snapshot(channelId);\n"
        "            if (!channel) {\n"
        "                if (optimisticOpen && Date.now() < optimisticWaitUntil) {\n"
        "                    await rt.pause();\n"
        "                    continue;\n"
        "                }\n"
        "                throw new Error(\"opened channel missing from finalized state\");\n"
        "            }\n"
        "            if (optimisticOpen && ackDeadline === undefined)\n"
        "                ackDeadline = channel.authoredOpenedAt + 600n;\n",
    ),
]


def cli_ready() -> tuple[bool, str]:
    """(ready, why-not): local CLI installed AND SDK patch present."""
    if not CLI_BIN.is_file():
        return False, f"local CLI not installed ({CLI_BIN} missing)"
    if not SDK_SESSION_JS.is_file():
        return False, f"SDK file missing ({SDK_SESSION_JS})"
    if PATCH_MARKER not in SDK_SESSION_JS.read_text(encoding="utf-8", errors="replace"):
        return False, "SDK optimistic-open patch missing"
    return True, ""


def install_cli() -> None:
    npm = shutil.which("npm")
    if npm is None:
        raise SystemExit("npm not found — install Node.js 20+ first (it brings npm).")
    CLI_DIR.mkdir(parents=True, exist_ok=True)
    package_json = {
        "name": "flop-agent-auto-cli",
        "private": True,
        "description": "Pinned local FLOP CLI for flop-agent-auto (see scripts/setup_cli.py).",
        "dependencies": {CLI_PACKAGE: CLI_VERSION},
    }
    (CLI_DIR / "package.json").write_text(
        json.dumps(package_json, indent=2) + "\n", encoding="utf-8"
    )
    print(f"installing {CLI_PACKAGE}@{CLI_VERSION} into {CLI_DIR} ...")
    result = subprocess.run([npm, "install", "--no-audit", "--no-fund"], cwd=CLI_DIR)
    if result.returncode != 0:
        raise SystemExit("npm install failed — see the output above.")
    if not CLI_BIN.is_file() or not SDK_SESSION_JS.is_file():
        raise SystemExit(
            "npm install finished but the CLI/SDK files are not where "
            "expected — the package layout may have changed. Stopping."
        )


def apply_patch() -> None:
    text = SDK_SESSION_JS.read_text(encoding="utf-8")
    if PATCH_MARKER in text:
        print("SDK patch: already applied (marker present), nothing to do.")
        return
    for index, (anchor, replacement) in enumerate(PATCH_EDITS, start=1):
        count = text.count(anchor)
        if count != 1:
            raise SystemExit(
                f"SDK patch anchor {index} matched {count} times (expected 1) "
                f"in {SDK_SESSION_JS}. The SDK code has changed — a human "
                "must re-check the patch before settle.py can shoot safely."
            )
        text = text.replace(anchor, replacement)
    SDK_SESSION_JS.write_text(text, encoding="utf-8")
    print("SDK patch: optimistic-open applied (3 edits).")


def verify() -> None:
    ready, why = cli_ready()
    if not ready:
        raise SystemExit(f"CLI setup incomplete: {why}. "
                         "Run: .venv/bin/python scripts/setup_cli.py")
    node = shutil.which("node")
    if node is None:
        raise SystemExit("node not found — install Node.js 20+ first.")
    result = subprocess.run([node, "--check", str(SDK_SESSION_JS)],
                            capture_output=True, text=True)
    if result.returncode != 0:
        raise SystemExit(f"patched SDK does not parse:\n{result.stderr}")
    print(f"CLI ready: {CLI_PACKAGE}@{CLI_VERSION} in {CLI_DIR}, "
          "optimistic-open patch present, SDK parses.")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Install the pinned FLOP CLI locally and patch its SDK.",
    )
    parser.add_argument("--check", action="store_true",
                        help="verify the local CLI + patch only; install nothing")
    args = parser.parse_args()
    if args.check:
        verify()
        return 0
    install_cli()
    apply_patch()
    verify()
    return 0


if __name__ == "__main__":
    sys.exit(main())
