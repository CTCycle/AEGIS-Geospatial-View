"""Run one live chat turn over the realtime WebSocket that the web app uses."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

import pytest
from playwright.sync_api import APIRequestContext
from server.domain.realtime import REALTIME_PROTOCOL_VERSION, REALTIME_SUBPROTOCOL
from websockets.sync.client import connect

from tests.conftest import API_BASE_URL

TURN_TIMEOUT_SECONDS = 180.0


###############################################################################
def run_turn(
    api_context: APIRequestContext, conversation_id: str, message: str
) -> dict[str, Any]:
    """Return the finished response, or the prepared map for a map turn.

    Skips the test when no model is configured or its provider fails. Any other
    run failure fails the test.
    """

    def envelope(message_type: str, payload: dict[str, Any]) -> str:
        return json.dumps(
            {
                "protocol_version": REALTIME_PROTOCOL_VERSION,
                "type": message_type,
                "message_id": uuid.uuid4().hex,
                "payload": payload,
            }
        )

    url = (
        f"{str(API_BASE_URL).replace('http', 'ws', 1)}"
        f"/api/conversations/{conversation_id}/realtime"
    )
    deadline = time.monotonic() + TURN_TIMEOUT_SECONDS
    with connect(
        url,
        subprotocols=[REALTIME_SUBPROTOCOL],
        origin=str(API_BASE_URL),  # type: ignore[arg-type]
        max_size=None,
    ) as socket:
        socket.send(
            envelope(
                "run.start",
                {"message": message, "client_request_id": uuid.uuid4().hex},
            )
        )
        while True:
            received = json.loads(socket.recv(timeout=deadline - time.monotonic()))
            payload = received["payload"]
            if received["type"] == "heartbeat.ping":
                socket.send(envelope("heartbeat.pong", {"nonce": payload["nonce"]}))
            elif received["type"] == "run.ack":
                assert payload["accepted"], payload
            elif received["type"] == "run.event":
                if payload["type"] in {"completed", "clarification_needed"}:
                    break
                if payload["type"] == "map_prepared":
                    # No browser is attached to acknowledge the render.
                    socket.send(envelope("run.cancel", {"run_id": payload["run_id"]}))
                    return payload["payload"]
                if payload["type"] in {"error", "cancelled"}:
                    failure = payload["payload"]
                    operation = failure.get("operation") or {}
                    if (
                        payload["type"] == "cancelled"
                        or failure.get("code") == "agent_configuration_failed"
                        or operation.get("provider_error")
                    ):
                        pytest.skip("The configured model could not run this turn.")
                    pytest.fail(f"The run failed: {failure.get('message')}")
    status = api_context.get(
        f"/api/conversations/{conversation_id}/runs/{payload['run_id']}"
    )
    assert status.ok, status.text()
    return status.json()["response"]
