import asyncio
import hashlib
import hmac
import json
import logging
import re
import time as _time
from contextlib import asynccontextmanager
from datetime import datetime, time
from typing import Optional
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, HTTPException, Request, status

import i18n
from chatwoot import ChatwootClient
from config import SERVICE_NAME, Settings, get_settings
from db import Store
from debouncer import MessageDebouncer
from dify import DifyClient, DifyReply
from dify_monitor import DifyFailureMonitor
from evolution import EvolutionClient
from janitor import StaleConversationCloser
from logging_config import configure_logging
from notifier import TelegramNotifier
from watcher import WhatsAppSessionWatcher

logger = logging.getLogger(f"{SERVICE_NAME}.connector")

# Client-facing notices + operator reason labels are localized in i18n.py,
# selected per message by language (DEFAULT_LANG / the AI engine's lang).


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    configure_logging(settings.log_level)
    app.state.settings = settings
    app.state.store = Store(settings.db_path)
    app.state.chatwoot = ChatwootClient(
        settings.chatwoot_base_url,
        settings.chatwoot_account_id,
        settings.chatwoot_api_token,
        timeout=settings.request_timeout_sec,
    )
    app.state.dify = DifyClient(
        settings.dify_base_url,
        settings.dify_api_key,
        timeout=settings.request_timeout_sec,
    )
    # Notifier + Dify-down monitor must exist before _flush is defined so
    # the debouncer's replay path (which may immediately flush orphan
    # messages on startup) has a working alert target. Evolution + watcher
    # come right after — they reuse the same notifier instance.
    app.state.telegram = TelegramNotifier(
        settings.telegram_bot_token,
        settings.telegram_chat_id,
    )
    app.state.dify_monitor = DifyFailureMonitor(
        store=app.state.store,
        notifier=app.state.telegram,
        settings=settings,
    )

    async def _flush(conv_id: int, contact_id: int, combined_text: str) -> None:
        await _process_message(
            settings=settings,
            store=app.state.store,
            chatwoot=app.state.chatwoot,
            dify=app.state.dify,
            dify_monitor=app.state.dify_monitor,
            conv_id=conv_id,
            contact_id=contact_id,
            user_text=combined_text,
        )

    app.state.debouncer = MessageDebouncer(
        debounce_ms=settings.debounce_ms,
        flush_callback=_flush,
        store=app.state.store,
    )
    # Recover any pending rows left behind by a previous crash before
    # the webhook starts accepting new traffic. Failure to replay is
    # not fatal — rows stay in SQLite and will be picked up by the next
    # restart or pruned by the janitor if too old.
    try:
        replayed = await app.state.debouncer.replay_pending()
        if replayed:
            logger.info("debouncer replayed pending messages", extra={"count": replayed})
    except Exception:
        logger.exception("debouncer replay failed — orphan rows remain in DB")

    app.state.janitor = StaleConversationCloser(
        chatwoot=app.state.chatwoot,
        store=app.state.store,
        settings=settings,
    )
    app.state.janitor.start()

    app.state.evolution = EvolutionClient(
        settings.evolution_base_url,
        settings.evolution_api_key,
        timeout=settings.request_timeout_sec,
    )
    app.state.watcher = WhatsAppSessionWatcher(
        evolution=app.state.evolution,
        notifier=app.state.telegram,
        settings=settings,
    )
    app.state.watcher.start()

    try:
        yield
    finally:
        await app.state.watcher.shutdown()
        await app.state.janitor.shutdown()
        await app.state.debouncer.shutdown()
        await app.state.evolution.aclose()
        await app.state.telegram.aclose()
        await app.state.chatwoot.aclose()
        await app.state.dify.aclose()


app = FastAPI(title=f"{SERVICE_NAME} connector", lifespan=lifespan)


@app.get("/health")
async def health(request: Request) -> dict:
    watcher: Optional[WhatsAppSessionWatcher] = getattr(request.app.state, "watcher", None)
    return {
        "status": "ok",
        "watcher": watcher.status if watcher else None,
    }


BODY_TOKEN_KEYS = ("api_access_token", "bot_token", "access_token", "agent_token")


