"""Tests for ChatwootClient retry + raise_for_status behaviour."""

from __future__ import annotations

import httpx
import pytest
import respx

from chatwoot import ChatwootClient


@pytest.fixture(autouse=True)
def _no_env_required():
    """These tests instantiate ChatwootClient directly — no settings needed."""
    yield


@pytest.mark.asyncio
async def test_send_message_retries_on_5xx_then_succeeds():
    """500 → 500 → 200 should retry twice and return success."""
    with respx.mock() as router:
        route = router.post(
            "http://cw.test/api/v1/accounts/1/conversations/42/messages"
        ).mock(
            side_effect=[
                httpx.Response(500, text="internal"),
                httpx.Response(502, text="bad gateway"),
                httpx.Response(200, json={}),
            ]
        )
        client = ChatwootClient(
            "http://cw.test", 1, "token",
            retry_attempts=3, retry_base_delay=0.01,
        )
        await client.send_message(42, "hello")
        await client.aclose()
    assert route.call_count == 3


@pytest.mark.asyncio
async def test_send_message_raises_after_exhausted_retries():
    """Persistent 500 should retry, then raise HTTPStatusError."""
    with respx.mock() as router:
        route = router.post(
            "http://cw.test/api/v1/accounts/1/conversations/42/messages"
        ).mock(return_value=httpx.Response(500, text="boom"))
        client = ChatwootClient(
            "http://cw.test", 1, "token",
            retry_attempts=3, retry_base_delay=0.01,
        )
        with pytest.raises(httpx.HTTPStatusError):
            await client.send_message(42, "hello")
        await client.aclose()
    assert route.call_count == 3


@pytest.mark.asyncio
async def test_send_message_does_not_retry_on_4xx():
    """400 / 404 are our bug — fail fast, no retry."""
    with respx.mock() as router:
        route = router.post(
            "http://cw.test/api/v1/accounts/1/conversations/42/messages"
        ).mock(return_value=httpx.Response(404, text="conv not found"))
        client = ChatwootClient(
            "http://cw.test", 1, "token",
            retry_attempts=3, retry_base_delay=0.01,
        )
        with pytest.raises(httpx.HTTPStatusError) as excinfo:
            await client.send_message(42, "hello")
        await client.aclose()
    assert route.call_count == 1
    assert excinfo.value.response.status_code == 404


@pytest.mark.asyncio
async def test_send_message_retries_on_transport_error():
    """ConnectError → ConnectError → 200 should retry twice and succeed."""
    with respx.mock() as router:
        route = router.post(
            "http://cw.test/api/v1/accounts/1/conversations/42/messages"
        ).mock(
            side_effect=[
                httpx.ConnectError("boom"),
                httpx.ConnectError("boom2"),
                httpx.Response(200, json={}),
            ]
        )
        client = ChatwootClient(
            "http://cw.test", 1, "token",
            retry_attempts=3, retry_base_delay=0.01,
        )
        await client.send_message(42, "hello")
        await client.aclose()
    assert route.call_count == 3


@pytest.mark.asyncio
async def test_toggle_status_uses_retry_too():
    """toggle_status goes through the same _request_with_retry path."""
    with respx.mock() as router:
        route = router.post(
            "http://cw.test/api/v1/accounts/1/conversations/42/toggle_status"
        ).mock(
            side_effect=[
                httpx.Response(503, text="overloaded"),
                httpx.Response(200, json={}),
            ]
        )
        client = ChatwootClient(
            "http://cw.test", 1, "token",
            retry_attempts=3, retry_base_delay=0.01,
        )
        await client.toggle_status(42, "open")
        await client.aclose()
    assert route.call_count == 2


@pytest.mark.asyncio
async def test_add_labels_posts_label_list():
    """add_labels POSTs {labels: [...]} to /conversations/{id}/labels."""
    import json as _json

    with respx.mock() as router:
        route = router.post(
            "http://cw.test/api/v1/accounts/1/conversations/42/labels"
        ).mock(return_value=httpx.Response(200, json={}))
        client = ChatwootClient(
            "http://cw.test", 1, "token",
            retry_attempts=3, retry_base_delay=0.01,
        )
        await client.add_labels(42, ["escalated-user-request"])
        await client.aclose()
    assert route.call_count == 1
    body = _json.loads(route.calls.last.request.content)
    assert body == {"labels": ["escalated-user-request"]}
