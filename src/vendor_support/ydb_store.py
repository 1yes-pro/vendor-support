"""Хранилище обращений в YDB Serverless.

База выдаётся шлюзом облака (`/cloud/v1/databases`, https://cloud.1yes.pro/databases): адрес, путь и IAM-токен на
12 часов. Токен обновляет `CloudToken` – сам сервис ключа доступа к базе не держит.

Таблицы:
- `issues` – обращение, первичный ключ `id`; индексы по поставщику, статусу и ключу идемпотентности;
- `deliveries` – доставки обращения в каналы, ключ (`issue_id`, `idx`); индекс по состоянию и времени попытки.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from datetime import UTC, datetime
from typing import Any

import ydb
import ydb.aio
import ydb.iam

from vendor_support.assignment import Assignment
from vendor_support.models import Attachment, Comment, Delivery, FileRef, Issue, IssueStatus, Product
from vendor_support.store import now

SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS issues (
        id Utf8 NOT NULL,
        vendor Utf8, tenant_id Utf8, user_id Utf8, status Utf8,
        kind Utf8, title Utf8, text Utf8, item Utf8, log Utf8, context Json,
        created_at Timestamp, status_at Timestamp, idempotency_key Utf8,
        reply_ok Bool, reporter_email Utf8, product Json, fields Json, way_in Utf8, redacted Json,
        PRIMARY KEY (id),
        INDEX by_vendor GLOBAL ON (vendor, created_at),
        INDEX by_status GLOBAL ON (status, created_at),
        INDEX by_idempotency GLOBAL ON (tenant_id, idempotency_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS deliveries (
        issue_id Utf8 NOT NULL, idx Uint32 NOT NULL,
        channel Utf8, state Utf8, attempts Uint32, next_at Timestamp,
        error Utf8, sent_at Timestamp, ref Utf8,
        PRIMARY KEY (issue_id, idx),
        INDEX by_due GLOBAL ON (state, next_at)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS products (
        name Utf8 NOT NULL, body Json, updated_at Timestamp,
        PRIMARY KEY (name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS attachments (
        id Utf8 NOT NULL, tenant_id Utf8, name Utf8, size Uint64, created_at Timestamp, issue_id Utf8, deleted Bool,
        PRIMARY KEY (id),
        INDEX by_created GLOBAL ON (deleted, created_at)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS comments (
        issue_id Utf8 NOT NULL, id Utf8 NOT NULL, at Timestamp, author Utf8, visibility Utf8, text Utf8,
        PRIMARY KEY (issue_id, id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS assignment (
        product Utf8 NOT NULL, body Json, updated_at Timestamp, updated_by Utf8,
        PRIMARY KEY (product)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS product_keys (
        key_hash Utf8 NOT NULL, product Utf8, label Utf8, created_at Timestamp, revoked Bool,
        PRIMARY KEY (key_hash),
        INDEX by_product GLOBAL ON (product)
    )
    """,
]

# столбцы, добавленные после первого выката: у существующей таблицы – ALTER TABLE ... ADD COLUMN
MIGRATIONS = ["ALTER TABLE issues ADD COLUMN reply_ok Bool", "ALTER TABLE issues ADD COLUMN reporter_email Utf8",
              "ALTER TABLE issues ADD COLUMN product Json", "ALTER TABLE issues ADD COLUMN fields Json",
              "ALTER TABLE issues ADD COLUMN way_in Utf8", "ALTER TABLE issues ADD COLUMN redacted Json",
              "ALTER TABLE issues ADD COLUMN assignee Utf8", "ALTER TABLE issues ADD COLUMN duplicate_of Utf8",
              "ALTER TABLE issues ADD COLUMN reporters_count Uint32", "ALTER TABLE issues ADD COLUMN files Json",
              "ALTER TABLE issues ADD COLUMN tracking Json"]
