"""Async MCP bridge to the published ``sic-escrow-mcp`` package.

The bridge runs ``npx -y sic-escrow-mcp`` as a stdio MCP server in a background
thread with its own asyncio loop, so the LlamaIndex ``FunctionTool`` wrappers can
stay ordinary synchronous functions.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
from typing import Any, Mapping

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from .safety import (
    SicPolicy,
    SicSafetyError,
    child_env,
    collect_secrets,
    enforce_tool_guard,
    redact,
)


class SicMcpError(RuntimeError):
    """Raised when the SIC MCP server cannot be started or a tool call fails."""


class SicMcpClient:
    """Thread-backed stdio client for ``npx -y sic-escrow-mcp``."""

    def __init__(
        self,
        env: Mapping[str, str],
        policy: SicPolicy,
        *,
        npx_command: str = "npx",
        package: str = "sic-escrow-mcp",
        timeout: float = 60.0,
    ) -> None:
        self.policy = policy
        self._raw_env = dict(env)
        self._secrets = collect_secrets(env)
        self._env = child_env(env, policy)
        self._npx_command = npx_command or "npx"
        self._package = package
        self._timeout = timeout
        self._thread = threading.Thread(target=self._thread_main, name="sic-mcp", daemon=True)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._session: ClientSession | None = None
        self._stop_event: asyncio.Event | None = None
        self._ready = threading.Event()
        self._start_error: BaseException | None = None
        self._errlog = tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace")
        self._available_tools: tuple[str, ...] = ()

    def __repr__(self) -> str:  # never include env or keys
        safe = self.policy.describe()
        return f"SicMcpClient(rpc={safe['rpcUrl']}, escrow={safe['escrow']}, writes={safe['allowWrites']})"

    @property
    def available_tools(self) -> tuple[str, ...]:
        return self._available_tools

    def _server_params(self) -> StdioServerParameters:
        if os.name == "nt":
            comspec = os.environ.get("COMSPEC", r"C:\Windows\System32\cmd.exe")
            command = f'"{self._npx_command}" -y {self._package}' if " " in self._npx_command else (
                f"{self._npx_command} -y {self._package}"
            )
            return StdioServerParameters(command=comspec, args=["/d", "/s", "/c", command], env=self._env)
        return StdioServerParameters(command=self._npx_command, args=["-y", self._package], env=self._env)

    async def _serve(self) -> None:
        params = self._server_params()
        self._stop_event = asyncio.Event()
        async with stdio_client(params, errlog=self._errlog) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                listed = await session.list_tools()
                self._available_tools = tuple(tool.name for tool in listed.tools)
                self._session = session
                self._ready.set()
                await self._stop_event.wait()

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._serve())
        except BaseException as exc:  # noqa: BLE001 - surfaced to the caller
            self._start_error = exc
        finally:
            self._ready.set()
            loop.close()

    def start(self, timeout: float | None = None) -> "SicMcpClient":
        self._thread.start()
        if not self._ready.wait(timeout or self._timeout):
            self._start_error = TimeoutError("Timed out starting sic-escrow-mcp")
            raise SicMcpError("Timed out starting sic-escrow-mcp via npx.")
        if self._start_error is not None:
            detail = redact(str(self._start_error), self._secrets)
            try:
                self._errlog.flush()
                self._errlog.seek(0)
                stderr = redact(self._errlog.read().strip(), self._secrets)
            except Exception:  # pragma: no cover - diagnostics only
                stderr = ""
            if stderr:
                detail = f"{detail}\n{stderr[-1200:]}"
            raise SicMcpError(f"Failed to start sic-escrow-mcp: {detail}") from self._start_error
        return self

    def __enter__(self) -> "SicMcpClient":
        return self.start()

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        if not self._thread.is_alive():
            return
        loop = self._loop
        if loop is not None and self._stop_event is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._stop_event.set)
        self._thread.join(timeout=10)
        if self._thread.is_alive():
            raise SicMcpError("sic-escrow-mcp did not shut down in time")
        session = self._session
        self._session = None
        if session is not None:
            pass

    def call_tool(self, name: str, arguments: Mapping[str, Any] | None = None) -> Any:
        """Call one MCP tool and return parsed JSON (or plain text)."""
        args = {key: value for key, value in (arguments or {}).items() if value is not None}
        enforce_tool_guard(name, args, self.policy)
        if self._session is None or self._loop is None or self._stop_event is None:
            raise SicMcpError("SIC MCP client is not running. Use `with` or call start().")
        if self._stop_event.is_set():
            raise SicMcpError("SIC MCP client is already closed.")

        async def _invoke() -> Any:
            return await self._session.call_tool(name, args)  # type: ignore[union-attr]

        future = asyncio.run_coroutine_threadsafe(_invoke(), self._loop)
        try:
            result = future.result(timeout=self._timeout)
        except TimeoutError as exc:
            future.cancel()
            raise SicMcpError(f"Timed out calling {name}") from exc

        text_parts: list[str] = []
        for item in getattr(result, "content", []) or []:
            text = getattr(item, "text", None)
            if text is not None:
                text_parts.append(text)
        text = "\n".join(text_parts).strip()
        if getattr(result, "isError", False):
            raise SicMcpError(redact(f"{name} failed: {text or 'unknown MCP error'}", self._secrets))
        if not text:
            return None
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return redact(text, self._secrets)
        # Defense in depth: never let a Base mainnet config slip through.
        if name == "sic_config" and isinstance(data, dict):
            chain_id = data.get("chainId")
            if str(chain_id) == "8453" and not self.policy.allow_mainnet:
                raise SicSafetyError(
                    "Connected to Base mainnet (chain 8453) but SIC_MAINNET=true was not set."
                )
        return data


__all__ = ["SicMcpClient", "SicMcpError"]
