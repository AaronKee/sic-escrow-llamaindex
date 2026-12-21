from decimal import Decimal

import pytest

from sic_escrow_llamaindex.safety import (
    ALL_TOOLS,
    READ_TOOLS,
    ROLE_TOOLS,
    WRITE_TOOLS,
    SicPolicy,
    SicSafetyError,
    child_env,
    enforce_tool_guard,
    redact,
    resolve_policy,
)

LOCAL_ENV = {
    "SIC_RPC_URL": "http://127.0.0.1:18545",
    "SIC_ESCROW_ADDRESS": "0xe7f1725E7734CE288F8367e1Bb143E90bb3F0512",
    "SIC_USDC_ADDRESS": "0x5FbDB2315678afecb367f032d93F642f64180aa3",
    "SIC_PRIVATE_KEY": "0x" + "11" * 32,
    "SIC_MCP_ALLOW_WRITES": "false",
}


def test_role_tool_sets_are_disjoint_for_dangerous_actions():
    assert set(ROLE_TOOLS["reader"]) == set(READ_TOOLS)
    assert "sic_post_task" not in ROLE_TOOLS["worker"]
    assert "sic_claim" not in ROLE_TOOLS["poster"]
    assert "sic_resolve" not in ROLE_TOOLS["poster"]
    assert "sic_submit" not in ROLE_TOOLS["reader"]
    assert set(ALL_TOOLS) == set(READ_TOOLS) | set(WRITE_TOOLS)


def test_policy_requires_rpc_and_addresses():
    with pytest.raises(SicSafetyError, match="SIC_RPC_URL"):
        resolve_policy({})


def test_base_mainnet_is_refused_without_explicit_opt_in():
    env = dict(LOCAL_ENV, SIC_RPC_URL="https://mainnet.base.org")
    with pytest.raises(SicSafetyError, match="Base mainnet is refused"):
        resolve_policy(env)
    policy = resolve_policy(dict(env, SIC_MAINNET="true"))
    assert policy.allow_mainnet is True


def test_child_env_strips_private_key_when_read_only():
    policy = resolve_policy(LOCAL_ENV)
    env = child_env(LOCAL_ENV, policy)
    assert "SIC_PRIVATE_KEY" not in env
    assert "PRIVATE_KEY" not in env
    assert env["SIC_MCP_ALLOW_WRITES"] == "false"
    assert env["SIC_MCP_MAX_TASK_USDC"] == "5"
    assert policy.allow_writes is False


def test_child_env_keeps_key_only_when_writes_enabled():
    enabled = dict(LOCAL_ENV, SIC_MCP_ALLOW_WRITES="true")
    policy = resolve_policy(enabled)
    env = child_env(enabled, policy)
    assert policy.allow_writes is True
    assert env["SIC_PRIVATE_KEY"] == LOCAL_ENV["SIC_PRIVATE_KEY"]
    assert env["SIC_MCP_ALLOW_WRITES"] == "true"


def test_write_tools_are_blocked_by_python_layer_when_writes_disabled():
    policy = resolve_policy(LOCAL_ENV)
    with pytest.raises(SicSafetyError, match="write tool"):
        enforce_tool_guard("sic_post_task", {"amountUsdc": "1", "spec": "x"}, policy)
    # read tools remain allowed
    enforce_tool_guard("sic_quote", {"amountUsdc": "1"}, policy)


def test_spend_cap_is_enforced_in_decimal_usdc():
    policy = resolve_policy(dict(LOCAL_ENV, SIC_MCP_ALLOW_WRITES="true"))
    with pytest.raises(SicSafetyError, match="exceeds SIC_MCP_MAX_TASK_USDC"):
        enforce_tool_guard("sic_post_task", {"amountUsdc": "5.000001"}, policy)
    enforce_tool_guard("sic_post_task", {"amountUsdc": "5"}, policy)
    with pytest.raises(SicSafetyError, match="exceeds SIC_MCP_MAX_TASK_USDC"):
        enforce_tool_guard("sic_post_task", {"amount": "5000001"}, policy)
    enforce_tool_guard("sic_post_task", {"amount": "5000000"}, policy)


def test_custom_cap_is_respected():
    policy: SicPolicy = resolve_policy(dict(LOCAL_ENV, SIC_MCP_ALLOW_WRITES="true", SIC_MCP_MAX_TASK_USDC="1.5"))
    assert policy.max_task_usdc == Decimal("1.5")
    with pytest.raises(SicSafetyError):
        enforce_tool_guard("sic_post_task", {"amountUsdc": "2"}, policy)


def test_redact_hides_private_key_values():
    secret = LOCAL_ENV["SIC_PRIVATE_KEY"]
    text = redact(f"boom key={secret} done", {"SIC_PRIVATE_KEY": secret})
    assert secret not in text
    assert "[REDACTED]" in text