# данные до трекера: статусы seen и done – в triaged и closed (повтор ничего не меняет)
DATA_MIGRATIONS = ['UPDATE issues SET status = "triaged" WHERE status = "seen"',
                   'UPDATE issues SET status = "closed" WHERE status = "done"']

_ISSUE_FIELDS = ("id", "vendor", "tenant_id", "user_id", "status", "kind", "title", "text", "item", "log", "context",
                 "created_at", "status_at", "idempotency_key")
# поля разбора заявки – одним столбцом tracking: серьёзность, версия исправления, ссылки, отметки времени
_TRACKING = {"severity", "fixed_in", "links", "first_response_at", "resolved_at", "reopened"}
_T = ydb.PrimitiveType


def _opt(t: Any) -> Any:
    return ydb.OptionalType(t)


def _ts(value: datetime | None) -> int | None:
    # Timestamp в параметрах – микросекунды с эпохи
    return None if value is None else int(value.timestamp() * 1_000_000)


def _json(value: Any) -> Any:
    # SDK отдаёт колонку Json уже разобранной; строку – на случай другой версии
    return value if isinstance(value, (dict, list)) else json.loads(value or "{}")


def _dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    return datetime.fromtimestamp(int(value) / 1_000_000, UTC)


class CloudToken:
    """IAM-токен базы от шлюза облака: `oafcloud.py db credentials <база>` подписывает запрос ключом участника
    (OAF_PARTICIPANT, OAF_KEY). Токен живёт 12 часов – берём новый каждые 6."""

    REFRESH_S = 6 * 3600

    def __init__(self, database: str, client: str = os.environ.get("VS_OAFCLOUD", "/app/oafcloud.py")) -> None:
        self.database, self.client = database, client
        self.value, self.taken, self.endpoint, self.path = "", 0.0, "", ""

    def refresh(self) -> None:
        out = subprocess.run(["python3", self.client, "db", "credentials", self.database], capture_output=True,
                             text=True, timeout=60, env=os.environ.copy())
        data = json.loads(out.stdout or "{}")
        if out.returncode or "token" not in data:
            why = data.get("error", out.stderr[-300:])
            raise RuntimeError(f"шлюз облака не выдал токен базы {self.database}: {why}")
        self.value, self.taken = data["token"], time.time()
        self.endpoint, self.path = data["endpoint"], data["database_path"]

    def token(self) -> str:
        if not self.value or time.time() - self.taken > self.REFRESH_S:
            self.refresh()
        return self.value


class _TokenCredentials(ydb.credentials.Credentials):
    def __init__(self, source: CloudToken) -> None:
        super().__init__()
        self.source = source

    def auth_metadata(self):
        return [("x-ydb-auth-ticket", self.source.token())]