def _verify_auth(
    settings: Settings,
    raw_body: bytes,
    headers: dict[str, str],
    body: dict,
) -> None:
    """Optional auth check.

    Chatwoot v4 Agent Bot does NOT sign or token webhooks — the bot's
    `outgoing_url` itself is the secret, and the bot listens only inside
    the docker network. So by default we don't require auth.

    If `require_bot_auth=true` is set, we still verify either:
      - the bot access_token in the JSON body (any of BODY_TOKEN_KEYS), or
      - an HMAC-SHA256 hex digest in X-Chatwoot-Signature header.

    For stronger prod posture, set `bot_webhook_path=<long-random>` and put
    the same value in Chatwoot's bot outgoing_url. The path becomes the
    shared secret and is enforced at the route layer, not here.
    """
    if not settings.require_bot_auth:
        return

    expected = settings.bot_hmac_token
    if not expected:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "require_bot_auth=true but bot_hmac_token is empty",
        )

    for key in BODY_TOKEN_KEYS:
        token = body.get(key)
        if isinstance(token, str) and hmac.compare_digest(token, expected):
            return

    sig = headers.get("x-chatwoot-signature")
    if sig:
        digest = hmac.new(expected.encode(), raw_body, hashlib.sha256).hexdigest()
        if hmac.compare_digest(digest, sig):
            return

    # Log shapes only, never values — headers carry api_access_token and
    # the body can contain customer PII; both end up in Dozzle otherwise.
    logger.warning(
        "auth FAIL.  header_keys=%s  body_keys=%s  has_signature=%s",
        sorted(headers),
        sorted(body) if isinstance(body, dict) else type(body).__name__,
        bool(sig),
    )
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "auth failed")


def _is_off_hours(settings: Settings) -> bool:
    now = datetime.now(ZoneInfo(settings.timezone)).time()
    start, end = settings.off_hours_start, settings.off_hours_end
    if start <= end:
        return start <= now < end
    # Window crosses midnight, e.g. 20:00..09:00.
    return now >= start or now < end


# Phone identifiers can show up under a few shapes depending on Chatwoot
# version: `sender.identifier`, `sender.phone_number`, sometimes prefixed
# with `+`, sometimes suffixed with `@s.whatsapp.net`. Evolution wants
# digits only.
_PHONE_DIGITS = re.compile(r"\D+")


def _extract_whatsapp_number(payload: dict) -> Optional[str]:
    sender = payload.get("sender")
    if not isinstance(sender, dict):
        sender = {}
    # Chatwoot can send `"meta": null` (and in theory `"sender": null`
    # inside it) — every hop needs a None guard, or this crashes inside
    # the webhook handler AFTER the dedup mark and the retry gets
    # dropped as a duplicate.
    conv_meta = (payload.get("conversation") or {}).get("meta")
    meta_sender = conv_meta.get("sender") if isinstance(conv_meta, dict) else None
    candidates = (
        sender.get("identifier"),
        sender.get("phone_number"),
        meta_sender.get("identifier") if isinstance(meta_sender, dict) else None,
    )
    for raw in candidates:
        if not isinstance(raw, str):
            continue
        # Strip `@s.whatsapp.net` / `@c.us` and any non-digit characters.
        digits = _PHONE_DIGITS.sub("", raw.split("@", 1)[0])
        if digits:
            return digits
    return None


# Strong references to fire-and-forget tasks. The event loop only keeps
# weak refs to tasks, so a bare `asyncio.create_task(...)` can be garbage-
# collected mid-flight; the done-callback drops the ref once finished.
_background_tasks: set[asyncio.Task] = set()


def _spawn_background(coro) -> None:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


def _fire_typing_indicator(
    evolution: "EvolutionClient",
    instance: str,
    number: Optional[str],
    delay_ms: int,
) -> None:
    """Fire a fire-and-forget `composing` presence.

    Best-effort UX hint — never blocks the request. Errors are swallowed
    inside `EvolutionClient.send_presence` and logged.
    """
    if not number:
        return
    _spawn_background(evolution.send_presence(instance, number, "composing", delay_ms))


