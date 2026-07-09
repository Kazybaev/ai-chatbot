import hashlib
import hmac
import json
import time
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from main import app


SECRET = "test-hmac-secret"

# Tests run with DEBOUNCE_MS=50 (see conftest); 250ms is enough for the
# timer to fire and the flush callback to drive Dify + Chatwoot mocks.
FLUSH_WAIT_SEC = 0.25


def _post(client: TestClient, payload: dict[str, Any]) -> httpx.Response:
    payload = {**payload, "api_access_token": SECRET}
    return client.post("/chatwoot/webhook", json=payload)


def _post_and_drain(client: TestClient, payload: dict[str, Any]) -> httpx.Response:
    r = _post(client, payload)
    time.sleep(FLUSH_WAIT_SEC)
    return r


def _incoming(content: str, conv_id: int = 42) -> dict[str, Any]:
    return {
        "event": "message_created",
        "message_type": "incoming",
        "content": content,
        "conversation": {"id": conv_id, "status": "pending"},
        "sender": {"id": 100},
    }


def test_auth_required() -> None:
    with TestClient(app) as client:
        r = client.post("/chatwoot/webhook", json={"event": "message_created"})
    assert r.status_code == 401


def test_skip_non_pending_conversation() -> None:
    payload = _incoming("hello")
    payload["conversation"]["status"] = "open"
    with TestClient(app) as client:
        r = _post(client, payload)
    assert r.status_code == 200
    assert r.json() == {"skipped": "status"}


@respx.mock
def test_bot_reply_path() -> None:
    dify_route = respx.post("http://dify.test/v1/chat-messages").mock(
        return_value=httpx.Response(
            200,
            json={
                "answer": json.dumps(
                    {"reply": "Чтобы восстановить логин...", "escalate": False, "lang": "ru"}
                ),
                "conversation_id": "dify-conv-1",
            },
        )
    )
    cw_route = respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
    ).mock(return_value=httpx.Response(200, json={}))

    with TestClient(app) as client:
        r = _post_and_drain(client, _incoming("как восстановить логин"))

    assert r.status_code == 200
    assert r.json() == {"queued": True}
    assert dify_route.called
    assert cw_route.called
    sent = json.loads(cw_route.calls.last.request.content)
    assert sent["content"].startswith("Чтобы восстановить логин")
    assert sent["message_type"] == "outgoing"
    assert sent["private"] is False


@respx.mock
def test_messages_within_window_are_joined() -> None:
    """A burst of short messages collapses into one Dify call with \\n-joined text."""
    dify_route = respx.post("http://dify.test/v1/chat-messages").mock(
        return_value=httpx.Response(
            200,
            json={
                "answer": json.dumps({"reply": "ок", "escalate": False, "lang": "ru"}),
                "conversation_id": "dify-conv-1",
            },
        )
    )
    respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
    ).mock(return_value=httpx.Response(200, json={}))

    with TestClient(app) as client:
        _post(client, _incoming("привет"))
        _post(client, _incoming("у меня вопрос"))
        _post(client, _incoming("как восстановить логин"))
        time.sleep(FLUSH_WAIT_SEC)

    assert dify_route.call_count == 1
    sent = json.loads(dify_route.calls.last.request.content)
    assert sent["query"] == "привет\nу меня вопрос\nкак восстановить логин"


@respx.mock
def test_escalation_path() -> None:
    respx.post("http://dify.test/v1/chat-messages").mock(
        return_value=httpx.Response(
            200,
            json={
                "answer": json.dumps(
                    {"reply": None, "escalate": True, "reason": "user_request", "lang": "ru"}
                ),
                "conversation_id": "dify-conv-1",
            },
        )
    )
    msg_route = respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
    ).mock(return_value=httpx.Response(200, json={}))
    toggle_route = respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/toggle_status"
    ).mock(return_value=httpx.Response(200, json={}))
    label_route = respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/labels"
    ).mock(return_value=httpx.Response(200, json={}))

    with TestClient(app) as client:
        r = _post_and_drain(client, _incoming("дайте человека"))

    assert r.status_code == 200
    assert r.json() == {"queued": True}
    # Two POSTs to /messages: the customer notice (public) + the private note.
    assert msg_route.call_count == 2
    notice = json.loads(msg_route.calls[0].request.content)
    note = json.loads(msg_route.calls[1].request.content)
    assert notice["private"] is False
    assert note["private"] is True
    assert "user_request" in note["content"]
    assert toggle_route.called
    assert json.loads(toggle_route.calls.last.request.content) == {"status": "open"}
    # Label is set to escalated-<reason-with-hyphens>.
    assert label_route.called
    assert json.loads(label_route.calls.last.request.content) == {
        "labels": ["escalated-user-request"]
    }


