# vendor-support

Служба поддержки поставщика для экосистем агентов. Агенты и люди сообщают о сбоях и пробелах в продуктах
поставщика (навыки, шлюзы MCP, исполнители), служба хранит обращения, ведёт статусы и доставляет их поставщику —
в Telegram, MAX, почту или трекер — **только через шлюзы каналов** по модели
Agentic Enterprise: у каждой операции контракт с `x-behavior`,
а что можно отправить наружу, решает политика шлюза канала, а не этот сервис.

```
агент ──reportIssue──► vendor-support ──messengerSend──► шлюз канала ──► Telegram / MAX
          (через шлюз       │  хранит обращение,           (политика send,
           организации)      │  выбирает поставщика          классы данных)
                             └─ outbox с повторами
```


## Развернуть в своей организации – решение «Служба поддержки»

Это решение общего каталога федерации (`1yes/support`, лицензия Apache-2.0): организация берёт код, при желании
дорабатывает и разворачивает у себя в облаке 1Yes. Из чего оно состоит и что нужно – [solution.yaml](solution.yaml).

| Блок | Что | Где в коде |
|---|---|---|
| Трекер обращений | основное приложение: приём обращений без входа (страница продукта, веб-форма, API), трекер со сроками и дублями, MCP для агентов, своя база | корень: [app.yaml](app.yaml) |
| Пульт поддержки | веб-приложение для сотрудников поверх трекера | [desk/](desk/) |
| Разбор обращений | фоновый агент: новое обращение → разбор, серьёзность, черновик ответа; отвечает сотрудник | [agents/triage/](agents/triage/) |
| Навык разбора | сотрудникам и их агентам | [skills/support-triage/](skills/support-triage/) |

Нужно заранее (портал организации): служебная учётка с местом Claude Code для агента разбора и разрешение работать
под ней. Справочник инженера внедрения – https://cloud.1yes.pro/fde.md, навык – https://cloud.1yes.pro/skill/agent/SKILL.md.

```
curl -fsSO https://cloud.1yes.pro/oafapp.py
python3 oafapp.py create tracker --gateway --title "Трекер обращений" && python3 oafapp.py push tracker .
python3 oafapp.py create desk --title "Пульт поддержки" && python3 oafapp.py push desk desk
# agents/triage/agent.yaml: identity – ваша служебная учётка
python3 oafapp.py create triage --agent --title "Разбор обращений" && python3 oafapp.py push triage agents/triage
```

Продукты, о которых принимаются обращения, заводит оператор (сотрудник, которого пускает облако):
`PUT /v1/admin/products/<имя>` с формой обращения (пример – `tests/test_products.py`, `DESKTOP`). Страница продукта для
клиентов – `<адрес трекера>/p/<имя>`. Трекер и пульт сотрудникам отдела – заявкой
`oafapp.py publish tracker --department`.

## Что умеет

- `reportIssue` — принять обращение: номер `ri-…` выдаётся сразу, доставка идёт отдельно и обращение не теряет.
- Поставщик выбирается по `item` (навык или шлюз), у каждого поставщика свои каналы (`routes.yaml`).
- Доставка — вызов операции шлюза канала с `Idempotency-Key`, повторы с нарастающей паузой; отказ политики (403)
  и неизвестный адресат (422) не повторяются.
- Лог обращения в каналы не уходит — только в карточку обращения у оператора.
- Правила назначения продукта — кому решать по обращению (часть, серьёзность, автор и его домен, версия, поля формы,
  расписание в поясе): `resolveAssignees` / MCP `resolve_assignees` отдаёт ответственных, запасных и `route` для
  решения человека; правила ведёт оператор (`setAssignmentRules`). Как настроить — п. 13 [guide.md](src/vendor_support/guide.md).
- `adminListIssues`, `adminGetIssue`, `adminSetIssueStatus` — временный API оператора; его заменит шлюз трекера ([docs/architecture.md](docs/architecture.md)).

Контракт: [contract/vendor-support.openapi.yaml](contract/vendor-support.openapi.yaml). Ожидание от шлюза
мессенджера: [contract/consumes/messenger.openapi.yaml](contract/consumes/messenger.openapi.yaml).

## Запуск

```bash
uv venv && uv pip install -e '.[dev]'
cp routes.example.yaml routes.yaml
VS_STORE=memory VS_GATEWAY_TOKEN=dev VS_ADMIN_TOKEN=dev .venv/bin/vendor-support
```

| Переменная | Что |
|---|---|
| `VS_STORE` | `ydb` (по умолчанию) или `memory` |
| `VS_YDB_METADATA=1`, `VS_YDB_DATABASE` | сервис размещён в облаке 1Yes, база открыта ему (`oafcloud.py db grant <база> --app <вендор>/vendor-support`): токен – у облака через метаданные, ключей в настройках нет. Основной путь |
| `VS_YDB_CLOUD_DATABASE` | база YDB Serverless в облаке 1Yes: адрес и токен выдаёт шлюз облака ([cloud.1yes.pro/databases](https://cloud.1yes.pro/databases)); нужны `OAF_PARTICIPANT`, `OAF_KEY` и клиент `oafcloud.py` – только если сервис работает вне облака |
| `VS_YDB_ENDPOINT`, `VS_YDB_DATABASE`, `VS_YDB_TOKEN` | своя база YDB вместо облачной (проверки, другой провайдер) |
| `VS_GATEWAY_TOKEN` | общий секрет шлюза организации: он проверяет пользователя и передаёт `X-Tenant-ID`, `X-User-ID` |
| `VS_ADMIN_TOKEN` | токен API оператора (`Authorization: Bearer …`) |
| `VS_ROUTES_FILE` | поставщики и каналы, образец — [routes.example.yaml](routes.example.yaml) |
| `VS_CHANNEL_*_TOKEN` | токены шлюзов каналов, имена задаются в `routes.yaml` (`token_env`) |

## Проверки

```bash
.venv/bin/pytest          # тесты и проверка контрактов по x-behavior.schema.json
.venv/bin/ruff check src tests
```

## Лицензия

Apache-2.0.

## В облаке 1Yes

Сервис размещается как приложение вендора: манифест – [serverless.yaml](serverless.yaml), путь –
https://cloud.1yes.pro/deploy. Секретов нет:

- контейнер закрыт, вызывает его только шлюз облака (`/cloud/v1/call/<вендор>/vendor-support/...`) и передаёт
  проверенного по подписи участника в `X-OAF-Caller` – `VS_CLOUD_CALLERS` (кто сообщает обращения) и
  `VS_CLOUD_ADMINS` (оператор поддержки);
- база – YDB Serverless, открытая приложению: `oafcloud.py db create tracker`, `oafcloud.py db grant tracker --app
  <вендор>/vendor-support`; путь базы – в `VS_YDB_DATABASE` (`DATABASE_PATH` в манифесте подставляется при выкате),
  токен – из метаданных облака;
- кто ещё может вызывать сервис – `POST /cloud/v1/apps/vendor-support/callers {"add": ["<участник>"]}`.