@app.post("/chatwoot/webhook")
@app.post("/chatwoot/webhook/{path_secret}")
async def chatwoot_webhook(request: Request, path_secret: str = "") -> dict:
    settings: Settings = request.app.state.settings
    if settings.bot_webhook_path:
        if not hmac.compare_digest(path_secret, settings.bot_webhook_path):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")
    raw = await request.body()
    try:
        payload = json.loads(raw or b"{}")
    except json.JSONDecodeError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid json")
    _verify_auth(settings, raw, {k.lower(): v for k, v in request.headers.items()}, payload)

    event = payload.get("event")
    conversation = payload.get("conversation") or {}
    conv_id = conversation.get("id")
    store: Store = request.app.state.store

    # Idempotency: Chatwoot retries webhooks on our 5xx (and occasionally
    # double-fires on its own, particularly during deploys). Without
    # dedup the bot would double-reply, double-bump the repeat counter,
    # and double-charge the Dify token budget. Only `message_created` is
    # deduped — state-change events (resolved/pending/updated) are
    # naturally idempotent and may legitimately repeat over a long
    # conversation lifecycle.
    event_key: Optional[str] = None
    if event == "message_created":
        msg_id = payload.get("id")
        if msg_id is not None:
            event_key = f"msg:{msg_id}"
            if not store.try_mark_event(event_key):
                logger.info(
                    "duplicate message_created webhook — skipping",
                    extra={"event_key": event_key, "conv_id": conv_id},
                )
                return {"skipped": "duplicate"}

    # The dedup mark above is taken BEFORE processing, so an unexpected
    # crash below would turn Chatwoot's retry into a dropped "duplicate"
    # and silently lose the message. Release the claim on failure so the
    # retry is processed.
    try:
        return await _handle_event(
            request,
            settings=settings,
            store=store,
            event=event,
            payload=payload,
            conversation=conversation,
            conv_id=conv_id,
        )
    except Exception:
        if event_key is not None:
            store.unmark_event(event_key)
        raise


