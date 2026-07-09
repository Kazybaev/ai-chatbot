# _platform/ — общая платформа для модели A½

Разворачивается **один раз** на нашем сервере и обслуживает **всех** managed-клиентов.
Каждый клиент получает логический срез (Account в Chatwoot, app в Dify, instance в
Evolution) + свой лёгкий коннектор (см. `deployments/example/connector.compose.yml`).

Теория и сравнение моделей — `docs/multi_tenant_hosting.md`. Это папка — практическая
обвязка модели **A½**.

> Не путать с корневым `docker-compose.yml`: тот — **полный стек одного клиента**
> (модель A, обычно on-prem у клиента). Здесь — общая платформа под много клиентов.

---

## Что входит в общую платформу

| Компонент | Как разворачивается | Тенантность |
|---|---|---|
| Chatwoot | существующий `chatwoot/` compose, один раз, `STACK_NAME=platform` | Account на клиента |
| Dify | своя инсталляция (или внешний `DIFY_BASE_URL`) | app на клиента |
| Evolution | существующий `evolution/` compose, один раз, `STACK_NAME=platform` | instance на клиента |
| Caddy (80/443) | **этот** `docker-compose.yml` | общий фронт |
| Uptime Kuma | **этот** `docker-compose.yml` | общий мониторинг |
| Per-tenant коннекторы | `deployments/example/connector.compose.yml` × N | по одному на клиента |

## Общая сеть

Ключ к A½ — **одна внешняя docker-сеть** `platform_net`, к которой подключены
Chatwoot, Evolution, Dify (если локальный), фронт-Caddy и **все** коннекторы клиентов.
Так:
- коннектор клиента достаёт `http://chatwoot:3000`, `http://evolution-api:8080`, Dify;
- Chatwoot Agent Bot клиента достаёт его коннектор по имени `http://<кейс>-fastapi:8000`.

Создать один раз:

```bash
docker network create platform_net
```

Затем chatwoot/evolution/dify-compose и каждый connector.compose присоединяются к
`platform_net` как к external-сети (см. их файлы / override).

## Порядок развёртывания (один раз)

```bash
# 0. общая сеть
docker network create platform_net

# 1. общий Chatwoot (один на всех; STACK_NAME=platform)
cd ../../chatwoot
#   в chatwoot/.env: STACK_NAME=platform  (+ секреты)
docker compose run --rm rails bundle exec rails db:chatwoot_prepare
docker compose up -d
cd ../deployments/_platform

# 2. общий Evolution (один на всех; STACK_NAME=platform)
cd ../../evolution
#   в evolution/.env: STACK_NAME=platform (+ AUTHENTICATION_API_KEY)
docker compose up -d
cd ../deployments/_platform

# 3. Dify — своя инсталляция или внешний адрес (DIFY_BASE_URL)

# 4. общий фронт-прокси + Uptime Kuma
cp .env.example .env      # заполнить PUBLIC_DOMAIN, CADDY_EMAIL
docker compose up -d
```

После этого клиенты заводятся по `docs/onboarding_checklist.md` (раздел A½): для
каждого — Account в Chatwoot, app в Dify, instance в Evolution и запуск
`connector.compose.yml`.

## Публичный доступ и каналы

- Наружу торчит **только Caddy** (`chat.<домен>` → Chatwoot). Админки Dify/Evolution/
  Kuma — по IP-allowlist или только VPN (см. `Caddyfile`).
- Push-каналы (Telegram, Instagram/Messenger, веб-виджет) шлют входящие webhook в
  Chatwoot → они приходят на `chat.<домен>`. Если фронт не имеет публичного IP —
  Cloudflare Tunnel на `chat.<домен>` (наружу только пути вебхуков). См.
  `platform_architecture.md` §15.3.
- Коннекторы клиентов наружу **не публикуются** — Chatwoot зовёт их изнутри
  `platform_net`.
