"""Minimal single-thread Chrome DevTools Protocol client."""
from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

from websockets.exceptions import ConnectionClosed, WebSocketException
from websockets.sync.client import connect


class BrowserError(RuntimeError):
    """A bounded CDP failure that the browser runner maps to an AgentError."""


class CdpConnection:
    """One page-target WebSocket, owned by the account worker thread.

    Calls may be nested from event handlers (for example Fetch.requestPaused
    handling); responses for outer calls are buffered until their caller
    resumes.
    """

    def __init__(self, ws_url: str, *, open_timeout: float = 5.0):
        try:
            self._ws = connect(
                ws_url,
                max_size=16 * 1024 * 1024,
                open_timeout=open_timeout,
                close_timeout=1,
                legacy=True,
            )
        except (OSError, WebSocketException) as error:
            raise BrowserError('CDP_CONNECT_FAILED') from error
        self._next_id = 0
        self._pending: dict[int, dict[str, Any]] = {}
        self._handlers: dict[str, list[Callable[[dict[str, Any]], None]]] = {}
        self._closed = False

    def on(self, method: str, handler: Callable[[dict[str, Any]], None]) -> None:
        self._handlers.setdefault(method, []).append(handler)

    def call(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 15.0) -> dict[str, Any]:
        if self._closed:
            raise BrowserError('CDP_DISCONNECTED')
        self._next_id += 1
        request_id = self._next_id
        try:
            self._ws.send(json.dumps({'id': request_id, 'method': method, 'params': params or {}}))
        except (OSError, WebSocketException) as error:
            self._closed = True
            raise BrowserError('CDP_DISCONNECTED') from error
        deadline = time.monotonic() + timeout
        while True:
            if request_id in self._pending:
                return self._unwrap(self._pending.pop(request_id))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BrowserError('CDP_TIMEOUT')
            message = self._receive(remaining)
            if message.get('id') == request_id:
                return self._unwrap(message)
            if 'id' in message:
                self._pending[int(message['id'])] = message
            else:
                self._dispatch(message)

    def pump(self, timeout: float = 0.05) -> None:
        """Read and dispatch unsolicited events until timeout."""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                message = self._receive(remaining)
            except BrowserError as error:
                if str(error) == 'CDP_TIMEOUT':
                    return
                raise
            if 'id' in message:
                self._pending[int(message['id'])] = message
            else:
                self._dispatch(message)

    def _receive(self, timeout: float) -> dict[str, Any]:
        if self._closed:
            raise BrowserError('CDP_DISCONNECTED')
        try:
            raw = self._ws.recv(timeout=max(0.0, timeout))
        except TimeoutError as error:
            raise BrowserError('CDP_TIMEOUT') from error
        except (OSError, ConnectionClosed, WebSocketException) as error:
            self._closed = True
            raise BrowserError('CDP_DISCONNECTED') from error
        try:
            message = json.loads(raw)
        except (TypeError, ValueError, RecursionError) as error:
            raise BrowserError('CDP_PROTOCOL_INVALID') from error
        if not isinstance(message, dict):
            raise BrowserError('CDP_PROTOCOL_INVALID')
        return message

    @staticmethod
    def _unwrap(message: dict[str, Any]) -> dict[str, Any]:
        if 'error' in message:
            raise BrowserError('CDP_COMMAND_FAILED')
        result = message.get('result', {})
        return result if isinstance(result, dict) else {}

    def _dispatch(self, message: dict[str, Any]) -> None:
        method = message.get('method')
        params = message.get('params', {})
        if not isinstance(method, str) or not isinstance(params, dict):
            return
        for handler in tuple(self._handlers.get(method, ())):
            handler(params)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._ws.close()
        except Exception:
            pass
