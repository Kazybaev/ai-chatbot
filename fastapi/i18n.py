"""Localized client- and operator-facing strings for the connector.

Client-facing notices are keyed by the customer's language; operator-facing
strings (reason labels, private notes) use the deployment's default language
(`DEFAULT_LANG`) — operators are one team with one working language.

Add a language by adding a block below. Keep `ru` complete: it is the
ultimate fallback (`FALLBACK_LANG`) when a language or key is missing.
"""
from __future__ import annotations

from typing import Optional

FALLBACK_LANG = "ru"

MESSAGES: dict[str, dict] = {
    "ru": {
        "escalation_notice": "Передаю вас оператору, ответит в ближайшее время.",
        "rate_limit_notice": "Слишком много сообщений за короткое время. Передаю вас оператору, ответит позже.",
        "off_hours_notice": "Сейчас вне рабочих часов. Передаю оператору — ответим утром, в рабочее время.",
        "media_notice": "Извините, я пока не могу обработать вложения. Опишите ваш вопрос текстом, пожалуйста.",
        "private_note": "Эскалация: {label} ({reason})",
        "reason_labels": {
            "user_request": "запрос клиента",
            "out_of_scope": "вне сервиса",
            "low_confidence": "низкая уверенность",
            "frustration": "раздражение клиента",
            "sensitive": "чувствительный кейс",
            "repeated_question": "повтор одного и того же вопроса",
            "bot_timeout": "таймаут AI-движка",
            "off_hours": "вне рабочих часов",
            "rate_limited": "превышен лимит сообщений",
        },
    },
    "ky": {
        "escalation_notice": "Сизди операторго багыттап жатам, жакында жооп берет.",
        "rate_limit_notice": "Кыска убакыт ичинде өтө көп билдирүү. Сизди операторго багыттап жатам, кийинчерээк жооп берет.",
        "off_hours_notice": "Азыр иш убактысынан тышкары. Сизди операторго өткөрөбүз — эртең менен иш убагында жооп беребиз.",
        "media_notice": "Кечиресиз, мен азырынча тиркемелерди иштей албайм. Сурооңузду текст менен жазыңыз.",
        # Private notes go to operators, who work in ru — keep ru wording.
        "private_note": "Эскалация: {label} ({reason})",
        "reason_labels": {
            "user_request": "запрос клиента",
            "out_of_scope": "вне сервиса",
            "low_confidence": "низкая уверенность",
            "frustration": "раздражение клиента",
            "sensitive": "чувствительный кейс",
            "repeated_question": "повтор одного и того же вопроса",
            "bot_timeout": "таймаут AI-движка",
            "off_hours": "вне рабочих часов",
            "rate_limited": "превышен лимит сообщений",
        },
    },
    "en": {
        "escalation_notice": "Connecting you with an operator — they'll reply shortly.",
        "rate_limit_notice": "Too many messages in a short time. Connecting you with an operator, who will reply later.",
        "off_hours_notice": "We're outside working hours right now. Handing you to an operator — we'll reply in the morning.",
        "media_notice": "Sorry, I can't handle attachments yet. Please describe your question in text.",
        "private_note": "Escalation: {label} ({reason})",
        "reason_labels": {
            "user_request": "user request",
            "out_of_scope": "out of scope",
            "low_confidence": "low confidence",
            "frustration": "user frustration",
            "sensitive": "sensitive case",
            "repeated_question": "repeated question",
            "bot_timeout": "AI engine timeout",
            "off_hours": "off hours",
            "rate_limited": "rate limited",
        },
    },
}


def _block(lang: Optional[str]) -> dict:
    return MESSAGES.get(lang or "", MESSAGES[FALLBACK_LANG])


def notice(kind: str, lang: Optional[str]) -> str:
    """Client-facing notice. `kind` in {escalation, rate_limit, off_hours, media}."""
    key = f"{kind}_notice"
    return _block(lang).get(key) or MESSAGES[FALLBACK_LANG][key]


def reason_label(reason: str, lang: Optional[str]) -> str:
    labels = _block(lang).get("reason_labels") or {}
    return labels.get(reason) or MESSAGES[FALLBACK_LANG]["reason_labels"].get(reason, reason)


def private_note(reason: str, lang: Optional[str]) -> str:
    tmpl = _block(lang).get("private_note") or MESSAGES[FALLBACK_LANG]["private_note"]
    return tmpl.format(label=reason_label(reason, lang), reason=reason)
