"""Typed LlamaIndex ``FunctionTool`` wrappers around ``sic-escrow-mcp``."""

from __future__ import annotations

import json
import os
from typing import Any, Callable, Mapping, Optional

from llama_index.core.tools import FunctionTool
from pydantic import BaseModel, Field

from .bridge import SicMcpClient
from .safety import (
    READ_TOOLS,
    ROLE_TOOLS,
    SicPolicy,
    SicSafetyError,
    resolve_policy,
)


def _dumps(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


class SicToolkit(list):
    """A list of LlamaIndex FunctionTools plus the MCP client that backs them."""

    def __init__(self, tools: list[FunctionTool], client: SicMcpClient, role: str) -> None:
        super().__init__(tools)
        self.client = client
        self.role = role

    @property
    def names(self) -> list[str]:
        return [tool.metadata.name for tool in self]

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> "SicToolkit":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Pydantic argument schemas (kept close to the sic-escrow-mcp 0.1.0 input schema)
# ---------------------------------------------------------------------------


class AmountArgs(BaseModel):
    amountUsdc: Optional[str] = Field(
        None, description="Amount as a decimal USDC string, e.g. '5' or '1.5'. Do not also pass amount."
    )
    amount: Optional[str] = Field(
        None, description="Amount as a positive integer string in base units (1 USDC = 1000000). Do not also pass amountUsdc."
    )


class TaskIdArgs(BaseModel):
    taskId: str = Field(..., description="Task id as a positive integer string. The first task is '1'.")


class PostTaskArgs(AmountArgs):
    spec: str = Field(..., description="Task text. The contract stores keccak256 of the UTF-8 bytes.")
    inSeconds: Optional[str] = Field(
        None, description="Seconds from now until the deadline. Do not also pass deadline."
    )
    deadline: Optional[str] = Field(
        None, description="Unix deadline in seconds as a string. Do not also pass inSeconds."
    )
    worker: Optional[str] = Field(
        None,
        description="Optional worker address (0x...). When set, the task is posted and assigned atomically (postAndAssign).",
    )


class AssignWorkerArgs(TaskIdArgs):
    worker: str = Field(..., description="Worker address (0x-prefixed 20-byte hex).")


class SubmitArgs(TaskIdArgs):
    result: str = Field(..., description="Result as UTF-8 text, or a 0x-prefixed 32-byte keccak256 hash.")


class DisputeArgs(TaskIdArgs):
    reason: str = Field(..., description="Dispute reason as UTF-8 text, or a 0x-prefixed 32-byte hash.")


class PreviewResolveArgs(TaskIdArgs):
    workerBps: str = Field(
        ..., description="Worker gross share in basis points as an integer string, 0 to 10000 (5000 = 50%)."
    )


class ResolveArgs(TaskIdArgs):
    workerShareBps: int = Field(
        ..., ge=0, le=10000, description="Worker share in basis points as an integer, 0 to 10000."
    )


# ---------------------------------------------------------------------------
# Toolkit builder
# ---------------------------------------------------------------------------


def build_sic_toolkit(
    role: str = "reader",
    *,
    env: Optional[Mapping[str, str]] = None,
    allow_writes: Optional[bool] = None,
    npx_command: str = "npx",
    package: str = "sic-escrow-mcp",
    timeout: float = 60.0,
) -> SicToolkit:
    """Build a role-scoped LlamaIndex toolkit for SIC.

    Roles: ``reader`` (default), ``poster``, ``worker``, ``arbiter``.
    Writes are disabled unless ``SIC_MCP_ALLOW_WRITES=true`` (or
    ``allow_writes=True``). In read-only mode write tools are not exposed at all.
    """
    env_map = dict(os.environ if env is None else env)
    if allow_writes is not None:
        env_map["SIC_MCP_ALLOW_WRITES"] = "true" if allow_writes else "false"
    role_key = role.strip().lower()
    if role_key not in ROLE_TOOLS:
        raise SicSafetyError(f"Unknown role {role!r}. Expected one of: {', '.join(ROLE_TOOLS)}.")
    policy: SicPolicy = resolve_policy(env_map)
    selected = [name for name in ROLE_TOOLS[role_key] if policy.allow_writes or name in READ_TOOLS]

    client = SicMcpClient(
        env_map,
        policy,
        npx_command=npx_command,
        package=package,
        timeout=timeout,
    )
    client.start()
    try:
        specs = _build_specs(client)
        tools: list[FunctionTool] = []
        for name in selected:
            fn, schema, description = specs[name]
            tools.append(
                FunctionTool.from_defaults(
                    fn=fn,
                    name=name,
                    description=description,
                    fn_schema=schema,
                )
            )
        return SicToolkit(tools, client, role_key)
    except BaseException:
        client.close()
        raise


def _build_specs(client: SicMcpClient) -> dict[str, tuple[Callable[..., str], Optional[type[BaseModel]], str]]:
    def call(name: str, payload: Mapping[str, Any]) -> str:
        return _dumps(client.call_tool(name, payload))

    def sic_config() -> str:
        return call("sic_config", {})

    def sic_quote(amountUsdc: Optional[str] = None, amount: Optional[str] = None) -> str:
        return call("sic_quote", {"amountUsdc": amountUsdc, "amount": amount})

    def sic_list_tasks() -> str:
        return call("sic_list_tasks", {})

    def sic_read_task(taskId: str) -> str:
        return call("sic_read_task", {"taskId": taskId})

    def sic_preview_resolve(taskId: str, workerBps: str) -> str:
        return call("sic_preview_resolve", {"taskId": taskId, "workerBps": workerBps})

    def sic_post_task(
        spec: str,
        amountUsdc: Optional[str] = None,
        amount: Optional[str] = None,
        inSeconds: Optional[str] = None,
        deadline: Optional[str] = None,
        worker: Optional[str] = None,
    ) -> str:
        return call(
            "sic_post_task",
            {
                "spec": spec,
                "amountUsdc": amountUsdc,
                "amount": amount,
                "inSeconds": inSeconds,
                "deadline": deadline,
                "worker": worker,
            },
        )

    def sic_assign_worker(taskId: str, worker: str) -> str:
        return call("sic_assign_worker", {"taskId": taskId, "worker": worker})

    def sic_claim(taskId: str) -> str:
        return call("sic_claim", {"taskId": taskId})

    def sic_submit(taskId: str, result: str) -> str:
        return call("sic_submit", {"taskId": taskId, "result": result})

    def sic_accept(taskId: str) -> str:
        return call("sic_accept", {"taskId": taskId})

    def sic_finalize(taskId: str) -> str:
        return call("sic_finalize", {"taskId": taskId})

    def sic_dispute(taskId: str, reason: str) -> str:
        return call("sic_dispute", {"taskId": taskId, "reason": reason})

    def sic_resolve(taskId: str, workerShareBps: int) -> str:
        return call("sic_resolve", {"taskId": taskId, "workerShareBps": workerShareBps})

    def sic_refund(taskId: str) -> str:
        return call("sic_refund", {"taskId": taskId})

    def sic_cancel(taskId: str) -> str:
        return call("sic_cancel", {"taskId": taskId})

    return {
        "sic_config": (
            sic_config,
            None,
            "Read SIC escrow configuration: chain id, USDC, fee bps, caps, pause flag, writesEnabled and signer address. Read-only; never prints a private key.",
        ),
        "sic_quote": (
            sic_quote,
            AmountArgs,
            "Quote the protocol fee and worker net for a new SIC task amount. Does not lock funds or send a transaction.",
        ),
        "sic_list_tasks": (
            sic_list_tasks,
            None,
            "List every SIC task id from 1 to nextTaskId-1 with status, amount, poster, worker and deadline. Read-only.",
        ),
        "sic_read_task": (
            sic_read_task,
            TaskIdArgs,
            "Read one SIC task: status, amount, poster, worker, deadline, specHash and resultHash. Read-only.",
        ),
        "sic_preview_resolve": (
            sic_preview_resolve,
            PreviewResolveArgs,
            "Preview how a dispute split would settle for a task at a given worker share in basis points (0-10000). Read-only.",
        ),
        "sic_post_task": (
            sic_post_task,
            PostTaskArgs,
            "Lock USDC in a new SIC task. Provide spec plus amountUsdc or amount, and inSeconds or deadline. Optionally pass worker to post and assign atomically. Write tool: dry-run unless SIC_MCP_ALLOW_WRITES=true; capped by SIC_MCP_MAX_TASK_USDC.",
        ),
        "sic_assign_worker": (
            sic_assign_worker,
            AssignWorkerArgs,
            "Assign a specific worker to an open unclaimed SIC task. Poster only. Write tool: dry-run unless writes are enabled.",
        ),
        "sic_claim": (
            sic_claim,
            TaskIdArgs,
            "Claim an open SIC task as the connected signer (the poster cannot claim its own task). Write tool: dry-run unless writes are enabled.",
        ),
        "sic_submit": (
            sic_submit,
            SubmitArgs,
            "Submit a result (UTF-8 text or 0x bytes32 hash) for a task the signer has claimed. Write tool: dry-run unless writes are enabled.",
        ),
        "sic_accept": (
            sic_accept,
            TaskIdArgs,
            "Poster accepts a submitted SIC task, paying the worker amount minus fee and the fee to treasury. Write tool: dry-run unless writes are enabled.",
        ),
        "sic_finalize": (
            sic_finalize,
            TaskIdArgs,
            "Permissionless settlement after the review window for a submitted task. Write tool: dry-run unless writes are enabled.",
        ),
        "sic_dispute": (
            sic_dispute,
            DisputeArgs,
            "Poster or worker opens a dispute during the review window with a UTF-8 reason or 0x bytes32 hash. Write tool: dry-run unless writes are enabled.",
        ),
        "sic_resolve": (
            sic_resolve,
            ResolveArgs,
            "Arbiter resolves a disputed task with workerShareBps 0-10000. Use sic_preview_resolve first. Write tool: dry-run unless writes are enabled.",
        ),
        "sic_refund": (
            sic_refund,
            TaskIdArgs,
            "After the deadline, refund the full escrow to the poster if the task is open or assigned with no submission. Write tool: dry-run unless writes are enabled.",
        ),
        "sic_cancel": (
            sic_cancel,
            TaskIdArgs,
            "Poster cancels an unclaimed open task and receives the full amount back. Write tool: dry-run unless writes are enabled.",
        ),
    }


__all__ = ["SicToolkit", "build_sic_toolkit", "READ_TOOLS"]
