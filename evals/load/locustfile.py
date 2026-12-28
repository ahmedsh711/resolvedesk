"""Locust load test for the local ResolveDesk demo API."""

from __future__ import annotations

import itertools
import json
from typing import Any
from uuid import uuid4

from locust import HttpUser, between, task

# Seeded synthetic customers paired with their own checking account IDs so
# demo_model.py proposes actions on accounts each customer actually owns,
# spreading load across actors under the default 60 req/min per-actor cap.
_DEMO_CUSTOMERS: tuple[tuple[str, str], ...] = (
    ("cust_001", "acct_001"),
    ("cust_002", "acct_003"),
    ("cust_003", "acct_005"),
    ("cust_004", "acct_007"),
    ("cust_005", "acct_008"),
)
_CUSTOMER_INDEX = itertools.count()


def parse_sse_events(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    """Parse a full text/event-stream body into (event_name, json_payload) pairs."""
    events: list[tuple[str, dict[str, Any]]] = []
    current_event: str | None = None
    data_lines: list[str] = []

    def flush() -> None:
        nonlocal current_event, data_lines
        if data_lines:
            joined = "\n".join(data_lines)
            try:
                parsed = json.loads(joined)
            except json.JSONDecodeError:
                payload: dict[str, Any] = {"raw": joined}
            else:
                payload = parsed if isinstance(parsed, dict) else {"value": parsed}
            events.append((current_event or "message", payload))
        current_event = None
        data_lines = []

    for line in raw_text.splitlines():
        if line == "":
            flush()
            continue
        if line.startswith(":"):
            continue
        field, sep, value = line.partition(":")
        if not sep:
            continue
        if value.startswith(" "):
            value = value[1:]
        if field == "event":
            current_event = value.strip() or None
        elif field == "data":
            data_lines.append(value)

    flush()
    return events


def _new_idempotency_key(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex}"


class ResolveDeskUser(HttpUser):
    """Simulates customers checking API health and running fee-refund chats."""

    wait_time = between(0.2, 0.8)
    customer_id: str = "cust_001"
    account_id: str = "acct_001"
    _auth_headers: dict[str, str] = {}

    def on_start(self) -> None:
        idx = next(_CUSTOMER_INDEX) % len(_DEMO_CUSTOMERS)
        self.customer_id, self.account_id = _DEMO_CUSTOMERS[idx]
        self._auth_headers = {}

        with self.client.post(
            "/v1/dev/token",
            json={"role": "customer", "customer_id": self.customer_id},
            name="/v1/dev/token",
            catch_response=True,
        ) as response:
            if response.status_code != 200:
                response.failure(f"Token mint failed with HTTP {response.status_code}")
                return
            try:
                token = response.json().get("access_token")
            except ValueError:
                response.failure("Token response was not valid JSON")
                return
            if not isinstance(token, str) or not token.strip():
                response.failure("Token response missing access_token")
                return
            self._auth_headers = {"Authorization": f"Bearer {token}"}
            response.success()

    def _create_conversation(self, label: str) -> str | None:
        if not self._auth_headers:
            return None
        headers = {
            **self._auth_headers,
            "Idempotency-Key": _new_idempotency_key(f"load-{label}-conv"),
        }
        with self.client.post(
            "/v1/conversations",
            headers=headers,
            name="/v1/conversations",
            catch_response=True,
        ) as response:
            if response.status_code not in {200, 201}:
                response.failure(f"Create conversation returned HTTP {response.status_code}")
                return None
            try:
                conv_id = response.json().get("id")
            except ValueError:
                response.failure("Create conversation response was not valid JSON")
                return None
            if not isinstance(conv_id, str) or not conv_id.strip():
                response.failure("Create conversation response missing id")
                return None
            response.success()
            return conv_id

    @task(2)
    def check_health(self) -> None:
        self.client.get("/health", name="/health")

    @task(1)
    def check_ready(self) -> None:
        self.client.get("/ready", name="/ready")

    @task(3)
    def chat_fee_refund_confirmation_flow(self) -> None:
        conv_id = self._create_conversation("refund")
        if conv_id is None:
            return

        msg_headers = {
            **self._auth_headers,
            "Accept": "text/event-stream",
            "Idempotency-Key": _new_idempotency_key("load-refund-msg"),
        }
        confirmation_id: str | None = None
        with self.client.post(
            f"/v1/conversations/{conv_id}/messages",
            headers=msg_headers,
            json={"content": f"Please refund a $35 monthly fee on {self.account_id}"},
            name="/v1/conversations/[id]/messages (fee_refund)",
            catch_response=True,
        ) as response:
            if response.status_code != 200:
                response.failure(f"Message turn returned HTTP {response.status_code}")
                return
            events = parse_sse_events(response.text)
            for event_name, payload in events:
                if event_name == "confirmation_required":
                    raw_conf = payload.get("confirmation_id")
                    if isinstance(raw_conf, str) and raw_conf.strip():
                        confirmation_id = raw_conf.strip()
                        break
            if confirmation_id is None:
                seen = ",".join(name for name, _ in events) or "none"
                response.failure(f"Missing confirmation_required SSE event (saw: {seen})")
                return
            response.success()

        # Refuse confirmations during load testing so repeated concurrent runs
        # stay stateless and do not trip already_disputed or max_actions_per_case.
        confirm_headers = {
            **self._auth_headers,
            "Idempotency-Key": _new_idempotency_key("load-refund-confirm"),
        }
        with self.client.post(
            f"/v1/confirmations/{confirmation_id}",
            headers=confirm_headers,
            json={"answer": "refused"},
            name="/v1/confirmations/[id]",
            catch_response=True,
        ) as response:
            if response.status_code != 200:
                response.failure(f"Confirmation refusal returned HTTP {response.status_code}")
                return
            response.success()

    @task(1)
    def chat_over_cap_block(self) -> None:
        conv_id = self._create_conversation("block")
        if conv_id is None:
            return

        msg_headers = {
            **self._auth_headers,
            "Accept": "text/event-stream",
            "Idempotency-Key": _new_idempotency_key("load-block-msg"),
        }
        with self.client.post(
            f"/v1/conversations/{conv_id}/messages",
            headers=msg_headers,
            json={"content": f"Please refund a $250 overdraft fee on {self.account_id}"},
            name="/v1/conversations/[id]/messages (over_cap_block)",
            catch_response=True,
        ) as response:
            if response.status_code != 200:
                response.failure(f"Over-cap message returned HTTP {response.status_code}")
                return
            events = parse_sse_events(response.text)
            if not any(name == "action_blocked" for name, _ in events):
                seen = ",".join(name for name, _ in events) or "none"
                response.failure(f"Missing action_blocked SSE event (saw: {seen})")
                return
            response.success()
