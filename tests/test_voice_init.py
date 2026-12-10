import asyncio
import ast
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import unittest

class VoiceIdentityError(ValueError):
    pass

class FakeWebSocket:
    def __init__(self, *messages):
        self.client = "synthetic"
        self.messages = iter(messages)
        self.replies = []
        self.closed = []
        self.application_state = self.client_state = "open"

    async def accept(self):
        pass

    async def receive_text(self):
        msg = next(self.messages, None)
        if msg is None:
            raise WebSocketDisconnect()
        return json.dumps(msg)

    async def send_json(self, payload):
        self.replies.append(payload)

    async def close(self, code=1000, **_):
        self.closed.append(code)
        self.application_state = self.client_state = "closed"


class WebSocketDisconnect(Exception):
    pass


def isolated_handler(verifier):
    import os
    p = Path(__file__).resolve().parents[1] / "src" / "agent.py"
    module = ast.parse(p.read_text())
    node = next(n for n in module.body if isinstance(n, ast.AsyncFunctionDef) and n.name=="websocket_handler")
    node.decorator_list = []
    scope = {
        "os": os, "json": json, "asyncio": asyncio, "logger": logging.getLogger(__name__),
        "ZoneInfo": ZoneInfo, "WebSocket": FakeWebSocket, "WebSocketDisconnect": WebSocketDisconnect,
        "WebSocketState": SimpleNamespace(DISCONNECTED="closed"),
        "VoiceIdentityError": VoiceIdentityError, "resolve_voice_user_id": verifier,
    }
    code = compile(ast.Module(body=[node],type_ignores=[]),str(p),"exec")
    exec(code,scope)
    return scope["websocket_handler"]


class TestVoiceInit(unittest.IsolatedAsyncioTestCase):
    async def test_rejects_conflicting_client_account_before_session(self):
        def verifier(token, requested):
            self.assertEqual(token,"synthetic-id-token")
            self.assertEqual(requested,"synthetic-account-b")
            raise VoiceIdentityError()
        ws = FakeWebSocket({"type":"init","idToken":"synthetic-id-token","userId":"synthetic-account-b","timezone":"Etc/UTC"},
                           {"event":{"sessionStart":{}}})
        await isolated_handler(verifier)(ws)
        self.assertEqual(ws.replies,[{"type":"error","message":"Voice authentication failed"}])
        self.assertEqual(ws.closed,[1008])

    async def test_accepts_verified_identity_and_does_not_echo_credentials(self):
        def verifier(token, requested):
            self.assertEqual(token,"synthetic-id-token")
            self.assertIsNone(requested)
            return "verified-synthetic-account-a"
        ws = FakeWebSocket({"type":"init","idToken":"synthetic-id-token","timezone":"Etc/UTC"})
        await isolated_handler(verifier)(ws)
        self.assertEqual(ws.replies,[{"type":"init_ok"}])