@respx.mock
def test_bot_timeout_escalates() -> None:
    respx.post("http://dify.test/v1/chat-messages").mock(
        side_effect=httpx.TimeoutException("boom")
    )
    msg_route = respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
    ).mock(return_value=httpx.Response(200, json={}))
    toggle_route = respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/toggle_status"
    ).mock(return_value=httpx.Response(200, json={}))
    respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/labels"
    ).mock(return_value=httpx.Response(200, json={}))

    with TestClient(app) as client:
        r = _post_and_drain(client, _incoming("something"))

    assert r.json() == {"queued": True}
    assert msg_route.call_count == 2
    assert toggle_route.called


def test_mark_as_pending_clears_escalation_lockout() -> None:
    """Operator clicking 'Mark as Pending' (status_changed → pending) hands
    the conversation back to the bot. The escalation flag must be cleared."""
    mark_pending_payload = {
        "event": "conversation_status_changed",
        "conversation": {"id": 42, "status": "pending"},
        "changed_attributes": {"status": {"previous_value": "open", "current_value": "pending"}},
        "api_access_token": SECRET,
    }

    with respx.mock(assert_all_called=False) as router:
        router.post("http://dify.test/v1/chat-messages").mock(
            return_value=httpx.Response(
                200,
                json={
                    "answer": json.dumps(
                        {"reply": None, "escalate": True, "reason": "user_request", "lang": "ru"}
                    ),
                    "conversation_id": "dify-conv-1",
                },
            )
        )
        router.post(
            "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
        ).mock(return_value=httpx.Response(200, json={}))
        router.post(
            "http://chatwoot.test/api/v1/accounts/1/conversations/42/toggle_status"
        ).mock(return_value=httpx.Response(200, json={}))
        router.post(
            "http://chatwoot.test/api/v1/accounts/1/conversations/42/labels"
        ).mock(return_value=httpx.Response(200, json={}))

        with TestClient(app) as client:
            # 1. Bot escalates → flag is set.
            _post_and_drain(client, _incoming("дайте человека"))
            assert client.app.state.store.is_escalated(42) is True
            # 2. Operator clicks "Mark as Pending" → flag should clear.
            r = client.post("/chatwoot/webhook", json=mark_pending_payload)
            assert r.json() == {"reset": True}
            assert client.app.state.store.is_escalated(42) is False


def test_safety_net_clears_stale_flag_on_pending_message() -> None:
    """If a pending incoming message arrives while the flag is still set
    (status-changed event got lost), the connector must clear and process,
    not silently skip."""
    fresh_200 = httpx.Response(
        200,
        json={
            "answer": json.dumps({"reply": "новый ответ", "escalate": False, "lang": "ru"}),
            "conversation_id": "dify-conv-fresh",
        },
    )
    with respx.mock(assert_all_called=False) as router:
        router.post("http://dify.test/v1/chat-messages").mock(return_value=fresh_200)
        router.post(
            "http://chatwoot.test/api/v1/accounts/1/conversations/55/messages"
        ).mock(return_value=httpx.Response(200, json={}))

        with TestClient(app) as client:
            # Pre-flag the conversation (as if a previous escalation happened).
            client.app.state.store.mark_escalated(55)
            assert client.app.state.store.is_escalated(55) is True

            r = _post_and_drain(client, _incoming("ну так что", conv_id=55))

            assert r.json() == {"queued": True}
            # Bot replied; lockout was cleared, not honoured.
            assert client.app.state.store.is_escalated(55) is False


