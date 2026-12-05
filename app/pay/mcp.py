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


class McpMaybeDone(McpError):
    """Запрос ушёл, но ответа нет (таймаут, обрыв): операция в ЮKassa могла пройти. Повторять вслепую нельзя."""


class YooKassaMcp:
    def __init__(self, url: str, token: str, timeout: float = 30.0) -> None:
        self._url = url
        self._token = token
        self._session_id: str | None = None
        self._initialized = False      # сервер хакатона не выдаёт Mcp-Session-Id: помним, что initialize уже был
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
            # события SSE разделены пустой строкой; data: одного события может идти в несколько строк
            for event in resp.text.replace("\r\n", "\n").split("\n\n"):
                data = "\n".join(ln[5:].lstrip() for ln in event.split("\n") if ln.startswith("data:"))
                if not data:
                    continue
                try:
                    msg = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict) and msg.get("id") == body["id"]:
                    return msg
            raise McpError("в ответе MCP нет результата запроса")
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
        if not isinstance(msg.get("result"), dict):
            raise McpError(f"{method}: пустой ответ MCP")
        return msg.get("result")

    async def _ensure_session(self) -> None:
        if self._session_id or self._initialized:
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
        self._initialized = True

    async def list_tools(self) -> list[dict[str, Any]]:
        async with self._lock:
            try:
                await self._ensure_session()
                result = await self._rpc("tools/list", {})
            except (httpx.HTTPError, json.JSONDecodeError) as e:
                raise _transport_error("tools/list", e) from e
            return result["tools"]

    async def call(self, tool: str, args: dict[str, Any]) -> Any:
        """Вызвать инструмент и вернуть его результат как dict/list. Сетевые ошибки приходят как McpError."""
        async with self._lock:
            for attempt in range(2):
                try:
                    await self._ensure_session()
                    result = await self._rpc("tools/call", {"name": tool, "arguments": args})
                    break
                except _SessionExpired:
                    self._session_id, self._initialized = None, False
                    if attempt:
                        raise McpError("MCP: не удалось восстановить сессию")
                except (httpx.HTTPError, json.JSONDecodeError) as e:
                    # повторно не шлём: у create_payment нет ключа идемпотентности, повтор мог бы задвоить платёж
                    raise _transport_error(tool, e) from e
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
        """Все возвраты платежа: список приходит страницами (next_cursor)."""
        args: dict[str, Any] = {"payment_id": payment_id, "limit": 100}
        items: list[dict] = []
        for _ in range(20):
            res = await self.call("get_refunds", args)
            if not isinstance(res, dict):
                return items + list(res or [])
            items += res.get("items", [])
            if not res.get("next_cursor"):
                break
            args["cursor"] = res["next_cursor"]
        return items

    async def get_receipts(self, payment_id: str | None = None, refund_id: str | None = None) -> list[dict]:
        args = {k: v for k, v in (("payment_id", payment_id), ("refund_id", refund_id)) if v}
        if not args:
            raise McpError("get_receipts: нужен payment_id или refund_id")
        res = await self.call("get_receipts", args)
        return res.get("items", []) if isinstance(res, dict) else res


class _SessionExpired(Exception):
    pass


def _transport_error(tool: str, e: Exception) -> McpError:
    if isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout)):
        return McpError(f"{tool}: нет соединения с ЮKassa")   # запрос не ушёл, повтор безопасен
    if isinstance(e, (httpx.TimeoutException, httpx.ReadError, httpx.RemoteProtocolError)):
        return McpMaybeDone(f"{tool}: ЮKassa не ответила вовремя, операция могла пройти")
    if isinstance(e, httpx.HTTPStatusError):
        return McpError(f"{tool}: HTTP {e.response.status_code}")
    return McpError(f"{tool}: {type(e).__name__}: {e}")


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
