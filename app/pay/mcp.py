"""Клиент MCP-сервера ЮKassa (Streamable HTTP, JSON-RPC 2.0).

Свой лёгкий клиент поверх httpx: сессия, вызов инструмента, разбор ответа.
Токен берётся из настроек и никогда не пишется в лог.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import httpx

log = logging.getLogger(__name__)

PROTOCOL_VERSION = "2025-03-26"


class McpError(Exception):
    """Ошибка MCP-сервера или инструмента."""


class YooKassaMcp:
    def __init__(self, url: str, token: str, timeout: float = 30.0) -> None:
        self._url = url
        self._token = token
        self._session_id: str | None = None
        self._next_id = 1
        self._client = httpx.AsyncClient(timeout=timeout)
        self._lock = asyncio.Lock()

    async def close(self) -> None:
        await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        h = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            h["Mcp-Session-Id"] = self._session_id
        return h

    async def _post(self, body: dict[str, Any]) -> dict[str, Any] | None:
        resp = await self._client.post(self._url, json=body, headers=self._headers())
        if resp.status_code == 404 and self._session_id:
            # сессия истекла: сервер просит начать заново
            raise _SessionExpired()
        resp.raise_for_status()
        self._session_id = resp.headers.get("Mcp-Session-Id") or self._session_id
        if "id" not in body:
            return None
        ctype = resp.headers.get("Content-Type", "")
        if "event-stream" in ctype:
            data = [ln[5:].strip() for ln in resp.text.splitlines() if ln.startswith("data:")]
            if not data:
                raise McpError("пустой ответ MCP")
            return json.loads(data[-1])
        return resp.json()

    async def _rpc(self, method: str, params: dict[str, Any] | None = None) -> Any:
        body: dict[str, Any] = {"jsonrpc": "2.0", "id": self._next_id, "method": method}
        self._next_id += 1
        if params is not None:
            body["params"] = params
        msg = await self._post(body)
        assert msg is not None
        if "error" in msg:
            raise McpError(f"{method}: {msg['error']}")
        return msg.get("result")

    async def _ensure_session(self) -> None:
        if self._session_id:
            return
        await self._rpc(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "smeta-fakt", "version": "0.1"},
            },
        )
        await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    async def list_tools(self) -> list[dict[str, Any]]:
        async with self._lock:
            await self._ensure_session()
            result = await self._rpc("tools/list", {})
            return result["tools"]

    async def call(self, tool: str, args: dict[str, Any]) -> Any:
        """Вызвать инструмент и вернуть его результат как dict/list."""
        async with self._lock:
            for attempt in range(2):
                try:
                    await self._ensure_session()
                    result = await self._rpc("tools/call", {"name": tool, "arguments": args})
                    break
                except _SessionExpired:
                    self._session_id = None
                    if attempt:
                        raise McpError("MCP: не удалось восстановить сессию")
            log.info("mcp %s ok", tool)
            return _parse_tool_result(tool, result)

    # Удобные обёртки над инструментами ЮKassa

    async def create_payment(self, amount: str, description: str, receipt: dict | None = None,
                             save_payment_method: str | None = None,
                             payment_method_id: str | None = None) -> dict:
        args: dict[str, Any] = {"amount": {"value": amount, "currency": "RUB"}, "description": description}
        if receipt:
            args["receipt"] = receipt
        if save_payment_method:
            args["save_payment_method"] = save_payment_method
        if payment_method_id:
            args["payment_method_id"] = payment_method_id
        return await self.call("create_payment", args)

    async def get_payment(self, payment_id: str) -> dict:
        return await self.call("get_payment", {"id": payment_id})

    async def create_refund(self, payment_id: str, amount: str, description: str,
                            receipt: dict | None = None) -> dict:
        args: dict[str, Any] = {
            "payment_id": payment_id,
            "amount": {"value": amount, "currency": "RUB"},
            "description": description,
        }
        if receipt:
            args["receipt"] = receipt
        return await self.call("create_refund", args)

    async def get_refunds(self, payment_id: str) -> list[dict]:
        res = await self.call("get_refunds", {"payment_id": payment_id})
        return res.get("items", []) if isinstance(res, dict) else res

    async def get_receipts(self, payment_id: str | None = None, refund_id: str | None = None) -> list[dict]:
        args = {"payment_id": payment_id} if payment_id else {"refund_id": refund_id}
        res = await self.call("get_receipts", args)
        return res.get("items", []) if isinstance(res, dict) else res


class _SessionExpired(Exception):
    pass


def _parse_tool_result(tool: str, result: dict[str, Any]) -> Any:
    if result.get("structuredContent") is not None:
        data = result["structuredContent"]
    else:
        texts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
        raw = "\n".join(texts).strip()
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            data = {"text": raw}
    if result.get("isError"):
        raise McpError(f"{tool}: {data}")
    return data
