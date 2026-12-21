"""Safety policy and role definitions for the LlamaIndex SIC integration."""

from __future__ import annotations

import os
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

READ_TOOLS = (
    "sic_config",
    "sic_quote",
    "sic_list_tasks",
    "sic_read_task",
    "sic_preview_resolve",
)

WRITE_TOOLS = (
    "sic_post_task",
    "sic_assign_worker",
    "sic_claim",
    "sic_submit",
    "sic_accept",
    "sic_finalize",
    "sic_dispute",
    "sic_resolve",
    "sic_refund",
    "sic_cancel",
)

ALL_TOOLS = READ_TOOLS + WRITE_TOOLS

ROLE_TOOLS: dict[str, tuple[str, ...]] = {
    "reader": READ_TOOLS,
    "poster": READ_TOOLS
    + (
        "sic_post_task",
        "sic_assign_worker",
        "sic_accept",
        "sic_finalize",
        "sic_dispute",
        "sic_cancel",
        "sic_refund",
    ),
    "worker": READ_TOOLS + ("sic_claim", "sic_submit", "sic_dispute"),
    "arbiter": READ_TOOLS + ("sic_resolve",),
}

USDC_DECIMALS = 6
BASE_MAINNET_CHAIN_ID = 8453


class SicSafetyError(RuntimeError):
    """Raised when a request would violate the integration's safety policy."""


def env_flag(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes"}


def _looks_like_base_mainnet(rpc_url: str) -> bool:
    lowered = (rpc_url or "").lower()
    return any(
        marker in lowered
        for marker in (
            "mainnet.base.org",
            "base-mainnet",
            "base_mainnet",
            ":8453",
        )
    )


def redact(text: str, secrets: Mapping[str, str]) -> str:
    """Replace every secret value in *text* with a fixed marker."""
    out = str(text)
    for value in secrets.values():
        if value and len(value) >= 8:
            out = out.replace(value, "[REDACTED]")
    return out


@dataclass(frozen=True)
class SicPolicy:
    rpc_url: str
    escrow_address: str
    usdc_address: str
    allow_writes: bool
    allow_mainnet: bool
    max_task_usdc: Decimal

    @property
    def secrets(self) -> dict[str, str]:
        return {}

    @property
    def max_task_base_units(self) -> int:
        return int(self.max_task_usdc * (Decimal(10) ** USDC_DECIMALS))

    def describe(self) -> dict[str, Any]:
        """Safe, key-free view of the policy for logs and errors."""
        return {
            "rpcUrl": self.rpc_url,
            "escrow": self.escrow_address,
            "usdc": self.usdc_address,
            "allowWrites": self.allow_writes,
            "allowMainnet": self.allow_mainnet,
            "maxTaskUsdc": str(self.max_task_usdc),
        }


def resolve_policy(env: Mapping[str, str]) -> SicPolicy:
    rpc_url = (env.get("SIC_RPC_URL") or "").strip()
    escrow = (env.get("SIC_ESCROW_ADDRESS") or "").strip()
    usdc = (env.get("SIC_USDC_ADDRESS") or "").strip()
    if not (rpc_url and escrow and usdc):
        raise SicSafetyError(
            "Set SIC_RPC_URL, SIC_ESCROW_ADDRESS and SIC_USDC_ADDRESS before building the toolkit."
        )

    allow_mainnet = env_flag(env.get("SIC_MAINNET"))
    if not allow_mainnet and _looks_like_base_mainnet(rpc_url):
        raise SicSafetyError(
            "Base mainnet is refused by default. Set SIC_MAINNET=true only when you intend to use mainnet."
        )

    raw_cap = (env.get("SIC_MCP_MAX_TASK_USDC") or "5").strip()
    try:
        cap = Decimal(raw_cap)
    except InvalidOperation as exc:
        raise SicSafetyError("SIC_MCP_MAX_TASK_USDC must be a positive decimal number.") from exc
    if not cap.is_finite() or cap <= 0:
        raise SicSafetyError("SIC_MCP_MAX_TASK_USDC must be a positive decimal number.")

    return SicPolicy(
        rpc_url=rpc_url,
        escrow_address=escrow,
        usdc_address=usdc,
        allow_writes=env_flag(env.get("SIC_MCP_ALLOW_WRITES")),
        allow_mainnet=allow_mainnet,
        max_task_usdc=cap,
    )


def collect_secrets(env: Mapping[str, str]) -> dict[str, str]:
    """Collect values that must never appear in logs or errors."""
    return {
        key: value
        for key, value in env.items()
        if "PRIVATE_KEY" in key.upper() and value
    }


def child_env(env: Mapping[str, str], policy: SicPolicy) -> dict[str, str]:
    """Build the environment for the sic-escrow-mcp child process.

    - The private key is stripped unless writes are explicitly enabled.
    - SIC_MAINNET is forwarded only when explicitly true.
    - The spend cap and write flag are always forwarded explicitly.
    """
    out = dict(env)
    out["SIC_RPC_URL"] = policy.rpc_url
    out["SIC_ESCROW_ADDRESS"] = policy.escrow_address
    out["SIC_USDC_ADDRESS"] = policy.usdc_address
    out["SIC_MCP_ALLOW_WRITES"] = "true" if policy.allow_writes else "false"
    out["SIC_MCP_MAX_TASK_USDC"] = str(policy.max_task_usdc)
    if policy.allow_mainnet:
        out["SIC_MAINNET"] = "true"
    else:
        out.pop("SIC_MAINNET", None)
    if not policy.allow_writes:
        out.pop("SIC_PRIVATE_KEY", None)
        out.pop("PRIVATE_KEY", None)
    return out


def _parse_usdc_amount(arguments: Mapping[str, Any], decimals: int = USDC_DECIMALS) -> Decimal | None:
    if arguments.get("amountUsdc") not in (None, ""):
        try:
            return Decimal(str(arguments["amountUsdc"]))
        except InvalidOperation as exc:
            raise SicSafetyError("amountUsdc must be a decimal string such as '5' or '1.5'.") from exc
    if arguments.get("amount") not in (None, ""):
        try:
            base_units = int(str(arguments["amount"]))
        except ValueError as exc:
            raise SicSafetyError("amount must be an integer string in base units.") from exc
        return Decimal(base_units) / (Decimal(10) ** decimals)
    return None


def enforce_tool_guard(name: str, arguments: Mapping[str, Any], policy: SicPolicy) -> None:
    """Python-side guard rails checked before the MCP server is called."""
    if name in WRITE_TOOLS and not policy.allow_writes:
        raise SicSafetyError(
            f"{name} is a write tool. Writes are disabled by default; set SIC_MCP_ALLOW_WRITES=true to enable them."
        )
    if name == "sic_post_task":
        amount = _parse_usdc_amount(arguments)
        if amount is not None and amount > policy.max_task_usdc:
            raise SicSafetyError(
                f"Task amount {amount} USDC exceeds SIC_MCP_MAX_TASK_USDC={policy.max_task_usdc} USDC."
            )


def os_environ_with(**overrides: str) -> dict[str, str]:
    """Copy the current environment and apply string overrides."""
    env = dict(os.environ)
    env.update(overrides)
    return env
