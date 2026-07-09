# Онбординг клиента — регламент интейк → go-live

Воспроизводимый порядок заведения нового клиента (кейса). Опирается на:
`multi_tenant_hosting.md` (какая модель), `deployment_guide.md` (как поднять
стек), `scripts/provision_tenant.py` (скаффолд), `operator_knowledge_intake.md`
и `escalation_matrix.md` (доменная часть).

Сначала — **выбор модели** (см. `multi_tenant_hosting.md` §4):
- **A½ (shared)** — хостим у себя на общей платформе. Дефолт для большинства.
- **A (dedicated)** — полный стек на площадке клиента. Для требований к
  конфиденциальности/периметру данных.

---

## Фаза 0 — Интейк (сбор до старта работ)

Заполняется в манифест `deployments/<кейс>/tenant.json`
(шаблон — `deployments/example/tenant.example.json`).

| Что собрать | Куда | Заметки |
|---|---|---|
| Короткое имя кейса `[a-z0-9-]` | `stack_name` | = имя стека/сети/тома |
| Модель хостинга | `topology` + `governance.hosting` | shared/dedicated; our_servers/client_premises |
| Каналы + доступы | `channels` | номер WA, токен Telegram-бота, IMAP/SMTP, FB/IG-страница, сайт |
| Языки, таймзона, часы работы | `languages`, `timezone`, `off_hours_*` | тексты уведомлений — `fastapi/i18n.py` |
| Операторы (ФИО, email, роль) | `operators` | станут агентами в Chatwoot-аккаунте |
| Канал алёртов (наш дежурный) | `alerts.telegram_*` | watcher/dify-монитор |
| Источники базы знаний | `knowledge_base_sources` | переписки, FAQ, PDF, сайт |
| Правила эскалации, «чувствительные» темы | → `escalation_matrix.md` кейса | что всегда к человеку |
| Бренд/тексты бота | `brand`, `service_name` | косметика |
| Данные/ретеншен/DPA | `governance` | **для our_servers — подписать DPA до go-live** |

Артефакт фазы: заполненный `tenant.json` + решение по модели.

---

## Фаза 1 — Провижининг

### Вариант A½ (shared) — на нашей платформе

Предусловие: общая платформа поднята один раз (`deployments/_platform/README.md`):
Chatwoot, Dify, Evolution, общий Caddy, сеть `platform_net`.

```bash
# 1. скаффолд кейса из манифеста (создаёт deployments/<кейс>/ + .env + секреты)
python scripts/provision_tenant.py deployments/<кейс>/tenant.json

# 2. логический срез клиента на платформе:
#    - Chatwoot: создать Account клиента → id в .env CHATWOOT_ACCOUNT_ID,
#      Access Token → CHATWOOT_API_TOKEN; добавить операторов агентами (доступы)
#    - Dify: импортировать deployments/<кейс>/chatflow.yml как app → DIFY_API_KEY
#    - (если whatsapp) Evolution: python scripts/setup_evolution_instance.py + QR

# 3. поднять коннектор клиента (после заполнения TBD в .env)
python scripts/provision_tenant.py deployments/<кейс>/tenant.json --up
```

Каждый клиент = свой Account + свой контейнер `<кейс>-fastapi` в `platform_net`.
Наружу коннектор не публикуется.

### Вариант A (dedicated) — на площадке клиента

```bash
# 1. скаффолд (topology=dedicated → создаёт .env + chatwoot.env + evolution.env)
python scripts/provision_tenant.py deployments/<кейс>/tenant.json

# 2. разложить env: .env→корневой .env, chatwoot.env→chatwoot/.env,
#    evolution.env→evolution/.env; проставить пароли БД/секреты
# 3. развернуть полный стек по docs/deployment_guide.md (Фазы A и B)
```

---

## Фаза 2 — Каналы

Привязать к Account клиента нужные инбоксы и к каждому — его Agent Bot
(`outgoing_url` из `PROVISION_NOTES.md`):

- **whatsapp** — Evolution instance → API-инбокс.
- **telegram** — нативный Telegram-инбокс (токен @BotFather). Push-канал.
- **email** — нативный IMAP/SMTP-инбокс. Публичный вход не нужен.
- **instagram / messenger** — Meta-приложение + FB-страница. Push-канал.
- **web** — веб-виджет на сайт клиента. Push-канал.

> Push-каналы требуют, чтобы Chatwoot был доступен извне (входящий webhook).
> В A½ — общий `chat.<домен>` через Cloudflare Tunnel (`deployments/_platform/`).
> Детали — `platform_architecture.md` §15.3.

---

## Фаза 3 — База знаний и чатфлоу (доменная, основная работа)

Это главная кастомная часть на клиента (см. `platform_architecture.md` §15.1):

1. Собрать знания по `operator_knowledge_intake.md` → `deployments/<кейс>/knowledge_base.md`.
2. Матрицу эскалаций по `escalation_matrix.md` → `deployments/<кейс>/escalation_matrix.md`.
3. Построить/настроить Dify-чатфлоу → `deployments/<кейс>/chatflow.yml`. Соблюсти
   контракт ответа `{reply, escalate, reason, lang}` (`deployments/example/README.md`).

---

## Фаза 4 — Тест (E2E)

- `python scripts/diag_dify.py` — smoke AI-движка.
- Прогнать сценарии из `escalation_matrix.md` кейса (типовые ответы + все `reason`).
- `python scripts/inject_chatwoot_message.py` — прогон через коннектор без реального канала.
- Проверить реальный канал (написать боту), убедиться в эскалации (status=open, private note, лейбл).

---

## Фаза 5 — Go-live

- Подписан DPA (для our_servers).
- Мониторинг: `python scripts/setup_uptime_kuma.py` (идемпотентен) + алёрты в Telegram.
- Пустить на 10–20% трафика, наблюдать, потом на 100%.

---

## Фаза 6 — Эксплуатация (на клиента)

- **Бэкапы:** A — сервис `backup` в стеке; A½ — общий Chatwoot/Dify/Evolution
  бэкапится на уровне платформы + том `<кейс>-fastapi_data` (SQLite состояния).
- **Еженедельно:** разбор эскалаций `low_confidence` → доулучшение чатфлоу.
- **Метрики:** встроенный dashboard Chatwoot по Account клиента.

---

## Компактный чек-лист

```
[ ] tenant.json заполнен, модель выбрана (A / A½)
[ ] (A½) общая платформа поднята; (A) сервер клиента готов
[ ] provision_tenant.py отработал, секреты в .env
[ ] Chatwoot Account + операторы (доступы разделены)
[ ] Dify app импортирован, DIFY_API_KEY проставлен
[ ] каналы подключены, Agent Bot привязан к инбоксам
[ ] (push-каналы) Chatwoot доступен извне (Cloudflare Tunnel)
[ ] knowledge_base.md + escalation_matrix.md + chatflow.yml готовы
[ ] E2E-сценарии зелёные (ответы + эскалации)
[ ] DPA подписан (our_servers)
[ ] Uptime Kuma + Telegram-алёрты настроены
[ ] запуск на части трафика → 100%
```
