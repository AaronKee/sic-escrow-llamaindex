#!/usr/bin/env python3
"""Two-agent SIC demo driven through LlamaIndex FunctionTools.

One command (see README) starts a fresh local Anvil, deploys the upstream
MockUSDC + SICEscrow contracts with the upstream DeployLocal script, then uses
two role-scoped LlamaIndex toolkits (poster and worker) to post, claim, submit
and accept a 5 USDC task through the published ``sic-escrow-mcp`` MCP server.

Dry-run is the default. Pass ``--execute`` (or use ./demo.sh) to send local
transactions.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from sic_escrow_llamaindex import build_sic_toolkit  # noqa: E402

UPSTREAM_REPO = "https://github.com/siccfo/sic-escrow.git"
UPSTREAM_COMMIT = "834b12def092c0008672f57defca35391e0a1e04"
FORGE_STD_TAG = "v1.11.0"
OZ_TAG = "v5.3.0"
CACHE_DIR = ROOT / ".cache" / "sic-escrow"

# Public Anvil development keys from the Foundry book. No value; local chain only.
ANVIL_DEPLOYER_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
POSTER_KEY = "0x7c852118294e51e653712a81e05800f419141751be58f605c371e15141b007a6"
WORKER_KEY = "0x47e179ec197488593b187f80a00eb0da91f1b9d0b13f8733639f19c30a34926a"
POSTER_ADDRESS = "0x90F79bf6EB2c4f870365E785982E1f101E93b906"
WORKER_ADDRESS = "0x15d34AAf54267DB7D7c367839AAf71A00a2C6A65"
TREASURY_ADDRESS = "0x70997970C51812dc3A010C7d01b50e0d17dc79C8"

TASK_AMOUNT_USDC = Decimal("5")
TASK_SPEC = "Compute 2+2 and submit the one-line total."
TASK_RESULT = "4"


def _run(cmd: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None, timeout: int = 300) -> str:
    printable = " ".join(cmd)
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Command failed ({proc.returncode}): {printable}\n--- stdout ---\n{proc.stdout[-2000:]}\n--- stderr ---\n{proc.stderr[-2000:]}"
        )
    return proc.stdout + proc.stderr


def _require_binary(name: str) -> str:
    found = shutil.which(name)
    if not found:
        raise RuntimeError(
            f"Missing {name}. Install Foundry (anvil/forge/cast) and make sure it is on PATH, "
            "or set SIC_FOUNDRY_BIN to the directory that contains the binaries."
        )
    return found


def _tool(name: str) -> str:
    found_dirs = os.environ.get("SIC_FOUNDRY_BIN")
    if found_dirs:
        for folder in found_dirs.split(os.pathsep):
            candidate = Path(folder) / (name + (".exe" if os.name == "nt" else ""))
            if candidate.exists():
                return str(candidate)
    return _require_binary(name)


def _ensure_upstream() -> Path:
    if (CACHE_DIR / ".git").exists():
        head = subprocess.run(
            ["git", "-C", str(CACHE_DIR), "rev-parse", "HEAD"], capture_output=True, text=True
        ).stdout.strip()
        if head != UPSTREAM_COMMIT:
            shutil.rmtree(CACHE_DIR)
    if not (CACHE_DIR / ".git").exists():
        CACHE_DIR.parent.mkdir(parents=True, exist_ok=True)
        _run(["git", "init", "-q", str(CACHE_DIR)])
        _run(["git", "-C", str(CACHE_DIR), "remote", "add", "origin", UPSTREAM_REPO])
        _run(["git", "-C", str(CACHE_DIR), "fetch", "-q", "--depth", "1", "origin", UPSTREAM_COMMIT])
        _run(["git", "-C", str(CACHE_DIR), "checkout", "-q", "FETCH_HEAD"])
    libs = CACHE_DIR / "lib"
    libs.mkdir(exist_ok=True)
    for name, url, tag in (
        ("forge-std", "https://github.com/foundry-rs/forge-std.git", FORGE_STD_TAG),
        ("openzeppelin-contracts", "https://github.com/OpenZeppelin/openzeppelin-contracts.git", OZ_TAG),
    ):
        target = libs / name
        if not target.exists():
            _run(["git", "clone", "-q", "--depth", "1", "--branch", tag, url, str(target)])
    return CACHE_DIR


def _rpc(url: str, method: str, params: list) -> object:
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
    with opener.open(req, timeout=10) as resp:
        data = json.loads(resp.read().decode())
    if "error" in data:
        raise RuntimeError(f"RPC {method} failed: {data['error']}")
    return data.get("result")


def _balance_usdc(rpc_url: str, token: str, holder: str) -> Decimal:
    data = "0x70a08231" + "0" * 24 + holder[2:].lower()
    raw = _rpc(rpc_url, "eth_call", [{"to": token, "data": data}, "latest"])
    return Decimal(int(raw, 16)) / Decimal(10**6)


def _free_port(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        return sock.connect_ex(("127.0.0.1", port)) != 0


def _start_anvil(anvil: str, port: int) -> subprocess.Popen:
    args = [anvil, "--host", "127.0.0.1", "--port", str(port), "--chain-id", "31337", "--silent"]
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    rpc_url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 20
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("Anvil exited before becoming ready.")
        try:
            if int(_rpc(rpc_url, "eth_chainId", []), 16) == 31337:
                return proc
        except Exception:
            time.sleep(0.15)
    proc.terminate()
    raise RuntimeError("Anvil did not become ready in time.")


def _deploy(forge: str, rpc_url: str, upstream: Path) -> tuple[str, str]:
    env = dict(os.environ)
    env["PRIVATE_KEY"] = ANVIL_DEPLOYER_KEY
    _run(
        [
            forge,
            "script",
            "script/DeployLocal.s.sol:DeployLocal",
            "--rpc-url",
            rpc_url,
            "--broadcast",
            "--non-interactive",
        ],
        cwd=upstream,
        env=env,
        timeout=420,
    )
    broadcast = upstream / "broadcast" / "DeployLocal.s.sol" / "31337" / "run-latest.json"
    data = json.loads(broadcast.read_text(encoding="utf-8"))
    addresses: dict[str, str] = {}
    for tx in data.get("transactions", []):
        if tx.get("transactionType") == "CREATE" and tx.get("contractName") in {"MockUSDC", "SICEscrow"}:
            addresses[tx["contractName"]] = tx["contractAddress"]
    if "MockUSDC" not in addresses or "SICEscrow" not in addresses:
        raise RuntimeError("Could not find MockUSDC/SICEscrow deploy addresses in broadcast JSON.")
    return addresses["MockUSDC"], addresses["SICEscrow"]


def _call(toolkit, name: str, **kwargs) -> dict:
    tool = next(tool for tool in toolkit if tool.metadata.name == name)
    out = tool.call(**kwargs)
    raw = out.raw_output
    if isinstance(raw, str):
        return json.loads(raw)
    if isinstance(raw, dict):
        return raw
    raise RuntimeError(f"Unexpected output from {name}: {raw!r}")


def _toolkit_env(rpc_url: str, usdc: str, escrow: str, *, private_key: str | None, writes: bool) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "SIC_RPC_URL": rpc_url,
            "SIC_USDC_ADDRESS": usdc,
            "SIC_ESCROW_ADDRESS": escrow,
            "SIC_MCP_ALLOW_WRITES": "true" if writes else "false",
            "SIC_MCP_MAX_TASK_USDC": "5",
        }
    )
    env.pop("SIC_MAINNET", None)
    env.pop("PRIVATE_KEY", None)
    if private_key:
        env["SIC_PRIVATE_KEY"] = private_key
    else:
        env.pop("SIC_PRIVATE_KEY", None)
    return env


def run_demo(port: int, execute: bool) -> int:
    print("SIC LlamaIndex two-agent demo -", "EXECUTE" if execute else "DRY RUN")
    print("Framework        llama-index-core (FunctionTool) via LlamaIndex toolkits")
    print("MCP server       npx -y sic-escrow-mcp (published package)")
    if not execute:
        print("Dry-run: nothing is started or sent. Re-run with --execute (or ./demo.sh) for local Anvil.")
        print("Plan: quote -> post_task -> claim -> submit -> read_task -> accept -> read_task -> verify USDC balances")
        return 0

    anvil = _tool("anvil")
    forge = _tool("forge")
    if not _free_port(port):
        raise RuntimeError(f"Port {port} is already in use. Stop that process or set SIC_DEMO_PORT.")
    upstream = _ensure_upstream()

    rpc_url = f"http://127.0.0.1:{port}"
    anvil_proc = _start_anvil(anvil, port)
    poster_tk = worker_tk = None
    try:
        print(f"Chain            {int(_rpc(rpc_url, 'eth_chainId', []), 16)} (local Anvil on {rpc_url})")
        usdc, escrow = _deploy(forge, rpc_url, upstream)
        print(f"USDC             {usdc}")
        print(f"SICEscrow        {escrow}")
        print(f"Poster           {POSTER_ADDRESS}  (LlamaIndex toolkit role=poster)")
        print(f"Worker           {WORKER_ADDRESS}  (LlamaIndex toolkit role=worker)")
        print(f"Amount / task    {TASK_AMOUNT_USDC} USDC")

        poster_tk = build_sic_toolkit(
            role="poster",
            env=_toolkit_env(rpc_url, usdc, escrow, private_key=POSTER_KEY, writes=True),
        )
        worker_tk = build_sic_toolkit(
            role="worker",
            env=_toolkit_env(rpc_url, usdc, escrow, private_key=WORKER_KEY, writes=True),
        )

        before = {
            "poster": _balance_usdc(rpc_url, usdc, POSTER_ADDRESS),
            "worker": _balance_usdc(rpc_url, usdc, WORKER_ADDRESS),
            "treasury": _balance_usdc(rpc_url, usdc, TREASURY_ADDRESS),
            "escrow": _balance_usdc(rpc_url, usdc, escrow),
        }

        cfg = _call(poster_tk, "sic_config")
        print(f"\n[1] poster.sic_config() -> chainId={cfg['chainId']}, writesEnabled={cfg['writesEnabled']}, feeBps={cfg['feeBps']}, signer={cfg.get('signer')}")

        quote = _call(poster_tk, "sic_quote", amountUsdc=str(TASK_AMOUNT_USDC))
        print(f"[2] poster.sic_quote(amountUsdc=\"{TASK_AMOUNT_USDC}\") -> fee={quote['feeUsdc']} USDC, workerNet={quote['workerNetUsdc']} USDC")
        assert Decimal(quote["feeUsdc"]) == Decimal("0.025000"), quote
        assert Decimal(quote["workerNetUsdc"]) == Decimal("4.975000"), quote

        posted = _call(poster_tk, "sic_post_task", amountUsdc=str(TASK_AMOUNT_USDC), inSeconds="3600", spec=TASK_SPEC)
        task_id = str(posted["taskId"])
        print(f"[3] poster.sic_post_task(amountUsdc=\"{TASK_AMOUNT_USDC}\", inSeconds=\"3600\", spec=...) -> taskId={task_id}, tx={posted['tx']}")
        assert task_id == "1", posted

        listed = _call(worker_tk, "sic_list_tasks")
        task_row = next(t for t in listed if str(t["id"]) == task_id)
        print(f"[4] worker.sic_list_tasks() -> task {task_id}: status={task_row['status']}, amount={task_row['amountUsdc']} USDC")
        assert task_row["status"] == "Open", task_row

        claimed = _call(worker_tk, "sic_claim", taskId=task_id)
        print(f"[5] worker.sic_claim(taskId=\"{task_id}\") -> status={claimed['status']}, tx={claimed['tx']}")
        assert claimed["status"] in {"Assigned", "Claimed"}, claimed

        submitted = _call(worker_tk, "sic_submit", taskId=task_id, result=TASK_RESULT)
        print(f"[6] worker.sic_submit(taskId=\"{task_id}\", result=\"{TASK_RESULT}\") -> status={submitted['status']}, tx={submitted['tx']}")
        assert submitted["status"] == "Submitted", submitted

        read_back = _call(poster_tk, "sic_read_task", taskId=task_id)
        print(f"[7] poster.sic_read_task(taskId=\"{task_id}\") -> status={read_back['statusName']}, resultHash={read_back.get('resultHash')}")
        assert read_back["statusName"] == "Submitted", read_back

        accepted = _call(poster_tk, "sic_accept", taskId=task_id)
        print(f"[8] poster.sic_accept(taskId=\"{task_id}\") -> status={accepted['status']}, tx={accepted['tx']}")
        assert accepted["status"] == "Accepted", accepted

        final = _call(poster_tk, "sic_read_task", taskId=task_id)
        print(f"[9] poster.sic_read_task(taskId=\"{task_id}\") -> status={final['statusName']}")
        assert final["statusName"] == "Accepted", final

        after = {
            "poster": _balance_usdc(rpc_url, usdc, POSTER_ADDRESS),
            "worker": _balance_usdc(rpc_url, usdc, WORKER_ADDRESS),
            "treasury": _balance_usdc(rpc_url, usdc, TREASURY_ADDRESS),
            "escrow": _balance_usdc(rpc_url, usdc, escrow),
        }
        expected = {
            "poster": -TASK_AMOUNT_USDC,
            "worker": Decimal("4.975000"),
            "treasury": Decimal("0.025000"),
            "escrow": Decimal("0"),
        }
        print("\nUSDC balances (before -> after, delta):")
        for role in ("poster", "worker", "treasury", "escrow"):
            delta = after[role] - before[role]
            print(f"  {role:<9} {before[role]:>12.6f} -> {after[role]:>12.6f}  ({delta:+.6f})")
            assert delta == expected[role], f"{role} delta {delta} != expected {expected[role]}"
        print("\nPASS  task Accepted; worker paid 4.975000 USDC; fee 0.025000 USDC; escrow empty.")
        print("PASS  LlamaIndex FunctionTools -> sic-escrow-mcp -> local Anvil completed post -> claim -> submit -> accept.")
        return 0
    finally:
        for tk in (poster_tk, worker_tk):
            if tk is not None:
                try:
                    tk.close()
                except Exception as exc:  # pragma: no cover - cleanup diagnostics
                    print(f"warning: failed to close toolkit: {exc}", file=sys.stderr)
        anvil_proc.terminate()
        try:
            anvil_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            anvil_proc.kill()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="start local Anvil, deploy and send transactions")
    parser.add_argument("--dry-run", action="store_true", help="print the plan only (default)")
    parser.add_argument("--port", type=int, default=int(os.environ.get("SIC_DEMO_PORT", "18545")))
    args = parser.parse_args()
    if args.dry_run and args.execute:
        parser.error("choose --dry-run or --execute, not both")
    try:
        return run_demo(args.port, args.execute)
    except Exception as exc:  # noqa: BLE001
        print(f"demo failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
