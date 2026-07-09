import os
from datetime import time
from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# Product/brand name — single source for the log namespace and the FastAPI
# app title. Read from the environment so a deployment can rebrand without
# touching code (set SERVICE_NAME in .env). Per-deployment infra names
# (Docker project, network, volumes) are driven separately by STACK_NAME
# in the compose files.
SERVICE_NAME = os.environ.get("SERVICE_NAME", "supportbot")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    dify_base_url: str
    dify_api_key: str

    chatwoot_base_url: str
    chatwoot_account_id: int
    chatwoot_api_token: str

    bot_hmac_token: str = ""
    # When false, /chatwoot/webhook accepts requests without auth.
    # Chatwoot Agent Bot v4 does NOT sign or token webhooks — the URL itself
    # is the secret. For prod, prefer path-based secret (see bot_webhook_path).
    require_bot_auth: bool = False
    # If set, only POSTs to /chatwoot/webhook/<this-value> are accepted.
    bot_webhook_path: str = ""

    db_path: str = "/data/state.sqlite"
    request_timeout_sec: int = 30
    log_level: str = "INFO"

    off_hours_start: time = Field(default=time(20, 0))
    off_hours_end: time = Field(default=time(9, 0))
    timezone: str = "UTC"

    # Default language for connector-side notices (off-hours, rate-limit,
    # bot-timeout, repeated-question) and for operator-facing labels/notes.
    # Client-facing replies follow the AI engine's detected lang when present.
    # Available: ru | ky | en (add more in i18n.py).
    default_lang: str = "ru"

    repeated_question_threshold: int = 3

    # --- Per-contact rate limit ---------------------------------------
    # If a contact sends more than rate_limit_max_messages within
    # rate_limit_window_sec, the next message escalates with
    # reason=`rate_limited` and the conversation gets the standard
    # already-escalated lockout. Set max_messages to 0 to disable.
    rate_limit_max_messages: int = 30
    rate_limit_window_sec: int = 60

    # --- WhatsApp typing indicator ------------------------------------
    # When the bot is about to call Dify, fire a fire-and-forget
    # `composing` presence to the contact so WhatsApp shows "печатает..."
    # for the duration of the LLM call. Pure UX — does NOT change real
    # latency. Best-effort: any error from Evolution (unpaired contact,
    # transient failure) is logged and ignored.
    typing_indicator_enabled: bool = True
    typing_indicator_delay_ms: int = 8000

    # Debounce window for combining short user messages into one Dify turn.
    # When a new message arrives within this window, the previous one is
    # held back and (if a Dify call is already in flight) cancelled, so the
    # user's burst of short messages is sent as a single combined query.
    debounce_ms: int = 2500

    # Stale-conversation auto-close: conversations in `pending` or `open`
    # status with no activity for this many hours get auto-resolved by
    # the janitor task. Set hours to 0 to disable entirely.
    #
    # Tiered: bot-handled conversations close faster than ones already
    # handed to an operator — otherwise an operator who didn't reply over
    # the weekend would come back to closed chats. The escalated tier
    # covers Friday-night escalations being safe until Monday morning.
    stale_conversation_hours: int = 12
    stale_escalated_hours: int = 72
    # Janitor sweep frequency. Replaces the old once-per-day schedule.
    janitor_interval_minutes: int = 60

    # --- Hybrid context after auto-close ------------------------------
    # When a customer writes a new message after an auto-closed (or
    # manually resolved) conversation, we want some continuity without
    # carrying unbounded history. Three tiers, based on age since the
    # customer's last message:
    #   * <= retention_hours  → reuse the existing dify_conversation_id
    #                           (Dify keeps the session in its own DB,
    #                           zero extra tokens)
    #   * <= history_max_age_days → fresh Dify session + prefix the user
    #                               query with the last
    #                               history_message_count messages from
    #                               Chatwoot
    #   * else → fresh session, no history
    dify_session_retention_hours: int = 24
    dify_history_max_age_days: int = 30
    dify_history_message_count: int = 6

    # --- WhatsApp session watcher -------------------------------------
    # Polls Evolution's connectionState; on degraded state attempts ONE
    # restart and then alerts via Telegram if recovery fails. See
    # fastapi/watcher.py for the state machine.
    evolution_base_url: str = "http://evolution-api:8080"
    evolution_api_key: str = ""
    evolution_instance_name: str = "supportbot"
    watcher_enabled: bool = True
    watcher_interval_sec: int = 60
    watcher_degraded_threshold_sec: int = 120

    # --- Telegram alerts ----------------------------------------------
    # Reused by the watcher. Same values as setup_uptime_kuma.py reads.
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    # --- Dify-down detector -------------------------------------------
    # When more than `dify_failure_alert_threshold` `bot_timeout`
    # escalations occur within `dify_failure_window_sec`, a Telegram
    # alert is sent. `cooldown_sec` suppresses repeat alerts during a
    # sustained outage; a recovery alert is sent on the first success
    # after the alert fired.
    dify_failure_window_sec: int = 600
    dify_failure_alert_threshold: int = 5
    dify_failure_alert_cooldown_sec: int = 1800


@lru_cache
def get_settings() -> Settings:
    return Settings()