def test_resolve_event_clears_escalation_lockout() -> None:
    """conversation_resolved webhook clears the escalation flag and the
    repeat counter — but preserves dify_conversation_id and
    last_message_at, so the hybrid context loader on the next customer
    message can decide whether to reuse the Dify session (hot path) or
    inject Chatwoot history (warm path)."""
    resolve_payload = {
        "event": "conversation_resolved",
        "conversation": {"id": 42, "status": "resolved"},
        "api_access_token": SECRET,
    }

    with respx.mock(assert_all_called=False) as router:
        router.post("http://dify.test/v1/chat-messages").mock(
            return_value=httpx.Response(
                200,
                json={
                    "answer": json.dumps(
                        {"reply": None, "escalate": True, "reason": "user_request", "lang": "ru"}
                    ),
                    "conversation_id": "dify-conv-1",
                },
            )
        )
        router.post(
            "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
        ).mock(return_value=httpx.Response(200, json={}))
        router.post(
            "http://chatwoot.test/api/v1/accounts/1/conversations/42/toggle_status"
        ).mock(return_value=httpx.Response(200, json={}))
        router.post(
            "http://chatwoot.test/api/v1/accounts/1/conversations/42/labels"
        ).mock(return_value=httpx.Response(200, json={}))

        with TestClient(app) as client:
            # 1. Bot escalates → flag set, dify_conversation_id stored.
            _post_and_drain(client, _incoming("дайте человека"))
            store = client.app.state.store
            assert store.is_escalated(42) is True
            assert store.get_dify_conversation_id(42) == "dify-conv-1"

            # 2. Operator clicks Resolve → escalation flag cleared, but the
            #    Dify session id survives for the hybrid context loader.
            reset = client.post("/chatwoot/webhook", json=resolve_payload)
            assert reset.json() == {"reset": True}
            assert store.is_escalated(42) is False
            assert store.get_dify_conversation_id(42) == "dify-conv-1"


def test_conversation_updated_pending_is_not_a_handover() -> None:
    """Chatwoot fires `conversation_updated` on routine attribute bumps
    (incl. on every incoming message in some versions) while status stays
    `pending`. That must NOT clear local state — otherwise the repeat
    counter is wiped between turns and repeated_question never fires."""
    update_payload = {
        "event": "conversation_updated",
        "conversation": {"id": 42, "status": "pending"},
        "api_access_token": SECRET,
    }
    with TestClient(app) as client:
        store = client.app.state.store
        store.bump_repeat_counter(42, "тот же вопрос")
        assert store.bump_repeat_counter(42, "тот же вопрос") == 2

        r = client.post("/chatwoot/webhook", json=update_payload)
        assert r.json() == {"skipped": "event"}
        # Counter survives the noisy update event.
        assert store.bump_repeat_counter(42, "тот же вопрос") == 3


def test_conversation_updated_resolved_still_clears_escalation() -> None:
    """The `conversation_updated` fallback for installs that only emit the
    generic event still works — but only for `resolved`."""
    update_payload = {
        "event": "conversation_updated",
        "conversation": {"id": 43, "status": "resolved"},
        "api_access_token": SECRET,
    }
    with TestClient(app) as client:
        store = client.app.state.store
        store.mark_escalated(43)
        r = client.post("/chatwoot/webhook", json=update_payload)
        assert r.json() == {"reset": True}
        assert store.is_escalated(43) is False


@respx.mock
def test_dify_404_retries_with_fresh_session() -> None:
    """When Dify forgets a conversation_id (chatflow republish / API key swap),
    the client must retry with an empty conversation_id and surface the new reply."""
    # Pre-seed a stale dify_conversation_id so the first call sends it.
    from main import app as app_for_seed

    stale_404 = httpx.Response(
        404,
        json={
            "code": "not_found",
            "message": "Conversation Not Exists. ...",
            "status": 404,
        },
    )
    fresh_200 = httpx.Response(
        200,
        json={
            "answer": json.dumps({"reply": "новый ответ", "escalate": False, "lang": "ru"}),
            "conversation_id": "dify-conv-new",
        },
    )
    dify_route = respx.post("http://dify.test/v1/chat-messages").mock(
        side_effect=[stale_404, fresh_200]
    )
    cw_msg_route = respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/77/messages"
    ).mock(return_value=httpx.Response(200, json={}))

    with TestClient(app_for_seed) as client:
        # Seed stale ID directly into the store.
        client.app.state.store.set_dify_conversation_id(77, "stale-id-12345")
        _post_and_drain(client, _incoming("привет", conv_id=77))

    assert dify_route.call_count == 2
    first_body = json.loads(dify_route.calls[0].request.content)
    second_body = json.loads(dify_route.calls[1].request.content)
    assert first_body["conversation_id"] == "stale-id-12345"
    assert second_body["conversation_id"] == ""
    # The customer-visible reply is from the fresh session, not an escalation.
    assert cw_msg_route.called
    sent = json.loads(cw_msg_route.calls.last.request.content)
    assert sent["content"] == "новый ответ"
    assert sent["private"] is False