async def _handle_event(
    request: Request,
    *,
    settings: Settings,
    store: Store,
    event: Optional[str],
    payload: dict,
    conversation: dict,
    conv_id: Optional[int],
) -> dict:
    """Webhook processing after auth + dedup. Split out of
    `chatwoot_webhook` so the caller can release the idempotency claim
    when this raises."""
    # Any handover back to the bot (Resolve, Mark-as-Pending, or auto-reopen
    # to pending) clears our escalation lockout and the stale Dify session,
    # so the next message starts a fresh dialogue.
    if conv_id and _is_handover_back_to_bot(event, payload, conversation):
        store.clear_escalation(conv_id)
        logger.info(
            "handover detected — escalation flag cleared",
            extra={"conv_id": conv_id, "event": event},
        )
        return {"reset": True}

    if event != "message_created":
        return {"skipped": "event"}
    if payload.get("message_type") != "incoming":
        return {"skipped": "message_type"}
    if conversation.get("status") != "pending":
        return {"skipped": "status"}

    user_text = (payload.get("content") or "").strip()
    contact_id = (payload.get("sender") or {}).get("id") or conv_id
    attachments = payload.get("attachments") or []
    if not conv_id or (not user_text and not attachments):
        return {"skipped": "empty"}

    # Safety net: a `pending` incoming message means Chatwoot considers
    # the bot to be the current owner. If we still have an escalation
    # flag set, the status-change event that should have cleared it
    # never arrived (race, dropped webhook, or unusual reopen path).
    # Clear it here and process the message — operator intent is clear.
    if store.is_escalated(conv_id):
        logger.info(
            "incoming pending message while flagged — clearing stale lockout",
            extra={"conv_id": conv_id},
        )
        store.clear_escalation(conv_id)

    # Per-contact rate limit. Counts EVERY incoming message (text or
    # attachment) so a voice-note spam burst is throttled the same as
    # text spam. Fires before off-hours and media so an abuser doesn't
    # get the standard off-hours notice (which would tell them "wait
    # until 09:00" and invite them to keep sending). The lockout is the
    # same mark_escalated path so subsequent messages return
    # `already_escalated` until an operator resolves the conversation.
    if settings.rate_limit_max_messages > 0:
        recent = store.record_message_and_count(
            contact_id, settings.rate_limit_window_sec
        )
        if recent > settings.rate_limit_max_messages:
            chatwoot: ChatwootClient = request.app.state.chatwoot
            logger.warning(
                "rate limit exceeded — escalating",
                extra={
                    "conv_id": conv_id,
                    "contact_id": contact_id,
                    "count": recent,
                    "window_sec": settings.rate_limit_window_sec,
                    "max": settings.rate_limit_max_messages,
                },
            )
            await _escalate(chatwoot, conv_id, reason="rate_limited", lang=settings.default_lang, default_lang=settings.default_lang, store=store)
            return {"escalated": "rate_limited", "count": recent}

    # Media handling. Any attachment (image / audio / video / file /
    # voice / sticker / location / contact) bypasses Dify with a polite
    # "please re-send as text" notice. We don't escalate — the user is
    # likely to follow up with a text question and we want the bot to
    # keep handling it. Captions are dropped along with the media to
    # avoid sending two replies (one for text, one for media) which
    # would confuse the user.
    if attachments:
        chatwoot = request.app.state.chatwoot
        notice = i18n.notice("media", settings.default_lang)
        try:
            await chatwoot.send_message(conv_id, notice)
        except httpx.HTTPError as exc:
            logger.warning(
                "media notice send failed",
                extra={
                    "conv_id": conv_id,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
            )
        logger.info(
            "media attachment — sent unsupported notice",
            extra={
                "conv_id": conv_id,
                "attachments": len(attachments),
                "types": [a.get("file_type") for a in attachments if isinstance(a, dict)],
                "had_caption": bool(user_text),
            },
        )
        return {"skipped": "media", "count": len(attachments)}

    # Off-hours bypass: respond immediately without burning a debounce window.
    if _is_off_hours(settings):
        chatwoot = request.app.state.chatwoot
        await _escalate(chatwoot, conv_id, reason="off_hours", lang=settings.default_lang, default_lang=settings.default_lang, store=store)
        return {"escalated": "off_hours"}

    # Best-effort typing indicator. Fires immediately on the message
    # that's about to enter the debounce window so the user sees
    # "печатает..." for the full debounce + Dify wait, not just after
    # we start the LLM call. Refreshed on every subsequent message in
    # the burst (each one resets the WhatsApp-side presence timer).
    if settings.typing_indicator_enabled:
        _fire_typing_indicator(
            request.app.state.evolution,
            settings.evolution_instance_name,
            _extract_whatsapp_number(payload),
            settings.typing_indicator_delay_ms,
        )

    debouncer: MessageDebouncer = request.app.state.debouncer
    await debouncer.enqueue(conv_id, contact_id, user_text)
    return {"queued": True}


def _is_handover_back_to_bot(event: Optional[str], payload: dict, conversation: dict) -> bool:
    """Did Chatwoot just hand the conversation back to the bot?

    Triggers we treat as handover (all clear the escalation lockout and
    stale Dify session id so the next customer message starts fresh):
      - `conversation_resolved` — operator clicked Resolve
      - `conversation_status_changed` → `resolved` or `pending`
        (covers Mark-as-Pending and any reopen-to-pending)
      - `conversation_updated` with `status == resolved` — fallback for
        installs that only emit the generic update event.

    `conversation_updated` with `pending` is deliberately NOT a handover:
    Chatwoot fires that event on routine attribute bumps (incl. on every
    incoming message in some versions, via last_activity_at), and the
    clear would wipe the repeat counter between turns — the
    repeated_question detector would never reach its threshold. A real
    reopen-to-pending handover is still caught by
    `conversation_status_changed` and by the incoming-pending-message
    safety net in `chatwoot_webhook`.
    """
    if event == "conversation_resolved":
        return True
    if event == "conversation_status_changed":
        changed = payload.get("changed_attributes") or {}
        status_change = changed.get("status") or {}
        new_status: Optional[str] = None
        if isinstance(status_change, dict):
            new_status = status_change.get("current_value")
        elif isinstance(status_change, list) and len(status_change) >= 2:
            new_status = status_change[1]
        if new_status in ("resolved", "pending"):
            return True
    if event == "conversation_updated" and conversation.get("status") == "resolved":
        return True
    return False


def _format_history_prefix(messages: list[dict], limit: int) -> str:
    """Build the context block injected on the warm path of context loading.

    Filters Chatwoot's message stream down to user/bot text turns
    (drops private notes, activity/system events, and empty/attachment-
    only messages), keeps the last `limit`, and emits a compact Russian-
    labelled block. Output has a trailing newline so callers can simply
    prepend it to the current user query.
    """
    def _created_at(m: dict) -> float:
        ts = m.get("created_at")
        return float(ts) if isinstance(ts, (int, float)) else 0.0

    # Chatwoot can return messages in either chronological or reverse
    # order depending on version. Sort by created_at (epoch seconds) so
    # the prefix always reads oldest→newest and the tail slice below
    # picks the most RECENT turns, not the oldest. Stable sort preserves
    # the incoming order for messages without a usable created_at.
    ordered = sorted(
        (m for m in messages if isinstance(m, dict)),
        key=_created_at,
    )
    pairs: list[tuple[str, str]] = []
    for m in ordered:
        mtype = m.get("message_type")
        # 0 = incoming (customer), 1 = outgoing (bot/operator).
        # 2 = activity (system events), 3 = template — both ignored.
        if mtype not in (0, 1):
            continue
        if m.get("private"):
            continue
        content = (m.get("content") or "").strip()
        if not content:
            continue
        speaker = "Клиент" if mtype == 0 else "Ассистент"
        pairs.append((speaker, content))
    pairs = pairs[-limit:]
    if not pairs:
        return ""
    lines = ["[Контекст из предыдущего обращения]"]
    lines.extend(f"{speaker}: {content}" for speaker, content in pairs)
    lines.append("[Текущий вопрос]")
    return "\n".join(lines) + "\n"


async def _load_dify_context(
    *,
    settings: Settings,
    store: Store,
    chatwoot: ChatwootClient,
    conv_id: int,
) -> tuple[Optional[str], str]:
    """Three-tier picker: hot reuse / warm history-prefix / cold reset.

    Returns `(dify_conversation_id_to_pass, history_prefix)` where the
    caller prepends `history_prefix` to the user query and forwards
    the conv-id (which may be None) to Dify.

    Tier picked on age since the customer's last message:
      * `<= dify_session_retention_hours` → reuse existing conv-id, no
        prefix. Dify keeps the session in its own DB, zero extra tokens.
      * `<= dify_history_max_age_days` → fresh session + last
        `dify_history_message_count` messages from Chatwoot as prefix.
        Bounded token cost on the first message after the gap; later
        messages in the same revived conversation hit the hot path
        again because last_message_at is freshly bumped.
      * `>` → fresh session, no prefix.
    """
    dify_conv_id = store.get_dify_conversation_id(conv_id)
    last_msg_at = store.get_last_message_at(conv_id)
    if last_msg_at is None:
        # First-ever message for this conversation — no context exists.
        return dify_conv_id, ""

    age_sec = _time.time() - last_msg_at
    hot_window_sec = settings.dify_session_retention_hours * 3600
    warm_window_sec = settings.dify_history_max_age_days * 86400

    if age_sec <= hot_window_sec:
        return dify_conv_id, ""

    if age_sec <= warm_window_sec:
        try:
            messages = await chatwoot.list_messages(conv_id)
        except httpx.HTTPError as exc:
            logger.warning(
                "history fetch failed — falling back to fresh session w/o prefix",
                extra={
                    "conv_id": conv_id,
                    "age_sec": int(age_sec),
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
            )
            return None, ""
        prefix = _format_history_prefix(messages, settings.dify_history_message_count)
        logger.info(
            "warm context: prefix from Chatwoot history",
            extra={
                "conv_id": conv_id,
                "age_sec": int(age_sec),
                "prefix_chars": len(prefix),
            },
        )
        return None, prefix

    logger.info(
        "cold context: starting fresh",
        extra={"conv_id": conv_id, "age_sec": int(age_sec)},
    )
    return None, ""


async def _process_message(
    *,
    settings: Settings,
    store: Store,
    chatwoot: ChatwootClient,
    dify: DifyClient,
    dify_monitor: DifyFailureMonitor,
    conv_id: int,
    contact_id: int,
    user_text: str,
) -> None:
    """Run the Dify call + Chatwoot reply for a (possibly aggregated) user turn.

    Called by MessageDebouncer after the debounce window expires. The
    repeat-question counter is bumped here (once per turn, not once per
    raw message) so a burst of short messages counts as one attempt.
    Context loading (hot/warm/cold) runs BEFORE the bump so the age
    check sees the previous turn's timestamp, not the one we're about
    to write.
    """
    dify_conv_id, history_prefix = await _load_dify_context(
        settings=settings, store=store, chatwoot=chatwoot, conv_id=conv_id
    )

    repeat_count = store.bump_repeat_counter(conv_id, user_text)
    if repeat_count >= settings.repeated_question_threshold:
        await _escalate(chatwoot, conv_id, reason="repeated_question", lang=settings.default_lang, default_lang=settings.default_lang, store=store)
        return

    final_query = history_prefix + user_text if history_prefix else user_text
    logger.info(
        "→ dify",
        extra={
            "conv_id": conv_id,
            "dify_conv_id": dify_conv_id,
            "has_history_prefix": bool(history_prefix),
            "text": user_text[:120],
        },
    )
    try:
        reply: DifyReply = await dify.chat(
            query=final_query,
            user=f"chatwoot-{contact_id}",
            conversation_id=dify_conv_id,
        )
    except httpx.HTTPStatusError as exc:
        logger.warning(
            "Dify HTTP error",
            extra={
                "conv_id": conv_id,
                "status_code": exc.response.status_code,
                "response_body": exc.response.text[:500],
            },
        )
        await dify_monitor.record_failure(conv_id)
        await _escalate(chatwoot, conv_id, reason="bot_timeout", lang=settings.default_lang, default_lang=settings.default_lang, store=store)
        return
    except httpx.TimeoutException as exc:
        logger.warning("Dify timeout", extra={"conv_id": conv_id, "error": str(exc)})
        await dify_monitor.record_failure(conv_id)
        await _escalate(chatwoot, conv_id, reason="bot_timeout", lang=settings.default_lang, default_lang=settings.default_lang, store=store)
        return
    except httpx.HTTPError as exc:
        logger.warning(
            "Dify transport error",
            extra={"conv_id": conv_id, "error_type": type(exc).__name__, "error": str(exc)},
        )
        await dify_monitor.record_failure(conv_id)
        await _escalate(chatwoot, conv_id, reason="bot_timeout", lang=settings.default_lang, default_lang=settings.default_lang, store=store)
        return

    # Reaching this point means Dify replied — close any open Dify-down
    # incident in the monitor (fires one recovery alert via Telegram).
    await dify_monitor.record_success()

    logger.info(
        "← dify",
        extra={
            "conv_id": conv_id,
            "escalate": reply.escalate,
            "reason": reply.reason,
            "lang": reply.lang,
            "reply_len": len(reply.reply) if reply.reply else 0,
        },
    )

    if reply.conversation_id and reply.conversation_id != dify_conv_id:
        store.set_dify_conversation_id(conv_id, reply.conversation_id)

    if reply.escalate:
        await _escalate(
            chatwoot, conv_id,
            reason=reply.reason or "low_confidence",
            lang=reply.lang or settings.default_lang,
            default_lang=settings.default_lang,
            store=store,
        )
        return

    if reply.reply:
        try:
            await chatwoot.send_message(conv_id, reply.reply)
        except httpx.HTTPError as exc:
            logger.warning(
                "chatwoot send_message failed after Dify reply — message lost",
                extra={
                    "conv_id": conv_id,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                    "reply_len": len(reply.reply),
                },
            )


async def _escalate(
    chatwoot: ChatwootClient,
    conversation_id: int,
    *,
    reason: str,
    lang: str,
    default_lang: str,
    store: Optional[Store] = None,
) -> None:
    """Send escalation notice + private note + toggle to `open`.

    Each Chatwoot call is independent — if the user-facing notice fails,
    we still try to flip status so the conversation lands in the operator
    queue. The local escalation flag is set last and only if at least the
    toggle succeeded; otherwise the safety-net in `chatwoot_webhook` will
    re-attempt on the next incoming message rather than silently locking
    the user out of a bot that never delivered the handover.
    """
    if reason == "rate_limited":
        notice = i18n.notice("rate_limit", lang)
    elif reason == "off_hours":
        notice = i18n.notice("off_hours", lang)
    else:
        notice = i18n.notice("escalation", lang)

    try:
        await chatwoot.send_message(conversation_id, notice)
    except httpx.HTTPError as exc:
        logger.warning(
            "escalation public notice failed",
            extra={"conv_id": conversation_id, "reason": reason, "error": str(exc)},
        )
    try:
        await chatwoot.send_private_note(conversation_id, i18n.private_note(reason, default_lang))
    except httpx.HTTPError as exc:
        logger.warning(
            "escalation private note failed",
            extra={"conv_id": conversation_id, "reason": reason, "error": str(exc)},
        )
    try:
        await chatwoot.toggle_status(conversation_id, "open")
    except httpx.HTTPError as exc:
        logger.warning(
            "escalation toggle_status failed — leaving local lockout unset",
            extra={"conv_id": conversation_id, "reason": reason, "error": str(exc)},
        )
        return
    if store is not None:
        store.mark_escalated(conversation_id)
    # Label is best-effort and runs AFTER mark_escalated — losing it
    # only hurts operator visibility, not correctness. Labels must
    # exist in Chatwoot (Settings → Labels) for proper rendering; if
    # the admin hasn't created them yet the API still accepts the call.
    escalation_label = f"escalated-{reason.replace('_', '-')}"
    try:
        await chatwoot.add_labels(conversation_id, [escalation_label])
    except httpx.HTTPError as exc:
        logger.warning(
            "escalation label set failed",
            extra={
                "conv_id": conversation_id,
                "reason": reason,
                "label": escalation_label,
                "error": str(exc),
            },
        )
