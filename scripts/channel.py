"""Channel id watcher and the official CLI shot for flop-agent-auto.

The channel id is saved the moment the channel opens — a background
watcher reads ChannelOpened events straight from the chain and writes
logs/settle/channel-<tag>.id (fsync). The CLI log is never the source
of truth for the id. One inference session runs with the official
FLOP CLI; the CLI verdict is a hint only, never proof.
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

CLI_PACKAGE = "@flop-labs/cli@0.11.0"
CLI_TIMEOUT_SECS = 1500
PROMPT = "Say hello in exactly one word."
MAX_TOKENS = 16
MAX_DURATION_SECS = 1200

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
    """Watch the chain for our ChannelOpened event and save the id.

    Runs in the background while the CLI runs, reading events
    straight from the chain — independent of the CLI's stdout, which
    can stay buffered if the process is killed. Polls the head block
    every 5 seconds and scans the last 25 blocks for a
    ComputeChannel / ChannelOpened event from our agent. The first
    match is written to the id file and the watcher stops.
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

            sub = SubstrateInterface(url=self.settings.rpc_wss, ss58_format=42)
        except Exception as exc:
            print(f"  watcher: RPC connect failed: {exc}", file=sys.stderr)
            return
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
                    value = event.value or {}
                    if value.get("module_id") != "ComputeChannel":
                        continue
                    if value.get("event_id") != "ChannelOpened":
                        continue
                    attrs = value.get("attributes", {}) or {}
                    if attrs.get("agent") != self.agent:
                        continue
                    record = {
                        "block": block,
                        "channel_id": attrs.get("channel_id"),
                        "miner": attrs.get("miner"),
                        "escrow": attrs.get("escrow"),
                    }
                    self.channel_id = attrs.get("channel_id")
                    self.id_file = save_channel_record(self.out_dir, self.tag, record)
                    print(f"  watcher: channel opened at block {block}, "
                          f"id saved to {self.id_file}")
                    return
            time.sleep(5)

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
    npx = shutil.which("npx")
    if npx is None:
        raise SystemExit("npx not found — install Node.js 20+ first.")
    keystore_pass = (Path(wallet_dir) / "keystore.pass").read_text(
        encoding="utf-8"
    ).strip()
    env = dict(os.environ)
    env["FLOP_KEYSTORE_PASS"] = keystore_pass
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / f"run-{tag}.log"
    command = [
        npx, "--yes", CLI_PACKAGE,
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


