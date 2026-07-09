# Оверлей кейса — шаблон

Скопируйте эту папку в `deployments/<кейс>/` и заполните.

| Файл | Назначение |
|---|---|
| `chatflow.yml` | AI-чатфлоу кейса (Dify-экспорт или иной движок). Должен соблюдать контракт ответа (ниже). |
| `knowledge_base.md` | заполненная база знаний (по `docs/operator_knowledge_intake.md`). |
| `escalation_matrix.md` | заполненная матрица эскалаций (по `docs/escalation_matrix.md`). |
| `docs/` | ops-доки конкретного деплоя: runbook, онбординг операторов, топология/бэкапы. |
| `env.sample` | значения env под кейс — влить в `.env` / `chatwoot/.env` / `evolution/.env`. |

## Контракт ответа AI-движка

Движок обязан вернуть в поле `answer` строку c JSON (или сразу объект):

```json
{ "reply": "<текст ответа, либо пусто если escalate=true>", "escalate": false, "reason": null, "lang": "ru" }
```

Разбор — в `fastapi/dify.py`. Невалидный JSON трактуется как обычный
текстовый ответ (`escalate=false`) — бот не падает на «сыром» ответе
модели. Допустимые `reason` для эскалации со стороны движка:
`user_request`, `out_of_scope`, `sensitive`, `frustration`,
`low_confidence` (см. `docs/escalation_matrix.md` §3 и
`docs/platform_architecture.md` §4.3).
