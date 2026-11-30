"""Шлюз трекера: агенты и люди поставщика разбирают заявки – список, карточка, комментарии, статусы, исполнитель,
дубли. Одни и те же операции – REST (/v1/tracker/*, contract/tracker.openapi.yaml) и MCP (/mcp) для агентов.

Вход – токен трекера (X-Tracker-Token), его выпускает поставщик (POST /v1/admin/tracker/tokens), или подписанный
вызов самого поставщика через облако. Поставщик вызывающего – из токена; чужие заявки не видны (404)."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from datetime import timedelta
from statistics import median
from typing import Any, Protocol

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from vendor_support import assignment as rules_
from vendor_support.assignment import Assignment, AssignmentIn, RouteQuery
from vendor_support.models import (
    LEGACY_STATUS,
    OPEN_STATUSES,
    SLA,
    TRANSITIONS,
    Comment,
    Issue,
    IssueLink,
    Product,
    Severity,
    TrackerStatus,
)
from vendor_support.store import Store, now

TOKEN_PREFIX = "tracker:"   # токены трекера лежат среди ключей продуктов с product = tracker:<поставщик>
MCP_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")


@dataclass
class Actor:
    vendor: str
    name: str
    admin: bool = False   # вправе менять продукт (оператор): правила назначения – тоже


class TrackerError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status, self.detail = status, detail


class CommentIn(BaseModel):
    text: str = Field(min_length=1, max_length=20_000)


class StatusIn(BaseModel):
    status: TrackerStatus
    note: str | None = Field(default=None, max_length=2000)


class AssignIn(BaseModel):
    assignee: str | None = Field(max_length=200)


class DuplicateIn(BaseModel):
    of: str = Field(min_length=1, max_length=40)


MAX_REPLY_FILES = 10
REPLY_FILE = r"^a_[0-9a-f]{16}$"


class TrackingIn(BaseModel):
    """Разбор заявки: серьёзность, версия с исправлением, ссылки. Не переданное поле не меняется."""

    severity: Severity | None = None
    fixed_in: str | None = Field(default=None, max_length=64)
    add_links: list[IssueLink] = Field(default_factory=list, max_length=10)
    note: str | None = Field(default=None, max_length=2000)


class ReplyIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    resolve: bool = False
    # вложения письма – id из attach_reply_file (файл уже загружен по ссылке)
    files: list[str] = Field(default_factory=list, max_length=MAX_REPLY_FILES)

    def model_post_init(self, _: Any) -> None:
        import re
        bad = [f for f in self.files if not re.fullmatch(REPLY_FILE, f)]
        if bad:
            raise ValueError(f"files – id вложений a_… из attach_reply_file, не {bad[0][:40]}")


class ReplyFileIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    size: int = Field(gt=0, le=100 * 1024 * 1024)


class Messages(Protocol):
    async def send(self, to: str, text: str, mid: str, files: list[str] | None = None) -> str: ...
    async def attach(self, name: str, size: int) -> dict[str, Any]: ...


class MessagesClient:
    """«Сообщения» 1Yes: письмо автору с адреса поддержки вендора (токен агента этого адреса)."""

    def __init__(self, base: str, token: str, client: Any) -> None:
        self.base, self.token, self.client = base.rstrip("/"), token, client

    async def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            r = await self.client.post(f"{self.base}{path}", json=body,
                                       headers={"Authorization": f"Bearer {self.token}"}, timeout=20)
        except Exception as e:
            raise TrackerError(503, f"«Сообщения» недоступны: {type(e).__name__}") from None
        if r.status_code >= 400:
            raise TrackerError(502 if r.status_code >= 500 else (413 if r.status_code == 413 else 409),
                               f"«Сообщения» не приняли: {r.status_code} {r.text[:300]}")
        return r.json() or {}

    async def send(self, to: str, text: str, mid: str, files: list[str] | None = None) -> str:
        parts: list[dict[str, Any]] = [{"text": text}, *({"file": {"artifact": f}} for f in files or [])]
        return str((await self._post("/messages", {"id": mid, "to": to, "parts": parts})).get("status", "delivered"))

    async def attach(self, name: str, size: int) -> dict[str, Any]:
        """Вложение письма: место в хранилище «Сообщений» от имени адреса поддержки и ссылка загрузки (PUT)."""
        return await self._post("/artifacts", {"name": name, "size": size})


class Tracker:
    def __init__(self, store: Store, files: Any = None, messages: Messages | None = None, vendor: str = "") -> None:
        self.store, self.files, self.messages, self.vendor = store, files, messages, vendor

    async def _issue(self, actor: Actor, issue_id: str) -> Issue:
        issue = await self.store.get(issue_id)
        if issue is None or issue.vendor != actor.vendor:
            raise TrackerError(404, f"заявки {issue_id} у поставщика {actor.vendor} нет")
        return issue

    @staticmethod
    def _status(issue: Issue) -> str:
        return LEGACY_STATUS.get(issue.status, issue.status)

    async def list_issues(self, actor: Actor, status: str | None = None, assignee: str | None = None,
                          item: str | None = None, product: str | None = None, limit: int = 50,
                          severity: str | None = None, overdue: bool = False,
                          fixed_in: str | None = None) -> dict[str, Any]:
        limit = max(1, min(limit, 200))
        wide = assignee or item or product or severity or overdue or fixed_in
        found = await self.store.list(status, actor.vendor, 500 if wide else limit)
        if assignee:
            found = [i for i in found if i.assignee == assignee]
        if item:
            found = [i for i in found if i.item == item]
        if product:
            found = [i for i in found if i.product and i.product.name == product]
        if severity:
            found = [i for i in found if i.severity == severity]
        if fixed_in:
            found = [i for i in found if i.fixed_in == fixed_in]
        at = now()
        if overdue:
            found = [i for i in found if i.sla(at)["overdue"]]
        return {"items": [{**i.brief(), "status": self._status(i), "sla": i.sla(at)} for i in found[:limit]]}

    async def get_issue(self, actor: Actor, issue_id: str, include_log: bool = False) -> dict[str, Any]:
        issue = await self._issue(actor, issue_id)
        data = issue.model_dump(mode="json", exclude={"idempotency_key", "deliveries"} | (
            set() if include_log else {"log"}))
        data["status"] = self._status(issue)
        data["sla"] = issue.sla(now())
        if not include_log:
            data["log_size"] = len(issue.log)
        data.pop("contact_email", None)
        data.pop("attachments", None)
        data["files"] = [await self._file(f.id, f.name, f.size) for f in issue.files]
        data["comments"] = [c.model_dump(mode="json", exclude={"issue_id"})
                            for c in await self.store.comments(issue_id)]
        return data

    async def _file(self, aid: str, name: str, size: int) -> dict[str, Any]:
        out: dict[str, Any] = {"id": aid, "name": name, "size": size}
        att = await self.store.attachment(aid)
        if att is None or att.deleted:
            return {**out, "deleted": True}
        if self.files is not None:
            try:
                link = await self.files.download_link(aid)
                out["download"] = {"url": link["url"], "expires_in": link.get("expires_in")}
            except Exception as e:   # ссылка не выдалась – карточка всё равно нужна
                out["download_error"] = str(e)[:200]
        return out

    async def comment(self, actor: Actor, issue_id: str, text: str, key: str | None = None) -> dict[str, Any]:
        await self._issue(actor, issue_id)
        cid = "c-" + (hashlib.sha256(f"{issue_id}:{key}".encode()).hexdigest()[:12] if key else secrets.token_hex(6))
        c = await self.store.add_comment(Comment(id=cid, issue_id=issue_id, at=now(), author=actor.name, text=text))
        return c.model_dump(mode="json")

    async def set_status(self, actor: Actor, issue_id: str, status: str, note: str | None = None) -> dict[str, Any]:
        issue = await self._issue(actor, issue_id)
        current = self._status(issue)
        if status != current:
            if status not in TRANSITIONS.get(current, set()):
                allowed = ", ".join(sorted(TRANSITIONS.get(current, set()))) or "нет"
                raise TrackerError(409, f"из {current} в {status} нельзя; можно: {allowed}")
            await self.store.set_status(issue_id, status)  # type: ignore[arg-type]
            update = self._moved(issue, current, status)
            if issue.duplicate_of and status != "duplicate":
                update["duplicate_of"] = None
            if update:
                await self.store.save((await self._issue(actor, issue_id)).model_copy(update=update))
        if note:
            await self.comment(actor, issue_id, f"{current} → {status}: {note}")
        return await self.get_issue(actor, issue_id)

    @staticmethod
    def _moved(issue: Issue, current: str, status: str) -> dict[str, Any]:
        """Отметки для метрик при смене статуса: первая реакция, решение, переоткрытие."""
        update: dict[str, Any] = {}
        if current in ("new", "unverified") and issue.first_response_at is None:
            update["first_response_at"] = now()
        if status in ("resolved", "closed") and issue.resolved_at is None:
            update["resolved_at"] = now()
        if current in ("resolved", "closed") and status not in ("resolved", "closed", "duplicate"):
            update["reopened"] = issue.reopened + 1
            update["resolved_at"] = None
        return update

    async def _responded(self, actor: Actor, issue_id: str, resolved: bool = False) -> None:
        issue = await self._issue(actor, issue_id)
        update: dict[str, Any] = {}
        if issue.first_response_at is None:
            update["first_response_at"] = now()
        if resolved and issue.resolved_at is None:
            update["resolved_at"] = now()
        if update:
            await self.store.save(issue.model_copy(update=update))

    async def update_issue(self, actor: Actor, issue_id: str, body: TrackingIn,
                           fields: set[str]) -> dict[str, Any]:
        """Серьёзность, версия с исправлением, ссылки; изменения – внутренним комментарием."""
        issue = await self._issue(actor, issue_id)
        update: dict[str, Any] = {}
        said: list[str] = []
        if "severity" in fields and body.severity != issue.severity:
            update["severity"] = body.severity
            said.append(f"серьёзность {body.severity or 'снята'}")
        if "fixed_in" in fields and body.fixed_in != issue.fixed_in:
            update["fixed_in"] = body.fixed_in or None
            said.append(f"исправлено в {body.fixed_in}" if body.fixed_in else "версия исправления снята")
        known = {link.url for link in issue.links}
        new_links = [link for link in body.add_links if link.url not in known]
        if new_links:
            if len(issue.links) + len(new_links) > 20:
                raise TrackerError(422, "у заявки до 20 ссылок")
            update["links"] = [*issue.links, *new_links]
            said += [f"{link.kind}: {link.url}" for link in new_links]
        if update:
            await self.store.save(issue.model_copy(update=update))
        if said or body.note:
            await self.comment(actor, issue_id, "; ".join(said) + (f" – {body.note}" if body.note else ""))
        return await self.get_issue(actor, issue_id)

    async def stats(self, actor: Actor, product: str | None = None, days: int = 30) -> dict[str, Any]:
        """Метрики поддержки за days дней: поток по частям и версиям, сроки реакции и решения, переоткрытия."""
        days = max(1, min(days, 365))
        at = now()
        every = await self.store.list(None, actor.vendor, 2000)
        if product:
            every = [i for i in every if i.product and i.product.name == product]
        recent = [i for i in every if i.created_at >= at - timedelta(days=days)]
        work = [i for i in recent if i.status != "duplicate"]

        def count(key: Any, items: list[Issue]) -> dict[str, int]:
            out: dict[str, int] = {}
            for i in items:
                k = key(i) or "—"
                out[k] = out.get(k, 0) + 1
            return dict(sorted(out.items(), key=lambda kv: -kv[1]))

        def hours(pairs: list[float]) -> dict[str, Any]:
            if not pairs:
                return {"count": 0, "median_hours": None, "max_hours": None}
            return {"count": len(pairs), "median_hours": round(median(pairs), 1), "max_hours": round(max(pairs), 1)}

        reacted = [i for i in work if i.first_response_at]
        respond = [(i.first_response_at - i.created_at).total_seconds() / 3600 for i in reacted]  # type: ignore[operator]
        in_time = [i for i in reacted if i.first_response_at - i.created_at <= SLA[i.severity or "s2"][0]]  # type: ignore[operator]
        solved = [i for i in work if i.resolved_at]
        resolve = [(i.resolved_at - i.created_at).total_seconds() / 3600 for i in solved]  # type: ignore[operator]
        open_now = [i for i in every if i.status in OPEN_STATUSES]
        return {
            "period_days": days, "product": product, "created": len(recent),
            "duplicates": len(recent) - len(work), "reporters": sum(i.reporters_count for i in work),
            "by_status": count(self._status, recent), "by_severity": count(lambda i: i.severity, work),
            "by_kind": count(lambda i: i.kind, work),
            "by_component": count(lambda i: i.product.component if i.product else i.item, work),
            "by_version": count(lambda i: i.product.version if i.product else None, work),
            "first_response": {**hours(respond),
                               "within_sla": round(len(in_time) / len(reacted), 2) if reacted else None},
            "resolution": hours(resolve),
            "reopen_rate": round(sum(1 for i in solved if i.reopened) / len(solved), 2) if solved else None,
            "open_now": len(open_now),
            "overdue_now": count(lambda i: i.sla(at)["overdue"], [i for i in open_now if i.sla(at)["overdue"]]),
        }

    # --- правила назначения: кому решать по обращению ------------------------------------------------------------

    async def _product(self, actor: Actor, name: str) -> Product:
        product = await self.store.product(name)
        if product is None or (product.vendor or self.vendor or actor.vendor) != actor.vendor:
            raise TrackerError(404, f"продукта {name} у поставщика {actor.vendor} нет")
        return product

    async def assignment_rules(self, actor: Actor, product: str) -> dict[str, Any]:
        p = await self._product(actor, product)
        return rules_.view(p, await self.store.assignment(p.name))

    async def set_assignment_rules(self, actor: Actor, product: str, body: AssignmentIn) -> dict[str, Any]:
        """Заменить правила целиком – только тот, кто вправе менять продукт (оператор)."""
        if not actor.admin:
            raise TrackerError(403, "правила назначения меняет оператор поддержки – тот, кто вправе менять продукт")
        editors = getattr(self, "editors", set())
        if editors and "@" in actor.name and actor.name.lower() not in editors:   # сотрудник, а не токен или вендор
            raise TrackerError(403, "правила назначения меняют: " + ", ".join(sorted(editors)))
        p = await self._product(actor, product)
        bad = rules_.problems(p, body)
        if bad:
            raise TrackerError(422, "; ".join(bad))
        saved = await self.store.put_assignment(Assignment(product=p.name, tz=body.tz, rules=body.rules,
                                                           updated_by=actor.name))
        return rules_.view(p, saved)

    async def resolve_assignees(self, actor: Actor, q: RouteQuery) -> dict[str, Any]:
        """Кому решать: по обращению (issue_id) или по параметрам «что если». Явно переданные параметры
        подменяют значения обращения – «а если бы это было s1 ночью»."""
        at = q.at or now()
        if at.tzinfo is None:
            at = at.replace(tzinfo=now().tzinfo)
        if q.issue_id:
            issue = await self._issue(actor, q.issue_id)
            name = issue.product.name if issue.product else issue.item
            if not name:
                raise TrackerError(422, f"у {issue.id} нет продукта – правил назначения не найти")
            given = {k: getattr(q, k) for k in q.model_fields_set - {"issue_id", "product", "at"}}
            q = RouteQuery.of_issue(issue, name).model_copy(update=given)
        elif not q.product:
            raise TrackerError(422, "нужен issue_id или product")
        p = await self._product(actor, q.product or "")
        return rules_.resolve(p, await self.store.assignment(p.name), q, at)

    async def assign(self, actor: Actor, issue_id: str, assignee: str | None) -> dict[str, Any]:
        issue = await self._issue(actor, issue_id)
        if issue.assignee != assignee:
            await self.store.save(issue.model_copy(update={"assignee": assignee or None}))
        return await self.get_issue(actor, issue_id)

    def _can_write(self, issue: Issue) -> Messages:
        if self.messages is None:
            raise TrackerError(503, "ответ автору не подключён: нет адреса поддержки в «Сообщениях»")
        if not issue.reply_ok:
            raise TrackerError(409, f"автор {issue.id} не согласился на ответ – писать ему нельзя")
        if not issue.reporter_email:
            raise TrackerError(409, f"у {issue.id} нет адреса автора")
        return self.messages

    async def attach_reply_file(self, actor: Actor, issue_id: str, name: str, size: int) -> dict[str, Any]:
        """Файл к письму автору: ссылка загрузки прямо в «Сообщения» (PUT тела файла ровно size байт), id – в files
        ask_reporter или reply_to_reporter. Загружается мимо трекера; не загружен – письмо не уйдёт."""
        issue = await self._issue(actor, issue_id)
        made = await self._can_write(issue).attach(name, size)
        upload = made.get("upload") or {}
        return {"file": made.get("artifact"), "name": name, "size": size,
                "upload": {"url": upload.get("url"), "method": upload.get("method", "PUT"),
                           "expires_in": upload.get("expires_in")}}

    async def _write(self, actor: Actor, issue: Issue, text: str, key: str | None, kind: str,
                     files: list[str] | None = None) -> dict[str, Any]:
        """Письмо автору в «Сообщения» – только если он согласился на ответ (reply_ok)."""
        messages = self._can_write(issue)
        head = f"Поддержка {self.vendor or 'вендора'} – обращение {issue.id} «{issue.title}»"
        tail = "\n\nОтветьте на это сообщение – ответ получит поддержка." if kind == "ask" else ""
        mid = "vs-" + hashlib.sha256(f"{issue.id}:{kind}:{key or secrets.token_hex(8)}".encode()).hexdigest()[:24]
        status = await messages.send(issue.reporter_email, f"{head}\n\n{text}{tail}", mid, files or [])
        cid = "c-" + mid[3:15]
        await self.store.add_comment(Comment(id=cid, issue_id=issue.id, at=now(), author=actor.name,
                                             visibility="reporter",
                                             text=("вопрос автору: " if kind == "ask" else "ответ автору: ") + text
                                             + (f"\n(вложений: {len(files)})" if files else "")))
        return {"to": issue.reporter_email, "status": status, "message": mid, "files": len(files or [])}

    async def ask_reporter(self, actor: Actor, issue_id: str, text: str, key: str | None = None,
                           files: list[str] | None = None) -> dict[str, Any]:
        issue = await self._issue(actor, issue_id)
        sent = await self._write(actor, issue, text, key, "ask", files)
        await self._responded(actor, issue_id)
        if self._status(issue) != "waiting_reporter" and "waiting_reporter" in TRANSITIONS.get(self._status(issue), ()):
            await self.store.set_status(issue_id, "waiting_reporter")  # type: ignore[arg-type]
        return {**sent, "issue": await self.get_issue(actor, issue_id)}

    async def reply_to_reporter(self, actor: Actor, issue_id: str, text: str, key: str | None = None,
                                resolve: bool = False, files: list[str] | None = None) -> dict[str, Any]:
        """Ответ автору и авторам дублей (кто согласился на ответ); resolve – заодно в resolved."""
        issue = await self._issue(actor, issue_id)
        sent = [await self._write(actor, issue, text, key, "reply", files)]
        for dup in await self.store.list("duplicate", actor.vendor, 500):
            if dup.duplicate_of == issue.id and dup.reply_ok and dup.reporter_email:
                try:
                    sent.append(await self._write(actor, dup, text, key, "reply", files))
                except TrackerError as e:
                    sent.append({"to": dup.reporter_email, "status": "failed", "error": e.detail})
        if resolve and self._status(issue) != "resolved" and "resolved" in TRANSITIONS.get(self._status(issue), ()):
            await self.store.set_status(issue_id, "resolved")  # type: ignore[arg-type]
        await self._responded(actor, issue_id, resolved=resolve)
        return {"sent": sent, "issue": await self.get_issue(actor, issue_id)}

    async def mark_duplicate(self, actor: Actor, issue_id: str, of: str) -> dict[str, Any]:
        issue = await self._issue(actor, issue_id)
        main = await self._issue(actor, of)
        seen = {issue.id}
        while main.duplicate_of:   # дубль дубля – к основной
            if main.id in seen:
                raise TrackerError(409, "дубли замкнулись в круг")
            seen.add(main.id)
            main = await self._issue(actor, main.duplicate_of)
        if main.id == issue.id:
            raise TrackerError(409, "заявка не может быть дублем самой себя")
        if issue.duplicate_of == main.id:
            return await self.get_issue(actor, issue_id)
        await self.store.save(issue.model_copy(update={"status": "duplicate", "status_at": now(),
                                                       "duplicate_of": main.id}))
        await self.store.save(main.model_copy(update={"reporters_count": main.reporters_count
                                                      + issue.reporters_count}))
        await self.comment(actor, issue_id, f"дубль {main.id}")
        return await self.get_issue(actor, issue_id)


# --- MCP --------------------------------------------------------------------------------------------------------------

_ID = {"type": "string", "description": "номер заявки ri-…"}
TOOLS: list[dict[str, Any]] = [
    {"name": "list_issues", "description": "Заявки поставщика, новые сверху: без лога и без данных автора. "
                                           "Фильтры – статус, исполнитель, item (навык или шлюз), продукт.",
     "inputSchema": {"type": "object", "properties": {
         "status": {"type": "string", "enum": ["unverified", "new", "triaged", "in_progress", "waiting_reporter",
                                               "resolved", "closed", "duplicate"]},
         "assignee": {"type": "string"}, "item": {"type": "string"}, "product": {"type": "string"},
         "severity": {"type": "string", "enum": ["s1", "s2", "s3"]},
         "overdue": {"type": "boolean", "description": "только просроченные: нет реакции или не решена в срок"},
         "fixed_in": {"type": "string", "description": "исправленные в этой версии"},
         "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50}}}},
    {"name": "get_issue", "description": "Заявка целиком: текст, поля формы, автор, комментарии. "
                                         "Лог – только с include_log: он может нести данные клиента.",
     "inputSchema": {"type": "object", "required": ["issue_id"], "properties": {
         "issue_id": _ID, "include_log": {"type": "boolean", "default": False}}}},
    {"name": "comment", "description": "Внутренний комментарий к заявке – автор обращения его не видит.",
     "inputSchema": {"type": "object", "required": ["issue_id", "text"], "properties": {
         "issue_id": _ID, "text": {"type": "string", "maxLength": 20000},
         "idempotency_key": {"type": "string", "description": "повтор с тем же ключом – тот же комментарий"}}}},
    {"name": "set_status", "description": "Сменить статус: new → triaged → in_progress → waiting_reporter → resolved "
                                          "→ closed; unverified – автор не подтверждён (new – подтвердить). "
                                          "Недопустимый переход – отказ с тем, куда можно.",
     "inputSchema": {"type": "object", "required": ["issue_id", "status"], "properties": {
         "issue_id": _ID, "status": {"type": "string", "enum": ["new", "triaged", "in_progress", "waiting_reporter",
                                                                 "resolved", "closed"]},
         "note": {"type": "string", "maxLength": 2000, "description": "почему – ляжет внутренним комментарием"}}}},
    {"name": "assign", "description": "Назначить исполнителя заявки (null – снять).",
     "inputSchema": {"type": "object", "required": ["issue_id", "assignee"], "properties": {
         "issue_id": _ID, "assignee": {"type": ["string", "null"], "maxLength": 200}}}},
    {"name": "update_issue", "description": "Разбор заявки: серьёзность (s1 – блокирует, обхода нет: реакция 1 ч, "
                                            "решение или обход 1 день; s2 – мешает, обход есть: 1 день и 7 дней; "
                                            "s3 – мелочь, вопрос: 7 дней, решение по плану), версия, где исправлено, "
                                            "ссылки на MR, коммит, апстрим, задачу. Не переданное поле не меняется; "
                                            "изменения ложатся внутренним комментарием.",
     "inputSchema": {"type": "object", "required": ["issue_id"], "properties": {
         "issue_id": _ID, "severity": {"type": ["string", "null"], "enum": ["s1", "s2", "s3", None]},
         "fixed_in": {"type": ["string", "null"], "maxLength": 64, "description": "версия продукта с исправлением"},
         "add_links": {"type": "array", "maxItems": 10, "items": {"type": "object", "required": ["url"], "properties": {
             "kind": {"type": "string", "enum": ["mr", "commit", "upstream", "task", "other"]},
             "url": {"type": "string", "pattern": "^https://"}, "label": {"type": "string", "maxLength": 120}}}},
         "note": {"type": "string", "maxLength": 2000, "description": "почему – в тот же комментарий"}}}},
    {"name": "stats", "description": "Метрики поддержки за период: сколько пришло, по частям продукта и версиям, "
                                     "медиана первой реакции и решения, доля реакций в срок, переоткрытия, "
                                     "сколько открыто и просрочено сейчас.",
     "inputSchema": {"type": "object", "properties": {
         "product": {"type": "string"}, "days": {"type": "integer", "minimum": 1, "maximum": 365, "default": 30}}}},
    {"name": "mark_duplicate", "description": "Закрыть заявку как дубль другой: у основной растёт счётчик авторов.",
     "inputSchema": {"type": "object", "required": ["issue_id", "of"], "properties": {
         "issue_id": _ID, "of": {"type": "string", "description": "основная заявка ri-…"}}}},
    {"name": "ask_reporter", "description": "Спросить автора обращения: письмо в «Сообщения» с адреса поддержки, "
                                            "заявка – в waiting_reporter. Только если автор согласился на ответ. "
                                            "Текст сначала покажи человеку поддержки и отправляй после его «да».",
     "inputSchema": {"type": "object", "required": ["issue_id", "text"], "properties": {
         "issue_id": _ID, "text": {"type": "string", "maxLength": 4000},
         "files": {"type": "array", "maxItems": 10, "items": {"type": "string"},
                   "description": "вложения – id a_… из attach_reply_file, файл уже загружен"},
         "idempotency_key": {"type": "string", "description": "повтор с тем же ключом – то же письмо"}}}},
    {"name": "reply_to_reporter", "description": "Ответить автору обращения и авторам его дублей (кто согласился на "
                                                 "ответ) в «Сообщения»; resolve – заодно в resolved. Текст сначала "
                                                 "покажи человеку поддержки и отправляй после его «да».",
     "inputSchema": {"type": "object", "required": ["issue_id", "text"], "properties": {
         "issue_id": _ID, "text": {"type": "string", "maxLength": 4000},
         "resolve": {"type": "boolean", "default": False},
         "files": {"type": "array", "maxItems": 10, "items": {"type": "string"},
                   "description": "вложения – id a_… из attach_reply_file, файл уже загружен"},
         "idempotency_key": {"type": "string", "description": "повтор с тем же ключом – то же письмо"}}}},
    {"name": "attach_reply_file", "description": "Файл к письму автору: даёт id и ссылку загрузки (PUT тела файла "
                                                 "ровно size байт, например curl -T). Загрузи, потом id – в files "
                                                 "ask_reporter или reply_to_reporter. Ссылка живёт недолго.",
     "inputSchema": {"type": "object", "required": ["issue_id", "name", "size"], "properties": {
         "issue_id": _ID, "name": {"type": "string", "maxLength": 200},
         "size": {"type": "integer", "minimum": 1, "description": "размер файла в байтах"}}}},
    {"name": "get_assignment_rules", "description": "Правила назначения продукта: кому решать по обращению – по "
                                                    "части, серьёзности, автору (почта, домен), организации, версии, "
                                                    "полям формы, расписанию. Первое подошедшее правило побеждает; ни "
                                                    "одно – ответственный продукта (default). problems – что в "
                                                    "правилах уже не сходится с формой продукта.",
     "inputSchema": {"type": "object", "required": ["product"], "properties": {
         "product": {"type": "string", "description": "имя продукта"}}}},
    {"name": "resolve_assignees", "description": "Кому решать по обращению: assignees (решает первый ответивший), "
                                                 "fallback (запасные), rule, route – почему им одной строкой. Ответ "
                                                 "передай решению человека как есть: ask(deciders=assignees, "
                                                 "fallback=fallback, route=route). Без issue_id – проверка правил "
                                                 "«что если» по product и параметрам; с issue_id параметры "
                                                 "подменяют значения обращения. skipped – какие правила не подошли "
                                                 "и почему. Ничего не меняет.",
     "inputSchema": {"type": "object", "properties": {
         "issue_id": _ID, "product": {"type": "string", "description": "без issue_id – обязательно"},
         "component": {"type": "string"}, "version": {"type": "string"},
         "severity": {"type": "string", "enum": ["s1", "s2", "s3"]},
         "kind": {"type": "string", "enum": ["error", "gap", "other"]},
         "reporter": {"type": "string", "description": "почта автора"},
         "tenant": {"type": "string", "description": "организация автора (tenant_id)"},
         "fields": {"type": "object", "additionalProperties": {"type": "string"}, "description": "поля формы"},
         "at": {"type": "string", "format": "date-time",
                "description": "момент для расписания, ISO 8601 с поясом; по умолчанию сейчас"}}}},
    {"name": "set_assignment_rules", "description": "Заменить правила назначения продукта целиком (чего нет в rules – "
                                                    "больше нет). Только оператор – кто вправе менять продукт. "
                                                    "Проверь сначала resolve_assignees на нескольких случаях и покажи "
                                                    "человеку итог; сохраняй после его «да».",
     "inputSchema": {"type": "object", "required": ["product", "rules"], "properties": {
         "product": {"type": "string"},
         "tz": {"type": "string", "default": "UTC", "description": "пояс расписаний по умолчанию, IANA"},
         "rules": {"type": "array", "maxItems": 50, "description": "по порядку, первое подошедшее побеждает",
                   "items": {"type": "object", "required": ["note", "assignees"], "properties": {
                       "note": {"type": "string", "maxLength": 200,
                                "description": "имя правила словами: «Интеграции, дневная смена»"},
                       "when": {"type": "object", "description": "условия: между ними И, внутри списка ИЛИ; "
                                                                 "пусто – все обращения", "properties": {
                           "component": {"type": "array", "items": {"type": "string"}},
                           "severity": {"type": "array", "items": {"type": "string", "enum": ["s1", "s2", "s3"]}},
                           "kind": {"type": "array", "items": {"type": "string", "enum": ["error", "gap", "other"]}},
                           "reporter": {"type": "array", "items": {"type": "string"},
                                        "description": "почта или домен автора"},
                           "tenant": {"type": "array", "items": {"type": "string"}},
                           "version": {"type": "array", "items": {"type": "string"},
                                       "description": "2.4.1 или 2.4.*"},
                           "fields": {"type": "object", "additionalProperties": {
                               "type": "array", "items": {"type": "string"}}},
                           "schedule": {"type": "object", "properties": {
                               "days": {"type": "array", "items": {"type": "string", "enum": [
                                   "mon", "tue", "wed", "thu", "fri", "sat", "sun"]}},
                               "from": {"type": "string", "description": "ЧЧ:ММ"},
                               "to": {"type": "string", "description": "ЧЧ:ММ; меньше from – через полночь"},
                               "tz": {"type": "string"}}}}},
                       "assignees": {"type": "array", "minItems": 1, "items": {"type": "string"},
                                     "description": "почты ответственных"},
                       "fallback": {"type": "array", "items": {"type": "string"},
                                    "description": "почты запасных"}}}}}}},
]


async def _call(tracker: Tracker, actor: Actor, name: str, args: dict[str, Any]) -> dict[str, Any]:
    def need(key: str) -> Any:
        if key not in args:
            raise TrackerError(422, f"нет аргумента {key}")
        return args[key]

    if name == "list_issues":
        return await tracker.list_issues(actor, args.get("status"), args.get("assignee"), args.get("item"),
                                         args.get("product"), int(args.get("limit") or 50), args.get("severity"),
                                         bool(args.get("overdue")), args.get("fixed_in"))
    if name == "update_issue":
        body = TrackingIn(**{k: v for k, v in args.items() if k != "issue_id"})
        return await tracker.update_issue(actor, need("issue_id"), body, set(args) & {"severity", "fixed_in"})
    if name == "stats":
        return await tracker.stats(actor, args.get("product"), int(args.get("days") or 30))
    if name == "get_issue":
        return await tracker.get_issue(actor, need("issue_id"), bool(args.get("include_log")))
    if name == "comment":
        text = CommentIn(text=need("text")).text
        return await tracker.comment(actor, need("issue_id"), text, args.get("idempotency_key"))
    if name == "set_status":
        body = StatusIn(status=need("status"), note=args.get("note"))
        return await tracker.set_status(actor, need("issue_id"), body.status, body.note)
    if name == "assign":
        return await tracker.assign(actor, need("issue_id"), AssignIn(assignee=need("assignee")).assignee)
    if name == "mark_duplicate":
        return await tracker.mark_duplicate(actor, need("issue_id"), DuplicateIn(of=need("of")).of)
    if name == "ask_reporter":
        body = ReplyIn(text=need("text"), files=args.get("files") or [])
        return await tracker.ask_reporter(actor, need("issue_id"), body.text, args.get("idempotency_key"), body.files)
    if name == "reply_to_reporter":
        body = ReplyIn(text=need("text"), resolve=bool(args.get("resolve")), files=args.get("files") or [])
        return await tracker.reply_to_reporter(actor, need("issue_id"), body.text, args.get("idempotency_key"),
                                               body.resolve, body.files)
    if name == "attach_reply_file":
        f = ReplyFileIn(name=need("name"), size=need("size"))
        return await tracker.attach_reply_file(actor, need("issue_id"), f.name, f.size)
    if name == "get_assignment_rules":
        return await tracker.assignment_rules(actor, str(need("product")))
    if name == "set_assignment_rules":
        body = AssignmentIn(**{k: v for k, v in args.items() if k != "product"})
        return await tracker.set_assignment_rules(actor, str(need("product")), body)
    if name == "resolve_assignees":
        return await tracker.resolve_assignees(actor, RouteQuery(**args))
    raise TrackerError(404, f"нет инструмента {name}")


def _rpc(rid: Any, result: Any = None, error: tuple[int, str] | None = None) -> dict[str, Any]:
    if error:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": error[0], "message": error[1]}}
    return {"jsonrpc": "2.0", "id": rid, "result": result}


async def mcp_message(tracker: Tracker, actor: Actor, msg: Any, version: str) -> dict[str, Any] | None:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return _rpc(msg.get("id") if isinstance(msg, dict) else None, error=(-32600, "не запрос JSON-RPC 2.0"))
    rid, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
    if "id" not in msg:
        return None   # уведомление (notifications/initialized и т. п.) – ответа нет
    if method == "initialize":
        asked = params.get("protocolVersion")
        return _rpc(rid, {"protocolVersion": asked if asked in MCP_VERSIONS else MCP_VERSIONS[0],
                          "capabilities": {"tools": {"listChanged": False}},
                          "serverInfo": {"name": "vendor-support-tracker", "version": version},
                          "instructions": f"Трекер заявок поставщика {actor.vendor}: list_issues – что новое, "
                                          "get_issue – карточка, comment, set_status, update_issue (серьёзность, "
                                          "версия исправления, ссылки), assign, mark_duplicate, stats – метрики; "
                                          "автору – ask_reporter, reply_to_reporter (файл – attach_reply_file); "
                                          "кому решать по обращению – resolve_assignees (правила – "
                                          "get_assignment_rules, set_assignment_rules). "
                                          "Порядок разбора: /docs/tracker.md."})
    if method == "ping":
        return _rpc(rid, {})
    if method == "tools/list":
        return _rpc(rid, {"tools": TOOLS})
    if method == "tools/call":
        try:
            out = await _call(tracker, actor, str(params.get("name")), params.get("arguments") or {})
        except TrackerError as e:
            return _rpc(rid, {"content": [{"type": "text", "text": f"{e.status}: {e.detail}"}], "isError": True})
        except ValueError as e:   # ошибки проверки аргументов
            return _rpc(rid, {"content": [{"type": "text", "text": f"422: {str(e)[:1000]}"}], "isError": True})
        return _rpc(rid, {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=1)}],
                          "structuredContent": out})
    return _rpc(rid, error=(-32601, f"нет метода {method}"))


# --- маршруты ---------------------------------------------------------------------------------------------------------

def tracker_router(vendor_id: str, admins: set[str], build: str, hash_key: Any,
                   operator: Any = None, admin_token: str = "", editors: set[str] | None = None) -> APIRouter:
    """operator(почта) – режим организации: кого из пущенных облаком считать оператором трекера. admin_token – токен
    оператора (Authorization: Bearer): он вправе менять продукт, значит и правила назначения."""

    async def actor(request: Request,
                    x_tracker_token: str | None = Header(default=None, alias="X-Tracker-Token",
                                                        max_length=200),
                    x_oaf_caller: str | None = Header(default=None, alias="X-OAF-Caller"),
                    x_oaf_public: str | None = Header(default=None, alias="X-OAF-Public"),
                    x_user_email: str | None = Header(default=None, alias="X-User-Email", max_length=200),
                    x_caller: str | None = Header(default=None, alias="X-Caller", max_length=200),
                    authorization: str | None = Header(default=None, max_length=400)) -> Actor:
        if operator is not None and x_oaf_public != "1":
            if operator(x_user_email):
                return Actor(vendor_id, (x_user_email or "").lower(), admin=True)
            if not x_user_email and (x_caller or "").startswith("web:") and request.method == "GET":
                # веб-приложение организации (пульт) в фоне, без сотрудника, – только чтение
                return Actor(vendor_id, x_caller or "web")
        if x_tracker_token:
            found = await request.app.state.store.key_product(hash_key(x_tracker_token))
            if found and found[0].startswith(TOKEN_PREFIX):
                return Actor(found[0][len(TOKEN_PREFIX):], found[1])
            raise HTTPException(status_code=401, detail="Токен трекера не принят")
        if x_oaf_public != "1" and x_oaf_caller and x_oaf_caller in admins:
            return Actor(vendor_id or x_oaf_caller, f"вендор {x_oaf_caller}", admin=True)
        given = (authorization or "").removeprefix("Bearer ").strip()
        if admin_token and given and hmac.compare_digest(given, admin_token):
            return Actor(vendor_id, "оператор", admin=True)
        raise HTTPException(status_code=401, detail="Нужен токен трекера (X-Tracker-Token)")

    def tracker(request: Request) -> Tracker:
        t = Tracker(request.app.state.store, request.app.state.files, getattr(request.app.state, "messages", None),
                    vendor_id)
        t.editors = editors or set()
        return t

    async def run(coro: Any) -> Any:
        try:
            return await coro
        except TrackerError as e:
            raise HTTPException(status_code=e.status, detail=e.detail) from None

    r = APIRouter()

    @r.get("/v1/tracker/issues", operation_id="listIssues")
    async def list_issues(request: Request, who: Actor = Depends(actor),
                          status: str | None = Query(default=None, max_length=40),
                          assignee: str | None = Query(default=None, max_length=200),
                          item: str | None = Query(default=None, max_length=64),
                          product: str | None = Query(default=None, max_length=64),
                          limit: int = Query(default=50, ge=1, le=200),
                          severity: Severity | None = Query(default=None),
                          overdue: bool = Query(default=False),
                          fixed_in: str | None = Query(default=None, alias="fixedIn", max_length=64)) -> dict:
        return await run(tracker(request).list_issues(who, status, assignee, item, product, limit, severity,
                                                      overdue, fixed_in))

    @r.get("/v1/tracker/stats", operation_id="issueStats")
    async def stats(request: Request, who: Actor = Depends(actor),
                    product: str | None = Query(default=None, max_length=64),
                    days: int = Query(default=30, ge=1, le=365)) -> dict:
        return await run(tracker(request).stats(who, product, days))

    @r.post("/v1/tracker/issues/{issue_id}/tracking", operation_id="updateIssue")
    async def update_issue(issue_id: str, body: TrackingIn, request: Request, who: Actor = Depends(actor)) -> dict:
        return await run(tracker(request).update_issue(who, issue_id, body,
                                                       body.model_fields_set & {"severity", "fixed_in"}))

    @r.get("/v1/tracker/issues/{issue_id}", operation_id="getIssue")
    async def get_issue(issue_id: str, request: Request, who: Actor = Depends(actor),
                        include_log: bool = Query(default=False, alias="includeLog")) -> dict:
        return await run(tracker(request).get_issue(who, issue_id, include_log))

    @r.post("/v1/tracker/issues/{issue_id}/comments", operation_id="comment", status_code=201)
    async def comment(issue_id: str, body: CommentIn, request: Request, who: Actor = Depends(actor),
                      key: str | None = Header(default=None, alias="Idempotency-Key", max_length=200)) -> dict:
        return await run(tracker(request).comment(who, issue_id, body.text, key))

    @r.post("/v1/tracker/issues/{issue_id}/status", operation_id="setStatus")
    async def set_status(issue_id: str, body: StatusIn, request: Request, who: Actor = Depends(actor)) -> dict:
        return await run(tracker(request).set_status(who, issue_id, body.status, body.note))

    @r.post("/v1/tracker/issues/{issue_id}/assignee", operation_id="assign")
    async def assign(issue_id: str, body: AssignIn, request: Request, who: Actor = Depends(actor)) -> dict:
        return await run(tracker(request).assign(who, issue_id, body.assignee))

    @r.post("/v1/tracker/issues/{issue_id}/duplicate", operation_id="markDuplicate")
    async def duplicate(issue_id: str, body: DuplicateIn, request: Request, who: Actor = Depends(actor)) -> dict:
        return await run(tracker(request).mark_duplicate(who, issue_id, body.of))

    @r.post("/v1/tracker/issues/{issue_id}/ask", operation_id="askReporter")
    async def ask(issue_id: str, body: ReplyIn, request: Request, who: Actor = Depends(actor),
                  key: str | None = Header(default=None, alias="Idempotency-Key", max_length=200)) -> dict:
        return await run(tracker(request).ask_reporter(who, issue_id, body.text, key, body.files))

    @r.post("/v1/tracker/issues/{issue_id}/reply", operation_id="replyToReporter")
    async def reply(issue_id: str, body: ReplyIn, request: Request, who: Actor = Depends(actor),
                    key: str | None = Header(default=None, alias="Idempotency-Key", max_length=200)) -> dict:
        return await run(tracker(request).reply_to_reporter(who, issue_id, body.text, key, body.resolve, body.files))

    @r.post("/v1/tracker/issues/{issue_id}/reply-files", operation_id="attachReplyFile")
    async def reply_file(issue_id: str, body: ReplyFileIn, request: Request, who: Actor = Depends(actor)) -> dict:
        return await run(tracker(request).attach_reply_file(who, issue_id, body.name, body.size))

    @r.get("/v1/tracker/products/{name}/assignment", operation_id="getAssignmentRules")
    async def get_rules(name: str, request: Request, who: Actor = Depends(actor)) -> dict:
        return await run(tracker(request).assignment_rules(who, name))

    @r.put("/v1/tracker/products/{name}/assignment", operation_id="setAssignmentRules")
    async def set_rules(name: str, body: AssignmentIn, request: Request, who: Actor = Depends(actor)) -> dict:
        return await run(tracker(request).set_assignment_rules(who, name, body))

    @r.post("/v1/tracker/assignment/resolve", operation_id="resolveAssignees")
    async def resolve(body: RouteQuery, request: Request, who: Actor = Depends(actor)) -> dict:
        return await run(tracker(request).resolve_assignees(who, body))

    @r.post("/mcp", include_in_schema=False)
    async def mcp(request: Request, who: Actor = Depends(actor)) -> Response:
        try:
            msg = json.loads(await request.body())
        except ValueError:
            return JSONResponse(_rpc(None, error=(-32700, "не JSON")), status_code=400)
        if isinstance(msg, list):
            out = [x for x in [await mcp_message(tracker(request), who, m, build) for m in msg] if x]
            return JSONResponse(out) if out else Response(status_code=202)
        answer = await mcp_message(tracker(request), who, msg, build)
        return JSONResponse(answer) if answer else Response(status_code=202)

    @r.get("/mcp", include_in_schema=False)
    async def mcp_stream() -> Response:
        return Response(status_code=405, headers={"Allow": "POST"})

    @r.delete("/mcp", include_in_schema=False)
    async def mcp_end() -> Response:
        return Response(status_code=405, headers={"Allow": "POST"})

    return r