class YdbStore:
    def __init__(self, endpoint: str = "", database: str = "", token: str = "", cloud_database: str = "",
                 metadata: bool = False, from_env: bool = False) -> None:
        """Как сервис входит в базу:
        - metadata – сервис размещён в облаке 1Yes и база открыта ему (`oafcloud.py db grant`): токен – у облака через
          сервис метаданных, ни ключей, ни токенов в настройках (основной путь);
        - cloud_database – сервис вне облака: токен берёт у шлюза облака ключом участника (OAF_KEY);
        - token – своя база или проверки."""
        self._cloud = CloudToken(cloud_database) if cloud_database else None
        if from_env:   # приложение организации: ключ базы – файлом от облака (YDB_SERVICE_ACCOUNT_KEY_FILE_CREDENTIALS)
            credentials: Any = ydb.credentials_from_env_variables()
        elif metadata:
            credentials = ydb.iam.MetadataUrlCredentials()
        elif self._cloud:
            self._cloud.refresh()
            endpoint, database = self._cloud.endpoint, self._cloud.path
            credentials = _TokenCredentials(self._cloud)
        else:
            credentials = ydb.AccessTokenCredentials(token) if token else ydb.AnonymousCredentials()
        self._driver = ydb.aio.Driver(endpoint=endpoint, database=database, credentials=credentials)
        self._database = database
        self._pool: ydb.aio.QuerySessionPool | None = None

    async def _existing(self) -> dict[str, set[str]] | None:
        """Таблицы и их столбцы, которые уже есть. Схемные операции у бессерверной YDB под лимитом: на каждом холодном
        старте CREATE ... IF NOT EXISTS и ALTER по уже сделанному их тратят, а при лимите сервис не стартует вовсе
        («Request exceeded a limit on the number of schema operations» – 26.11.2026). Не вышло прочитать – None."""
        try:
            listing = await self._driver.scheme_client.list_directory(self._database)
            tables = [c.name for c in listing.children if c.is_table()]
            out: dict[str, set[str]] = {}
            async with ydb.aio.SessionPool(self._driver, size=1) as sp:
                for t in tables:
                    d = await sp.retry_operation(lambda s, t=t: s.describe_table(f"{self._database}/{t}"))
                    out[t] = {c.name for c in d.columns}
            return out
        except Exception as e:   # не знаем, что есть, – делаем всё, как раньше
            logging.getLogger(__name__).warning("схема базы не прочиталась: %s", str(e)[:200])
            return None

    async def init(self) -> None:
        await self._driver.wait(timeout=60)   # свежая база и права на неё – до минуты
        self._pool = ydb.aio.QuerySessionPool(self._driver)
        have = await self._existing()
        for ddl in SCHEMA:
            table = re.search(r"CREATE TABLE IF NOT EXISTS (\w+)", ddl)
            if have is not None and table and table[1] in have:
                continue
            await self._pool.execute_with_retries(ddl)
        for ddl in MIGRATIONS:
            col = re.match(r"ALTER TABLE (\w+) ADD COLUMN (\w+)", ddl)
            if have is not None and col and col[2] in have.get(col[1], set()):
                continue
            try:
                await self._pool.execute_with_retries(ddl)
            except ydb.issues.Error as e:   # столбец уже есть – не ошибка; другое – видно в журнале, запись упадёт явно
                logging.getLogger(__name__).info("миграция %r: %s", ddl, str(e)[:200])
        for dml in DATA_MIGRATIONS:
            await self._pool.execute_with_retries(dml)

    async def close(self) -> None:
        if self._pool:
            await self._pool.stop()
        await self._driver.stop()

    async def _q(self, query: str, params: dict | None = None) -> list[Any]:
        assert self._pool, "init() не вызван"
        result = await self._pool.execute_with_retries(query, params or {})
        return [row for rs in result for row in rs.rows]

    # --- обращения ---------------------------------------------------------------------------------------------------

    @staticmethod
    def _issue_params(issue: Issue) -> dict[str, Any]:
        return {
            "$id": (issue.id, _T.Utf8), "$vendor": (issue.vendor, _T.Utf8),
            "$tenant_id": (issue.tenant_id, _T.Utf8), "$user_id": (issue.user_id, _T.Utf8),
            "$status": (issue.status, _T.Utf8), "$kind": (issue.kind, _T.Utf8),
            "$title": (issue.title, _T.Utf8), "$text": (issue.text, _T.Utf8),
            "$item": (issue.item, _opt(_T.Utf8)), "$log": (issue.log, _T.Utf8),
            "$context": (json.dumps(issue.context, ensure_ascii=False), _T.Json),
            "$created_at": (_ts(issue.created_at), _T.Timestamp),
            "$status_at": (_ts(issue.status_at), _opt(_T.Timestamp)),
            "$idempotency_key": (issue.idempotency_key, _opt(_T.Utf8)),
            "$reply_ok": (issue.reply_ok, _T.Bool),
            "$reporter_email": (issue.reporter_email, _opt(_T.Utf8)),
            "$product": (issue.product.model_dump_json() if issue.product else None, _opt(_T.Json)),
            "$fields": (json.dumps(issue.fields, ensure_ascii=False), _T.Json),
            "$way_in": (issue.way_in, _opt(_T.Utf8)),
            "$redacted": (json.dumps(issue.redacted, ensure_ascii=False), _T.Json),
            "$assignee": (issue.assignee, _opt(_T.Utf8)), "$duplicate_of": (issue.duplicate_of, _opt(_T.Utf8)),
            "$reporters_count": (issue.reporters_count, _T.Uint32),
            "$files": (json.dumps([f.model_dump() for f in issue.files], ensure_ascii=False), _T.Json),
            "$tracking": (issue.model_dump_json(include=_TRACKING), _T.Json),
        }

    async def _deliveries(self, issue_ids: list[str]) -> dict[str, list[Delivery]]:
        if not issue_ids:
            return {}
        rows = await self._q(
            "DECLARE $ids AS List<Utf8>; SELECT * FROM deliveries WHERE issue_id IN $ids ORDER BY issue_id, idx",
            {"$ids": (issue_ids, ydb.ListType(_T.Utf8))})
        out: dict[str, list[Delivery]] = {i: [] for i in issue_ids}
        for r in rows:
            out[r.issue_id].append(Delivery(channel=r.channel, state=r.state, attempts=r.attempts,
                                            next_at=_dt(r.next_at), error=r.error, sent_at=_dt(r.sent_at), ref=r.ref))
        return out

    async def _issues(self, rows: list[Any]) -> list[Issue]:
        deliveries = await self._deliveries([r.id for r in rows])
        return [Issue(id=r.id, vendor=r.vendor, tenant_id=r.tenant_id, user_id=r.user_id, status=r.status,
                      kind=r.kind, title=r.title, text=r.text, item=r.item, log=r.log or "",
                      context=_json(r.context), created_at=_dt(r.created_at),
                      status_at=_dt(r.status_at), idempotency_key=r.idempotency_key,
                      reply_ok=bool(getattr(r, "reply_ok", False)), reporter_email=getattr(r, "reporter_email", None),
                      product=(_json(r.product) or None) if getattr(r, "product", None) else None,
                      fields=_json(getattr(r, "fields", None)), way_in=getattr(r, "way_in", None),
                      redacted=_json(getattr(r, "redacted", None)) or [],
                      assignee=getattr(r, "assignee", None), duplicate_of=getattr(r, "duplicate_of", None),
                      reporters_count=getattr(r, "reporters_count", None) or 1,
                      files=[FileRef(**f) for f in (_json(getattr(r, "files", None)) or [])],
                      **(_json(getattr(r, "tracking", None)) or {}),
                      deliveries=deliveries.get(r.id, [])) for r in rows]

    @staticmethod
    def _delivery_params(issue_id: str, index: int, d: Delivery) -> dict[str, Any]:
        return {"$issue_id": (issue_id, _T.Utf8), "$idx": (index, _T.Uint32), "$channel": (d.channel, _T.Utf8),
                "$state": (d.state, _T.Utf8), "$attempts": (d.attempts, _T.Uint32),
                "$next_at": (_ts(d.next_at), _T.Timestamp), "$error": (d.error, _opt(_T.Utf8)),
                "$sent_at": (_ts(d.sent_at), _opt(_T.Timestamp)), "$ref": (d.ref, _opt(_T.Utf8))}

    _UPSERT_DELIVERY = """
        DECLARE $issue_id AS Utf8; DECLARE $idx AS Uint32; DECLARE $channel AS Utf8; DECLARE $state AS Utf8;
        DECLARE $attempts AS Uint32; DECLARE $next_at AS Timestamp; DECLARE $error AS Utf8?;
        DECLARE $sent_at AS Timestamp?; DECLARE $ref AS Utf8?;
        UPSERT INTO deliveries (issue_id, idx, channel, state, attempts, next_at, error, sent_at, ref)
        VALUES ($issue_id, $idx, $channel, $state, $attempts, $next_at, $error, $sent_at, $ref);
    """

    _WRITE_ISSUE = """
        DECLARE $id AS Utf8; DECLARE $vendor AS Utf8; DECLARE $tenant_id AS Utf8; DECLARE $user_id AS Utf8;
        DECLARE $status AS Utf8; DECLARE $kind AS Utf8; DECLARE $title AS Utf8; DECLARE $text AS Utf8;
        DECLARE $item AS Utf8?; DECLARE $log AS Utf8; DECLARE $context AS Json; DECLARE $created_at AS Timestamp;
        DECLARE $status_at AS Timestamp?; DECLARE $idempotency_key AS Utf8?; DECLARE $reply_ok AS Bool;
        DECLARE $reporter_email AS Utf8?; DECLARE $product AS Json?; DECLARE $fields AS Json; DECLARE $way_in AS Utf8?;
        DECLARE $redacted AS Json; DECLARE $assignee AS Utf8?; DECLARE $duplicate_of AS Utf8?;
        DECLARE $reporters_count AS Uint32; DECLARE $files AS Json; DECLARE $tracking AS Json;
        {verb} INTO issues (id, vendor, tenant_id, user_id, status, kind, title, text, item, log, context,
                            created_at, status_at, idempotency_key, reply_ok, reporter_email, product, fields, way_in,
                            redacted, assignee, duplicate_of, reporters_count, files, tracking)
        VALUES ($id, $vendor, $tenant_id, $user_id, $status, $kind, $title, $text, $item, $log, $context,
                $created_at, $status_at, $idempotency_key, $reply_ok, $reporter_email, $product, $fields, $way_in,
                $redacted, $assignee, $duplicate_of, $reporters_count, $files, $tracking);
    """

    async def insert(self, issue: Issue) -> Issue:
        await self._q(self._WRITE_ISSUE.replace("{verb}", "INSERT"), self._issue_params(issue))
        for index, d in enumerate(issue.deliveries):
            await self._q(self._UPSERT_DELIVERY, self._delivery_params(issue.id, index, d))
        return issue

    async def save(self, issue: Issue) -> Issue:
        """Переписать обращение целиком (переоформление по форме продукта); доставки не трогает."""
        await self._q(self._WRITE_ISSUE.replace("{verb}", "UPSERT"), self._issue_params(issue))
        return issue

    async def get(self, issue_id: str) -> Issue | None:
        rows = await self._q("DECLARE $id AS Utf8; SELECT * FROM issues WHERE id = $id", {"$id": (issue_id, _T.Utf8)})
        issues = await self._issues(rows)
        return issues[0] if issues else None

    async def by_idempotency(self, tenant_id: str, key: str) -> Issue | None:
        rows = await self._q(
            "DECLARE $t AS Utf8; DECLARE $k AS Utf8; "
            "SELECT * FROM issues VIEW by_idempotency WHERE tenant_id = $t AND idempotency_key = $k LIMIT 1",
            {"$t": (tenant_id, _T.Utf8), "$k": (key, _T.Utf8)})
        issues = await self._issues(rows)
        return issues[0] if issues else None

    async def list(self, status: IssueStatus | None, vendor: str | None, limit: int) -> list[Issue]:
        params: dict[str, Any] = {"$limit": (limit, _T.Uint64)}
        where, view = [], ""
        if vendor is not None:
            where.append("vendor = $vendor")
            params["$vendor"] = (vendor, _T.Utf8)
            view = "VIEW by_vendor"
        if status is not None:
            where.append("status = $status")
            params["$status"] = (status, _T.Utf8)
            view = view or "VIEW by_status"
        declare = "".join(f"DECLARE {k} AS {'Uint64' if k == '$limit' else 'Utf8'}; " for k in params)
        rows = await self._q(f"{declare}SELECT * FROM issues {view} "
                             f"{'WHERE ' + ' AND '.join(where) if where else ''} ORDER BY created_at DESC LIMIT $limit",
                             params)
        return await self._issues(rows)

    async def set_status(self, issue_id: str, status: IssueStatus) -> Issue | None:
        rows = await self._q("""
            DECLARE $id AS Utf8; DECLARE $status AS Utf8; DECLARE $at AS Timestamp;
            UPDATE issues SET status = $status, status_at = $at WHERE id = $id RETURNING id;
        """, {"$id": (issue_id, _T.Utf8), "$status": (status, _T.Utf8), "$at": (_ts(now()), _T.Timestamp)})
        return await self.get(issue_id) if rows else None

    async def due_deliveries(self, limit: int) -> list[Issue]:
        rows = await self._q("""
            DECLARE $now AS Timestamp; DECLARE $limit AS Uint64;
            SELECT DISTINCT issue_id FROM deliveries VIEW by_due
            WHERE state = "pending" AND next_at <= $now LIMIT $limit;
        """, {"$now": (_ts(now()), _T.Timestamp), "$limit": (limit, _T.Uint64)})
        found = [await self.get(r.issue_id) for r in rows]
        return sorted([i for i in found if i], key=lambda i: i.created_at)

    async def save_delivery(self, issue_id: str, index: int, delivery: Delivery) -> None:
        await self._q(self._UPSERT_DELIVERY, self._delivery_params(issue_id, index, delivery))

    # --- продукты и ключи продуктов ----------------------------------------------------------------------------------

    async def products(self) -> list[Product]:
        rows = await self._q("SELECT name, body, updated_at FROM products ORDER BY name")
        return [Product.model_validate({**_json(r.body), "updated_at": _dt(r.updated_at)}) for r in rows]

    async def product(self, name: str) -> Product | None:
        rows = await self._q("DECLARE $n AS Utf8; SELECT body, updated_at FROM products WHERE name = $n",
                             {"$n": (name, _T.Utf8)})
        return Product.model_validate({**_json(rows[0].body), "updated_at": _dt(rows[0].updated_at)}) if rows else None

    async def put_product(self, product: Product) -> Product:
        product = product.model_copy(update={"updated_at": now()})
        await self._q("DECLARE $n AS Utf8; DECLARE $b AS Json; DECLARE $t AS Timestamp; "
                      "UPSERT INTO products (name, body, updated_at) VALUES ($n, $b, $t)",
                      {"$n": (product.name, _T.Utf8), "$b": (product.model_dump_json(exclude={"updated_at"}), _T.Json),
                       "$t": (_ts(product.updated_at), _T.Timestamp)})
        return product

    async def delete_product(self, name: str) -> bool:
        rows = await self._q("DECLARE $n AS Utf8; DELETE FROM products WHERE name = $n RETURNING name",
                             {"$n": (name, _T.Utf8)})
        return bool(rows)

    # правила назначения продукта – отдельной строкой: putProduct их не стирает
    async def assignment(self, product: str) -> Assignment | None:
        rows = await self._q("DECLARE $p AS Utf8; "
                             "SELECT body, updated_at, updated_by FROM assignment WHERE product = $p",
                             {"$p": (product, _T.Utf8)})
        if not rows:
            return None
        return Assignment.model_validate({**_json(rows[0].body), "product": product,
                                          "updated_at": _dt(rows[0].updated_at), "updated_by": rows[0].updated_by})

    async def put_assignment(self, rules: Assignment) -> Assignment:
        rules = rules.model_copy(update={"updated_at": now()})
        await self._q("DECLARE $p AS Utf8; DECLARE $b AS Json; DECLARE $t AS Timestamp; DECLARE $u AS Utf8?; "
                      "UPSERT INTO assignment (product, body, updated_at, updated_by) VALUES ($p, $b, $t, $u)",
                      {"$p": (rules.product, _T.Utf8),
                       "$b": (rules.model_dump_json(by_alias=True, include={"tz", "rules"}), _T.Json),
                       "$t": (_ts(rules.updated_at), _T.Timestamp), "$u": (rules.updated_by, _opt(_T.Utf8))})
        return rules

    async def add_key(self, key_hash: str, product: str, label: str) -> None:
        await self._q("DECLARE $h AS Utf8; DECLARE $p AS Utf8; DECLARE $l AS Utf8; DECLARE $t AS Timestamp; "
                      "INSERT INTO product_keys (key_hash, product, label, created_at, revoked) "
                      "VALUES ($h, $p, $l, $t, false)",
                      {"$h": (key_hash, _T.Utf8), "$p": (product, _T.Utf8), "$l": (label, _T.Utf8),
                       "$t": (_ts(now()), _T.Timestamp)})

    async def key_product(self, key_hash: str) -> tuple[str, str] | None:
        rows = await self._q("DECLARE $h AS Utf8; SELECT product, label, revoked FROM product_keys WHERE key_hash = $h",
                             {"$h": (key_hash, _T.Utf8)})
        return (rows[0].product, rows[0].label) if rows and not rows[0].revoked else None

    async def keys(self, product: str) -> list[dict]:
        rows = await self._q("DECLARE $p AS Utf8; SELECT key_hash, label, created_at, revoked FROM product_keys "
                             "VIEW by_product WHERE product = $p", {"$p": (product, _T.Utf8)})
        return sorted(({"id": r.key_hash[:12], "label": r.label, "created": _dt(r.created_at),
                        "revoked": bool(r.revoked)} for r in rows), key=lambda k: k["created"])

    async def revoke_key(self, product: str, key_id: str) -> bool:
        for k in await self.keys(product):
            if k["id"] == key_id[:12] and not k["revoked"]:
                rows = await self._q("DECLARE $p AS Utf8; SELECT key_hash FROM product_keys VIEW by_product "
                                     "WHERE product = $p", {"$p": (product, _T.Utf8)})
                full = next(r.key_hash for r in rows if r.key_hash.startswith(key_id[:12]))
                await self._q("DECLARE $h AS Utf8; UPDATE product_keys SET revoked = true WHERE key_hash = $h",
                              {"$h": (full, _T.Utf8)})
                return True
        return False

    # --- комментарии -------------------------------------------------------------------------------------------------

    async def add_comment(self, comment: Comment) -> Comment:
        await self._q("DECLARE $i AS Utf8; DECLARE $id AS Utf8; DECLARE $at AS Timestamp; DECLARE $a AS Utf8; "
                      "DECLARE $v AS Utf8; DECLARE $t AS Utf8; "
                      "UPSERT INTO comments (issue_id, id, at, author, visibility, text) "
                      "VALUES ($i, $id, $at, $a, $v, $t)",
                      {"$i": (comment.issue_id, _T.Utf8), "$id": (comment.id, _T.Utf8),
                       "$at": (_ts(comment.at), _T.Timestamp), "$a": (comment.author, _T.Utf8),
                       "$v": (comment.visibility, _T.Utf8), "$t": (comment.text, _T.Utf8)})
        return comment

    async def comments(self, issue_id: str) -> list[Comment]:
        rows = await self._q("DECLARE $i AS Utf8; SELECT * FROM comments WHERE issue_id = $i",
                             {"$i": (issue_id, _T.Utf8)})
        return sorted((Comment(id=r.id, issue_id=r.issue_id, at=_dt(r.at), author=r.author, visibility=r.visibility,
                               text=r.text) for r in rows), key=lambda c: c.at)


    # --- вложения ---------------------------------------------------------------------------------------------------

    @staticmethod
    def _att(r: Any) -> Attachment:
        return Attachment(id=r.id, tenant_id=r.tenant_id, name=r.name, size=r.size, created_at=_dt(r.created_at),
                          issue_id=r.issue_id, deleted=bool(r.deleted))

    async def add_attachment(self, att: Attachment) -> Attachment:
        await self._q("DECLARE $id AS Utf8; DECLARE $t AS Utf8; DECLARE $n AS Utf8; DECLARE $s AS Uint64; "
                      "DECLARE $c AS Timestamp; "
                      "INSERT INTO attachments (id, tenant_id, name, size, created_at, issue_id, deleted) "
                      "VALUES ($id, $t, $n, $s, $c, NULL, false)",
                      {"$id": (att.id, _T.Utf8), "$t": (att.tenant_id, _T.Utf8), "$n": (att.name, _T.Utf8),
                       "$s": (att.size, _T.Uint64), "$c": (_ts(att.created_at), _T.Timestamp)})
        return att

    async def attachment(self, aid: str) -> Attachment | None:
        rows = await self._q("DECLARE $id AS Utf8; SELECT * FROM attachments WHERE id = $id", {"$id": (aid, _T.Utf8)})
        return self._att(rows[0]) if rows else None

    async def bind_attachments(self, ids: list[str], issue_id: str) -> None:
        await self._q("DECLARE $ids AS List<Utf8>; DECLARE $i AS Utf8; "
                      "UPDATE attachments SET issue_id = $i WHERE id IN $ids",
                      {"$ids": (ids, ydb.ListType(_T.Utf8)), "$i": (issue_id, _T.Utf8)})

    async def stale_attachments(self, bound_before: datetime, pending_before: datetime,
                                limit: int) -> list[Attachment]:
        rows = await self._q("DECLARE $b AS Timestamp; DECLARE $limit AS Uint64; "
                             "SELECT * FROM attachments VIEW by_created WHERE deleted = false AND created_at < $b "
                             "ORDER BY created_at LIMIT $limit",
                             {"$b": (_ts(max(bound_before, pending_before)), _T.Timestamp),
                              "$limit": (limit, _T.Uint64)})
        out = [self._att(r) for r in rows]
        return [a for a in out if a.created_at < (bound_before if a.issue_id else pending_before)]

    async def attachment_deleted(self, aid: str) -> None:
        await self._q("DECLARE $id AS Utf8; UPDATE attachments SET deleted = true WHERE id = $id",
                      {"$id": (aid, _T.Utf8)})


