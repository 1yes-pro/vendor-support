"""Хранилище обращений: YDB Serverless в облаке (ydb_store.py), память – в проверках и локально."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from typing import Protocol

from vendor_support.assignment import Assignment
from vendor_support.models import Attachment, Comment, Delivery, Issue, IssueStatus, Product


def now() -> datetime:
    return datetime.now(UTC)


def new_issue_id() -> str:
    # Same shape as the ids bb already shows to users: ri-<10 hex>.
    return "ri-" + secrets.token_hex(5)


class Store(Protocol):
    async def init(self) -> None: ...
    async def insert(self, issue: Issue) -> Issue: ...
    async def get(self, issue_id: str) -> Issue | None: ...
    async def by_idempotency(self, tenant_id: str, key: str) -> Issue | None: ...
    async def list(self, status: IssueStatus | None, vendor: str | None, limit: int) -> list[Issue]: ...
    async def set_status(self, issue_id: str, status: IssueStatus) -> Issue | None: ...
    async def due_deliveries(self, limit: int) -> list[Issue]: ...
    async def save_delivery(self, issue_id: str, index: int, delivery: Delivery) -> None: ...
    async def save(self, issue: Issue) -> Issue: ...
    async def products(self) -> list[Product]: ...
    async def product(self, name: str) -> Product | None: ...
    async def put_product(self, product: Product) -> Product: ...
    async def delete_product(self, name: str) -> bool: ...
    async def assignment(self, product: str) -> Assignment | None: ...
    async def put_assignment(self, rules: Assignment) -> Assignment: ...
    async def add_key(self, key_hash: str, product: str, label: str) -> None: ...
    async def key_product(self, key_hash: str) -> tuple[str, str] | None: ...
    async def keys(self, product: str) -> list[dict]: ...
    async def revoke_key(self, product: str, key_id: str) -> bool: ...
    async def add_comment(self, comment: Comment) -> Comment: ...
    async def comments(self, issue_id: str) -> list[Comment]: ...
    async def add_attachment(self, att: Attachment) -> Attachment: ...
    async def attachment(self, aid: str) -> Attachment | None: ...
    async def bind_attachments(self, ids: list[str], issue_id: str) -> None: ...
    async def stale_attachments(self, bound_before: datetime, pending_before: datetime,
                                limit: int) -> list[Attachment]: ...
    async def attachment_deleted(self, aid: str) -> None: ...


class MemoryStore:
    def __init__(self) -> None:
        self.issues: dict[str, Issue] = {}
        self.catalog: dict[str, Product] = {}
        self.product_keys: dict[str, dict] = {}   # hash -> {product, label, created, revoked}
        self.notes: list[Comment] = []
        self.files: dict[str, Attachment] = {}
        self.rules: dict[str, Assignment] = {}   # правила назначения по продукту

    async def init(self) -> None:
        return None

    async def insert(self, issue: Issue) -> Issue:
        self.issues[issue.id] = issue.model_copy(deep=True)
        return issue

    async def get(self, issue_id: str) -> Issue | None:
        issue = self.issues.get(issue_id)
        return issue.model_copy(deep=True) if issue else None

    async def by_idempotency(self, tenant_id: str, key: str) -> Issue | None:
        for issue in self.issues.values():
            if issue.tenant_id == tenant_id and issue.idempotency_key == key:
                return issue.model_copy(deep=True)
        return None

    async def list(self, status: IssueStatus | None, vendor: str | None, limit: int) -> list[Issue]:
        found = [i for i in self.issues.values()
                 if (status is None or i.status == status) and (vendor is None or i.vendor == vendor)]
        found.sort(key=lambda i: i.created_at, reverse=True)
        return [i.model_copy(deep=True) for i in found[:limit]]

    async def set_status(self, issue_id: str, status: IssueStatus) -> Issue | None:
        issue = self.issues.get(issue_id)
        if issue is None:
            return None
        issue.status, issue.status_at = status, now()
        return issue.model_copy(deep=True)

    async def due_deliveries(self, limit: int) -> list[Issue]:
        moment = now()
        due = [i for i in self.issues.values()
               if any(d.state == "pending" and d.next_at <= moment for d in i.deliveries)]
        due.sort(key=lambda i: i.created_at)
        return [i.model_copy(deep=True) for i in due[:limit]]

    async def save_delivery(self, issue_id: str, index: int, delivery: Delivery) -> None:
        found = self.issues[issue_id].deliveries
        if index == len(found):
            found.append(delivery.model_copy())
        else:
            found[index] = delivery.model_copy()

    async def save(self, issue: Issue) -> Issue:
        deliveries = self.issues[issue.id].deliveries if issue.id in self.issues else issue.deliveries
        self.issues[issue.id] = issue.model_copy(update={"deliveries": deliveries}, deep=True)
        return issue

    async def products(self) -> list[Product]:
        return [p.model_copy(deep=True) for _, p in sorted(self.catalog.items())]

    async def product(self, name: str) -> Product | None:
        p = self.catalog.get(name)
        return p.model_copy(deep=True) if p else None

    async def put_product(self, product: Product) -> Product:
        product = product.model_copy(update={"updated_at": now()})
        self.catalog[product.name] = product
        return product.model_copy(deep=True)

    async def delete_product(self, name: str) -> bool:
        return self.catalog.pop(name, None) is not None

    async def assignment(self, product: str) -> Assignment | None:
        a = self.rules.get(product)
        return a.model_copy(deep=True) if a else None

    async def put_assignment(self, rules: Assignment) -> Assignment:
        rules = rules.model_copy(update={"updated_at": now()}, deep=True)
        self.rules[rules.product] = rules
        return rules.model_copy(deep=True)

    async def add_key(self, key_hash: str, product: str, label: str) -> None:
        self.product_keys[key_hash] = {"product": product, "label": label, "created": now(), "revoked": False}

    async def key_product(self, key_hash: str) -> tuple[str, str] | None:
        k = self.product_keys.get(key_hash)
        return (k["product"], k["label"]) if k and not k["revoked"] else None

    async def keys(self, product: str) -> list[dict]:
        return [{"id": h[:12], "label": k["label"], "created": k["created"], "revoked": k["revoked"]}
                for h, k in sorted(self.product_keys.items(), key=lambda x: x[1]["created"]) if k["product"] == product]

    async def revoke_key(self, product: str, key_id: str) -> bool:
        for h, k in self.product_keys.items():
            if h.startswith(key_id) and k["product"] == product and not k["revoked"]:
                k["revoked"] = True
                return True
        return False

    async def add_comment(self, comment: Comment) -> Comment:
        self.notes.append(comment.model_copy())
        return comment

    async def comments(self, issue_id: str) -> list[Comment]:
        return sorted((c.model_copy() for c in self.notes if c.issue_id == issue_id), key=lambda c: c.at)

    async def add_attachment(self, att: Attachment) -> Attachment:
        self.files[att.id] = att.model_copy()
        return att

    async def attachment(self, aid: str) -> Attachment | None:
        a = self.files.get(aid)
        return a.model_copy() if a else None

    async def bind_attachments(self, ids: list[str], issue_id: str) -> None:
        for aid in ids:
            self.files[aid].issue_id = issue_id

    async def stale_attachments(self, bound_before: datetime, pending_before: datetime,
                                limit: int) -> list[Attachment]:
        stale = [a for a in self.files.values() if not a.deleted and a.created_at < (
            bound_before if a.issue_id else pending_before)]
        return [a.model_copy() for a in sorted(stale, key=lambda a: a.created_at)[:limit]]

    async def attachment_deleted(self, aid: str) -> None:
        self.files[aid].deleted = True