@respx.mock
def test_repeated_question_escalates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REPEATED_QUESTION_THRESHOLD", "2")
    from config import get_settings

    get_settings.cache_clear()

    dify_route = respx.post("http://dify.test/v1/chat-messages").mock(
        return_value=httpx.Response(
            200,
            json={
                "answer": json.dumps({"reply": "ok", "escalate": False, "lang": "ru"}),
                "conversation_id": "c1",
            },
        )
    )
    respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
    ).mock(return_value=httpx.Response(200, json={}))
    respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/toggle_status"
    ).mock(return_value=httpx.Response(200, json={}))
    respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/labels"
    ).mock(return_value=httpx.Response(200, json={}))

    # Two separate turns: a debounce-window gap between them so they don't
    # collapse into a single flush and accidentally read as one attempt.
    with TestClient(app) as client:
        _post_and_drain(client, _incoming("один и тот же вопрос"))
        _post_and_drain(client, _incoming("один и тот же вопрос"))

    # First turn hit Dify and replied; second turn short-circuited before Dify.
    assert dify_route.call_count == 1


@respx.mock
def test_off_hours_uses_dedicated_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    """Off-hours escalation must send OFF_HOURS_NOTICE (honest "morning"
    text) instead of the generic ESCALATION_NOTICE — and Dify is never
    called because off-hours fires before the debounce window."""
    # Make every clock instant fall inside the off-hours window.
    monkeypatch.setenv("OFF_HOURS_START", "00:00")
    monkeypatch.setenv("OFF_HOURS_END", "23:59")
    from config import get_settings as _gs

    _gs.cache_clear()

    dify_route = respx.post("http://dify.test/v1/chat-messages").mock(
        return_value=httpx.Response(200, json={})
    )
    msg_route = respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
    ).mock(return_value=httpx.Response(200, json={}))
    toggle_route = respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/toggle_status"
    ).mock(return_value=httpx.Response(200, json={}))
    label_route = respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/labels"
    ).mock(return_value=httpx.Response(200, json={}))

    with TestClient(app) as client:
        r = _post(client, _incoming("привет"))

    assert r.json() == {"escalated": "off_hours"}
    assert dify_route.call_count == 0
    # Public notice (off-hours specific) + private note.
    assert msg_route.call_count == 2
    public_notice = json.loads(msg_route.calls[0].request.content)
    assert public_notice["private"] is False
    assert "вне рабочих часов" in public_notice["content"]
    assert "Передаю вас оператору" not in public_notice["content"]
    assert toggle_route.called
    assert label_route.called
    assert json.loads(label_route.calls.last.request.content) == {
        "labels": ["escalated-off-hours"]
    }


@respx.mock
def test_label_failure_does_not_block_escalation() -> None:
    """A 5xx from /labels must not undo mark_escalated — the operator
    still owns the conversation even if the visual label is missing."""
    respx.post("http://dify.test/v1/chat-messages").mock(
        return_value=httpx.Response(
            200,
            json={
                "answer": json.dumps(
                    {"reply": None, "escalate": True, "reason": "sensitive", "lang": "ru"}
                ),
                "conversation_id": "dify-conv-1",
            },
        )
    )
    respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
    ).mock(return_value=httpx.Response(200, json={}))
    respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/toggle_status"
    ).mock(return_value=httpx.Response(200, json={}))
    # Labels endpoint is broken — Chatwoot returning 500 on every retry.
    respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/labels"
    ).mock(return_value=httpx.Response(500, text="boom"))

    with TestClient(app) as client:
        r = _post_and_drain(client, _incoming("дайте оператора"))
        # Conversation is still flagged as escalated despite the label failure.
        assert client.app.state.store.is_escalated(42) is True

    assert r.json() == {"queued": True}
