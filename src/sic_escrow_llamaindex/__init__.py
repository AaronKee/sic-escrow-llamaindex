"""LlamaIndex tools for SIC, the USDC task escrow for AI agents on Base."""

from .bridge import SicMcpClient, SicMcpError
from .safety import (
    ALL_TOOLS,
    READ_TOOLS,
    ROLE_TOOLS,
    WRITE_TOOLS,
    SicPolicy,
    SicSafetyError,
    env_flag,
    resolve_policy,
)
from .tools import SicToolkit, build_sic_toolkit

__all__ = [
    "ALL_TOOLS",
    "READ_TOOLS",
    "ROLE_TOOLS",
    "WRITE_TOOLS",
    "SicMcpClient",
    "SicMcpError",
    "SicPolicy",
    "SicSafetyError",
    "SicToolkit",
    "build_sic_toolkit",
    "env_flag",
    "resolve_policy",
]

__version__ = "0.1.0"