def ydb_store_from_env() -> YdbStore:
    """YDB_SERVICE_ACCOUNT_KEY_FILE_CREDENTIALS – основное приложение организации (облако 1Yes, database: ydb);
    VS_YDB_METADATA=1 с VS_YDB_DATABASE – сервис в облаке 1Yes, база открыта ему (токен – метаданные облака);
    VS_YDB_CLOUD_DATABASE – сервис вне облака, токен у шлюза облака ключом участника; иначе VS_YDB_ENDPOINT,
    VS_YDB_DATABASE, VS_YDB_TOKEN – своя база или проверки."""
    if os.environ.get("YDB_SERVICE_ACCOUNT_KEY_FILE_CREDENTIALS") and os.environ.get("YDB_DATABASE"):
        # основное приложение организации в облаке 1Yes: database: ydb в app.yaml – адрес, база и ключ от облака
        return YdbStore(endpoint=os.environ["YDB_ENDPOINT"], database=os.environ["YDB_DATABASE"], from_env=True)
    if os.environ.get("VS_YDB_METADATA") == "1":
        return YdbStore(endpoint=os.environ.get("VS_YDB_ENDPOINT", "grpcs://ydb.serverless.yandexcloud.net:2135"),
                        database=os.environ["VS_YDB_DATABASE"], metadata=True)
    if os.environ.get("VS_YDB_CLOUD_DATABASE"):
        return YdbStore(cloud_database=os.environ["VS_YDB_CLOUD_DATABASE"])
    return YdbStore(endpoint=os.environ["VS_YDB_ENDPOINT"], database=os.environ["VS_YDB_DATABASE"],
                    token=os.environ.get("VS_YDB_TOKEN", ""))
