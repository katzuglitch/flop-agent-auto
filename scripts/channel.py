"""Channel id watcher and the official CLI shot for flop-agent-auto.

The channel id is saved the moment the channel opens — a background
watcher reads ChannelOpened and ForceOpenRequested events straight
from the chain and writes logs/settle/channel-<tag>.id (fsync). The
CLI log is never the source of truth for the id. One inference
session runs with the official FLOP CLI, installed locally in cli/
with the SDK optimistic-open patch (scripts/setup_cli.py) — without
that patch the stock CLI can die at "open submission outcome
unknown" before the prompt is ever sent. The CLI verdict is a hint
only, never proof.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from pathlib import Path

# config.py and the sibling modules live next to this file.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import Settings  # noqa: E402

CLI_PACKAGE = "@flop-labs/cli@0.11.1"
CLI_TIMEOUT_SECS = 1500
# The prompt is deliberately LONG. Vouchers pay for compute actually
# done — min(escrow, compute x fixed price) — so a one-word answer
# earns almost nothing no matter how big the escrow is. A thorough
# explanation with a 1024-token budget makes the miner do real work.
PROMPT = (
    "Write a thorough and detailed explanation of how large language "
    "models work, covering the transformer architecture, "
    "self-attention mechanisms, tokenization, positional encoding, "
    "the training process, and inference, with concrete examples "
    "for each part."
)
MAX_TOKENS = 1024
MAX_DURATION_SECS = 1200

# The CLI lives in a pinned local install (cli/, git-ignored), not
# in an npx cache: the SDK optimistic-open patch must survive
# between runs. scripts/setup_cli.py installs and patches it.
REPO_DIR = Path(__file__).resolve().parent.parent
CLI_BIN = REPO_DIR / "cli" / "node_modules" / ".bin" / "flop"
SDK_SESSION_JS = (
    REPO_DIR / "cli" / "node_modules" / "@flop-labs" / "sdk"
    / "dist" / "compute-channel" / "direct-session.js"
)


def local_cli() -> str:
    """Path to the patched local CLI, or stop with the setup command.

    Fail closed: shooting with a missing or unpatched CLI risks the
    stock "open submission outcome unknown" death — escrow locked,
    prompt never sent. Better to stop and say exactly what to run.
    """
    if not CLI_BIN.is_file():
        raise SystemExit(
            "local FLOP CLI not installed. Run the one-time setup:\n"
            "  .venv/bin/python scripts/setup_cli.py"
        )
    try:
        patched = "optimisticOpen" in SDK_SESSION_JS.read_text(
            encoding="utf-8", errors="replace"
        )
    except OSError:
        patched = False
    if not patched:
        raise SystemExit(
            "local FLOP CLI is installed but its SDK optimistic-open "
            "patch is missing. Re-run the setup:\n"
            "  .venv/bin/python scripts/setup_cli.py"
        )
    return str(CLI_BIN)

# --- channel id: saved the moment the channel opens --------------------------


def save_channel_record(out_dir: Path, tag: str, record: dict) -> Path:
    """Write the channel id file atomically (tmp + fsync + replace)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"channel-{tag}.id"
    tmp = out_dir / f".channel-{tag}.id.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, target)
    try:
        dir_fd = os.open(out_dir, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass
    return target


class ChannelWatcher(threading.Thread):
    """Watch the chain for our channel-open event and save the id.

    Runs in the background while the CLI runs, reading events
    straight from the chain — independent of the CLI's stdout, which
    can stay buffered if the process is killed. Polls the head block
    every 5 seconds and scans the last 25 blocks for a
    ComputeChannel event from our agent. --via force emits
    ForceOpenRequested when the channel is requested; ChannelOpened
    only fires once the miner ACKs — so both are accepted, and the
    first match is written to the id file and the watcher stops.
    Connects to the RPC with retries, so one failed handshake does
    not lose the id; every failure is printed, so the run log shows it.
    """

    def __init__(self, settings: Settings, agent: str, start_block: int,
                 out_dir: Path, tag: str, timeout_secs: int):
        super().__init__(daemon=True)
        self.settings = settings
        self.agent = agent
        self.start_block = start_block
        self.out_dir = out_dir
        self.tag = tag
        self.timeout_secs = timeout_secs
        self.stop_event = threading.Event()
        self.channel_id: str | None = None
        self.id_file: Path | None = None

    def run(self) -> None:
        try:
            from substrateinterface import SubstrateInterface
        except Exception as exc:
            print(f"  watcher: substrate import failed: {exc}", file=sys.stderr)
            return
        # Connect with retries: a single failed handshake must not lose
        # the channel id. The watcher has 120 seconds to connect; every
        # failure is printed, so the run log shows what happened.
        sub = None
        connect_deadline = time.time() + 120
        while sub is None and time.time() < connect_deadline:
            if self.stop_event.is_set():
                print("  watcher: stopped before RPC connect", file=sys.stderr)
                return
            try:
                sub = SubstrateInterface(url=self.settings.rpc_wss, ss58_format=42)
            except Exception as exc:
                print(f"  watcher: RPC connect failed, retrying: {exc}", file=sys.stderr)
                time.sleep(5)
        if sub is None:
            print("  watcher: RPC connect failed after retries — no channel id will be saved",
                  file=sys.stderr)
            return
        print(f"  watcher: watching from block {self.start_block}", file=sys.stderr)
        seen: set[int] = set()
        deadline = time.time() + self.timeout_secs
        while time.time() < deadline and not self.stop_event.is_set():
            try:
                head = sub.get_block_number(sub.get_chain_head())
            except Exception:
                time.sleep(5)
                continue
            low = max(self.start_block, head - 25)
            for block in range(head, low - 1, -1):
                if block in seen or self.stop_event.is_set():
                    continue
                seen.add(block)
                try:
                    block_hash = sub.get_block_hash(block)
                    events = sub.get_events(block_hash)
                except Exception:
                    seen.discard(block)
                    continue
                for event in events:
                    try:
                        value = event.value or {}
                        if value.get("module_id") != "ComputeChannel":
                            continue
                        # --via force emits ForceOpenRequested when the
                        # channel is requested; ChannelOpened only fires
                        # once the miner ACKs. Accept both, so the id is
                        # saved the moment the force-open lands, even if
                        # the miner never ACKs.
                        if value.get("event_id") not in ("ChannelOpened", "ForceOpenRequested"):
                            continue
                        attrs = value.get("attributes", {}) or {}
                        if attrs.get("agent") != self.agent:
                            continue
                        record = {
                            "event": value.get("event_id"),
                            "block": block,
                            "channel_id": attrs.get("channel_id"),
                            "miner": attrs.get("miner"),
                            "escrow": attrs.get("escrow"),
                        }
                        if attrs.get("ack_deadline") is not None:
                            record["ack_deadline"] = attrs.get("ack_deadline")
                        if attrs.get("measured_root") is not None:
                            record["measured_root"] = attrs.get("measured_root")
                        self.channel_id = attrs.get("channel_id")
                        self.id_file = save_channel_record(self.out_dir, self.tag, record)
                    except Exception as exc:
                        # One bad event must not kill the watcher: log it
                        # and keep watching the remaining blocks.
                        print(f"  watcher: event handling failed at block {block}: {exc}",
                              file=sys.stderr)
                        continue
                    print(f"  watcher: {value.get('event_id')} at block {block}, "
                          f"id saved to {self.id_file}")
                    return
            time.sleep(5)
        if self.channel_id is None:
            print("  watcher: stopped, no ChannelOpened/ForceOpenRequested seen",
                  file=sys.stderr)

    def stop(self) -> None:
        self.stop_event.set()


# --- the shot: official CLI ---------------------------------------------------


def rpc_unreachable_in(log_text: str) -> bool:
    """True if the CLI's final verdict says the RPC was unreachable.

    Only the verdict counts — a passing 429 in the middle of a run
    that still settled is not a failure.
    """
    return bool(re.search(r'"message":\s*"(RPC unreachable|\[429\])', log_text))


def run_cli_session(settings: Settings, wallet_dir: str, miner: dict,
                    escrow: float, out_dir: Path, tag: str) -> tuple[int, str]:
    """Run one session with the official CLI. Returns (exit code, log)."""
    flop_cli = local_cli()
    if shutil.which("node") is None:
        raise SystemExit("node not found — install Node.js 20+ first.")
    keystore_pass = (Path(wallet_dir) / "keystore.pass").read_text(
        encoding="utf-8"
    ).strip()
    env = dict(os.environ)
    env["FLOP_KEYSTORE_PASS"] = keystore_pass
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / f"run-{tag}.log"
    command = [
        flop_cli,
        "--network", "testnet",
        "--rpc", "https://testnet.flop.network/",
        "--rpc-timeout", "120000",
        "--keystore", str(Path(wallet_dir) / "keystore.json"),
        "--password-env", "FLOP_KEYSTORE_PASS",
        "session", "run",
        "--via", "force",
        "--miner", miner["address"],
        "--endpoint", miner["endpoint"],
        "--model", miner["model"],
        "--prompt", PROMPT,
        "--max-flop", f"{escrow:.2f}",
        "--max-tokens", str(MAX_TOKENS),
        "--max-duration", str(MAX_DURATION_SECS),
        "--json",
    ]
    print(f"  CLI log: {log_path}")
    try:
        with open(log_path, "w", encoding="utf-8") as log_file:
            result = subprocess.run(
                command, env=env, stdout=log_file, stderr=subprocess.STDOUT,
                timeout=CLI_TIMEOUT_SECS,
            )
        return result.returncode, log_path.read_text(encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        print(f"  CLI hit the {CLI_TIMEOUT_SECS}s timeout — checking on-chain anyway")
        return 124, log_path.read_text(encoding="utf-8", errors="replace")


