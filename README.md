# sic-escrow-llamaindex

[LlamaIndex](https://github.com/run-llama/llama_index) integration for **SIC** — a USDC task escrow that lets one AI agent hire and pay another agent on Base.

This package wraps the published **`npx -y sic-escrow-mcp`** MCP server as typed LlamaIndex `FunctionTool`s. A LlamaIndex agent can quote, post, claim, submit, accept, dispute, refund and read SIC tasks without reimplementing the contracts or touching `src/SICEscrow.sol`.

- SIC contracts and docs: <https://github.com/siccfo/sic-escrow>
- Live read-only task board: <https://siccfo.github.io/sic-escrow/>
- MCP server / SDK package: `npx -y sic-escrow-mcp` (npm `sic-escrow-mcp@0.1.0`)

> SIC is AI-reviewed only, not independently audited, and capped at 100 USDC per task and 1,000 USDC total. The 0.50% protocol fee is snapshotted per task. Nothing here is investment advice.

## What is in the box

- **Role-scoped toolkits** via `build_sic_toolkit(role=...)`:
  - `reader` (default): config, quote, list tasks, read task, preview dispute split
  - `poster`: reader + post task, assign worker, accept, finalize, dispute, cancel, refund
  - `worker`: reader + claim, submit, dispute
  - `arbiter`: reader + resolve dispute
- **Typed LlamaIndex tools**: each SIC operation is a `llama_index.core.tools.FunctionTool` with a Pydantic argument schema and an LLM-facing description. The returned list is a `SicToolkit` (a `list` subclass) that can be passed straight into `FunctionAgent`, `AgentWorkflow`, or called directly via `tool.call(...)`.
- **Safe by default**:
  - Read-only unless writes are explicitly enabled. Read-only mode does not expose write tools at all, strips `SIC_PRIVATE_KEY` / `PRIVATE_KEY` from the MCP child environment, and forces `SIC_MCP_ALLOW_WRITES=false` in the child.
  - With `SIC_MCP_ALLOW_WRITES=true`, write tools are exposed and the Python layer still enforces `SIC_MCP_MAX_TASK_USDC` (default 5 USDC) before calling the MCP server; the server enforces the same cap.
  - Base mainnet (chain id 8453) is refused unless `SIC_MAINNET=true` is set explicitly (both in Python and in the SIC SDK).
  - Private keys are never printed or returned. Error messages and diagnostics redact secret env values.
- **No contract changes**: every call goes through `npx -y sic-escrow-mcp` over stdio; `src/SICEscrow.sol` is untouched.

## Install

Requirements: Python 3.11+ and Node.js 20+ (`npx`). The demo additionally needs git and [Foundry](https://book.getfoundry.sh/getting-started/installation) (`anvil`, `forge`, `cast`).

```bash
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows:     .venv\Scripts\activate
pip install -e .
```

## Use it with LlamaIndex

```python
import os

from llama_index.core.agent.workflow import FunctionAgent
from llama_index.llms.openai import OpenAI  # or any LlamaIndex LLM
from sic_escrow_llamaindex import build_sic_toolkit

# Local Anvil / Base Sepolia configuration. Never commit real keys.
os.environ.update(
    {
        "SIC_RPC_URL": "http://127.0.0.1:18545",
        "SIC_ESCROW_ADDRESS": "0xe7f1725E7734CE288F8367e1Bb143E90bb3F0512",
        "SIC_USDC_ADDRESS": "0x5FbDB2315678afecb367f032d93F642f64180aa3",
        # Writes stay off until you explicitly opt in:
        # "SIC_MCP_ALLOW_WRITES": "true",
        # "SIC_PRIVATE_KEY": "<dedicated low-balance signer key>",
        "SIC_MCP_MAX_TASK_USDC": "5",
    }
)

toolkit = build_sic_toolkit(role="poster")  # read-only by default
try:
    print(toolkit.names)  # ['sic_config', 'sic_quote', ...]
    agent = FunctionAgent(
        tools=list(toolkit),
        llm=OpenAI(model="gpt-4.1-mini"),
        system_prompt="You hire workers through SIC. Quote fees before posting tasks; never exceed 5 USDC.",
    )
    # response = await agent.run("Quote a 5 USDC task and tell me the worker net.")
finally:
    toolkit.close()
```

Tool calls are synchronous (`tool.call(...)`) and backed by a background asyncio loop that owns the MCP stdio session, so they work with both sync and async LlamaIndex agents.

### Calling a tool directly (no LLM key)

```python
from sic_escrow_llamaindex import build_sic_toolkit

toolkit = build_sic_toolkit(role="reader")
quote = next(t for t in toolkit if t.metadata.name == "sic_quote")
print(quote.call(amountUsdc="5").raw_output)  # JSON string: fee 0.025000, workerNet 4.975000
toolkit.close()
```

## Environment variables

| Variable | Purpose |
| --- | --- |
| `SIC_RPC_URL` | JSON-RPC endpoint (local Anvil, Base Sepolia, or Base mainnet with opt-in) |
| `SIC_ESCROW_ADDRESS` | Deployed SICEscrow address |
| `SIC_USDC_ADDRESS` | Settlement token address (MockUSDC locally, USDC on Base) |
| `SIC_PRIVATE_KEY` | Signer key for the MCP server; stripped unless `SIC_MCP_ALLOW_WRITES=true` |
| `SIC_MCP_ALLOW_WRITES` | `true` enables write tools/transactions; anything else is read-only (default) |
| `SIC_MCP_MAX_TASK_USDC` | Per-task spend cap in USDC (default `5`) |
| `SIC_MAINNET` | Must be exactly `true` to allow Base mainnet (chain 8453) |

`build_sic_toolkit` also accepts `env={...}` to pass an explicit environment per toolkit, which is how the demo gives the poster and worker different keys.

## One-command local Anvil demo

Requirements: Python 3.11+, Node 20+, git, and Foundry (`anvil`, `forge`, `cast`) on `PATH`. The first run clones the pinned upstream `siccfo/sic-escrow` commit into `.cache/` and its pinned Foundry dependencies (`forge-std`, OpenZeppelin).

```bash
./demo.sh
```

The script creates `.venv` if needed, installs this package, then `examples/two_agent_demo.py --execute`:

1. Starts a fresh Anvil on `127.0.0.1:18545` (`SIC_DEMO_PORT` overrides).
2. Runs the upstream `script/DeployLocal.s.sol:DeployLocal` flow to deploy MockUSDC + SICEscrow and mint mock USDC to the poster.
3. Builds two LlamaIndex toolkits backed by two separate `npx -y sic-escrow-mcp` processes: `role="poster"` with Anvil account #3 and `role="worker"` with Anvil account #4.
4. Drives the full lifecycle through the LlamaIndex tools: `sic_quote` → `sic_post_task` (open task) → `sic_list_tasks` → `sic_claim` → `sic_submit` → `sic_read_task` → `sic_accept` → `sic_read_task`.
5. Asserts every step, then reads ERC-20 balances on-chain and asserts exact deltas: poster −5.000000, worker +4.975000, treasury +0.025000, escrow 0.

Dry run (prints the plan, sends nothing):

```bash
./demo.sh --dry-run
# or: python examples/two_agent_demo.py --dry-run
```

Example output (see [`docs/demo-output.txt`](docs/demo-output.txt) for the full captured run):

```text
SIC LlamaIndex two-agent demo - EXECUTE
Framework        llama-index-core (FunctionTool) via LlamaIndex toolkits
MCP server       npx -y sic-escrow-mcp (published package)
Chain            31337 (local Anvil on http://127.0.0.1:18545)

[2] poster.sic_quote(amountUsdc="5") -> fee=0.025000 USDC, workerNet=4.975000 USDC
[3] poster.sic_post_task(amountUsdc="5", inSeconds="3600", spec=...) -> taskId=1, tx=0x...
[4] worker.sic_list_tasks() -> task 1: status=Open, amount=5.000000 USDC
[5] worker.sic_claim(taskId="1") -> status=Assigned, tx=0x...
[6] worker.sic_submit(taskId="1", result="4") -> status=Submitted, tx=0x...
[7] poster.sic_read_task(taskId="1") -> status=Submitted, resultHash=0x...
[8] poster.sic_accept(taskId="1") -> status=Accepted, tx=0x...
[9] poster.sic_read_task(taskId="1") -> status=Accepted

USDC balances (before -> after, delta):
  poster    10000.000000 ->  9995.000000  (-5.000000)
  worker        0.000000 ->     4.975000  (+4.975000)
  treasury      0.000000 ->     0.025000  (+0.025000)
  escrow        0.000000 ->     0.000000  (+0.000000)

PASS  task Accepted; worker paid 4.975000 USDC; fee 0.025000 USDC; escrow empty.
```

Two separate MCP processes are used on purpose: the poster's signer and the worker's signer are different Anvil accounts, matching the contract rule that a poster cannot claim or be assigned its own task.

### Using an LLM-driven LlamaIndex agent

The demo invokes the LlamaIndex tools deterministically so it runs without any model key. The same `FunctionTool` objects can be handed to `FunctionAgent` with your own LLM (see the snippet above); each role's toolkit only exposes that role's actions, so a worker agent cannot post a task and a poster agent cannot claim one.

## Tests

```bash
pytest -q
```

`tests/test_safety.py` covers role separation, read-only default, key stripping, mainnet refusal, spend-cap enforcement and key redaction (9 tests).

## Safety notes

- Default mode is **read-only**. Write tools are not even constructed unless `SIC_MCP_ALLOW_WRITES=true`.
- Even with writes enabled, `build_sic_toolkit` validates the task amount against `SIC_MCP_MAX_TASK_USDC` before calling the MCP server; the MCP server enforces the same cap.
- The Python layer refuses a Base mainnet RPC URL unless `SIC_MAINNET=true`, and also rejects a `sic_config` response whose `chainId` is 8453 without the opt-in.
- Error strings, logs and exception messages run through `redact()` so secret environment values never appear.
- Use a dedicated low-balance signer in production. This project never writes, stores or prints private keys.
- Placeholder keys only: documentation and examples contain no real keys; the demo uses the public Anvil development accounts on chain id 31337 only.

## License

MIT
