# Для агентов

- Любая новая или изменённая операция — сначала в `contract/vendor-support.openapi.yaml` с `x-behavior`, потом код;
  `tests/test_contract.py` сверяет operationId контракта и приложения.
- Наружу (мессенджеры, почта, трекеры) сервис ходит только через шлюзы каналов (`channels.py`), никаких прямых
  Bot API и SMTP. Новый вид канала — новая операция шлюза в `contract/consumes/`.
- Лог обращения не отправляется в каналы.
- Ответ `reportIssue` — конверт `{"data": {"id", "status"}}`: его разбирают клиенты bb, не менять.
- Перед коммитом: `.venv/bin/pytest` и `.venv/bin/ruff check src tests` — зелёные.
- Репозиторий готовится к открытию: без внутренних адресов, токенов, имён клиентов и сотрудников.
- Хранилище – YDB Serverless (`ydb_store.py`) за интерфейсом `Store`; память – для проверок. Новое поле обращения –
  в `SCHEMA`, `_issue_params`, `_issues` и в `tests/test_store_contract.py` (одни проверки для всех хранилищ).
  Живая проверка: база от шлюза облака, `VS_YDB_TEST_ENDPOINT`, `VS_YDB_TEST_DATABASE`, `VS_YDB_TEST_TOKEN`.
