from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

IssueKind = Literal["error", "gap", "other"]
# unverified – автор не подтверждён (веб-форма, агент без аккаунта): в каналы не доставляется.
# Работа поставщика: new → triaged → in_progress → waiting_reporter → resolved → closed; duplicate – дубль другой.
# seen и done – статусы до трекера: при старте хранилища переводятся в triaged и closed.
IssueStatus = Literal["unverified", "new", "triaged", "in_progress", "waiting_reporter", "resolved", "closed",
                      "duplicate", "seen", "done"]
Severity = Literal["s1", "s2", "s3"]
# сроки по серьёзности: (первая реакция, решение или обход); у S3 решение – по плану.
# Без серьёзности (заявку ещё не разобрали) реагировать – как на S2.
SLA: dict[str, tuple[timedelta, timedelta | None]] = {
    "s1": (timedelta(hours=1), timedelta(days=1)),
    "s2": (timedelta(days=1), timedelta(days=7)),
    "s3": (timedelta(days=7), None),
}
OPEN_STATUSES = {"unverified", "new", "triaged", "in_progress", "waiting_reporter", "seen"}
LinkKind = Literal["mr", "commit", "upstream", "task", "other"]
TrackerStatus = Literal["new", "triaged", "in_progress", "waiting_reporter", "resolved", "closed"]
# куда можно перейти из статуса; closed – из любого открытого; duplicate – только операцией markDuplicate
TRANSITIONS: dict[str, set[str]] = {
    "unverified": {"new", "triaged", "closed"},
    "new": {"triaged", "in_progress", "waiting_reporter", "resolved", "closed"},
    "triaged": {"in_progress", "waiting_reporter", "resolved", "closed"},
    "in_progress": {"triaged", "waiting_reporter", "resolved", "closed"},
    "waiting_reporter": {"in_progress", "resolved", "closed"},
    "resolved": {"in_progress", "closed"},
    "closed": {"in_progress"},
    "duplicate": {"in_progress"},
}
LEGACY_STATUS = {"seen": "triaged", "done": "closed"}
Visibility = Literal["internal", "reporter"]
ProductKind = Literal["skill", "gateway", "app", "client", "service"]
FieldType = Literal["string", "text", "enum", "bool", "number"]
WayIn = Literal["proof", "key", "web"]
NAME = r"^[a-z0-9][a-z0-9-]{0,62}$"
VENDOR = r"^[a-z0-9][a-z0-9-]{1,30}$"
DeliveryState = Literal["pending", "sent", "failed"]


class FormField(BaseModel):
    """Поле формы обращения продукта. auto – что клиент может заполнить сам (например, client.version)."""

    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,39}$")
    label: str = Field(min_length=1, max_length=120)
    type: FieldType = "string"
    required: bool = False
    hint: str = Field(default="", max_length=500)
    options: list[str] = Field(default_factory=list, max_length=50)
    auto: str | None = Field(default=None, max_length=60)
    max_length: int = Field(default=2000, ge=1, le=50_000)


class Link(BaseModel):
    label: str = Field(min_length=1, max_length=80)
    url: str = Field(pattern=r"^https://\S+$", max_length=500)


class Release(BaseModel):
    """Выпуск продукта: что нового – для людей на странице поддержки и для агентов в llms.txt."""

    version: str = Field(min_length=1, max_length=64)
    date: date
    title: str = Field(default="", max_length=200)
    notes: str = Field(default="", max_length=8000, description="markdown: списки и абзацы")


class Product(BaseModel):
    """Продукт вендора и его форма обращения – публикуется на адресе поддержки (GET /v1/products)."""

    name: str = Field(pattern=NAME)
    kind: ProductKind
    title: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=2000)
    components: list[str] = Field(default_factory=list, max_length=50)
    fields: list[FormField] = Field(default_factory=list, max_length=30)
    accepts: list[WayIn] = Field(default_factory=lambda: ["proof", "key", "web"])
    links: list[Link] = Field(default_factory=list, max_length=10, description="документация, статус, загрузка")
    notice: str = Field(default="", max_length=4000,
                        description="объявление вендора: известные проблемы и обходы – видно до отправки обращения")
    releases: list[Release] = Field(default_factory=list, max_length=50,
                                    description="выпуски, новый первым: что нового в каждой версии")
    vendor: str | None = Field(default=None, pattern=VENDOR, description=(
        "организация-владелец: заявки идут в её трекер (токен трекера этой организации); пусто – поставщик этой "
        "поддержки"))
    contact: str | None = Field(default=None, max_length=200, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", description=(
        "почта автора продукта в «Сообщениях» 1Yes: ему – уведомление о новой заявке"))
    updated_at: datetime | None = None


class ProductRef(BaseModel):
    name: str = Field(pattern=NAME)
    version: str | None = Field(default=None, max_length=64)
    component: str | None = Field(default=None, max_length=64)


class IssueIn(BaseModel):
    """What an agent or a person reports. Field limits match the bb tool `oneyes_report_issue`."""

    kind: IssueKind
    title: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=20_000)
    item: str | None = Field(default=None, max_length=64, description="Skill or gateway the issue is about")
    log: str = Field(default="", max_length=50_000)
    context: dict[str, str] = Field(default_factory=dict)
    reply_ok: bool = Field(default=False, description="Автор согласен, чтобы поставщик ему ответил")
    product: ProductRef | None = None
    fields: dict[str, str] = Field(default_factory=dict)
    attachments: list[str] = Field(default_factory=list, max_length=10, description=(
        "вложения: id из POST /v1/attachments, файл уже загружен по ссылке"))
    contact_email: str | None = Field(default=None, max_length=200, description=(
        "Почта для ответа – только у обращения без подтверждения личности; не проверяется"))

    @field_validator("fields")
    @classmethod
    def _fields(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > 30 or any(len(k) > 40 or len(v) > 50_000 for k, v in value.items()):
            raise ValueError("fields: up to 30, key up to 40 chars, value up to 50 000")
        return value

    @field_validator("context")
    @classmethod
    def _context(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > 20 or any(len(k) > 40 or len(v) > 500 for k, v in value.items()):
            raise ValueError("context: up to 20 fields, key up to 40 chars, value up to 500")
        return value


class IssueStatusIn(BaseModel):
    status: IssueStatus


class Delivery(BaseModel):
    channel: str
    state: DeliveryState = "pending"
    attempts: int = 0
    next_at: datetime
    error: str | None = None
    sent_at: datetime | None = None
    ref: str | None = Field(default=None, description="Message id returned by the channel gateway")


class AttachmentIn(BaseModel):
    name: str = Field(min_length=1, max_length=200, description="имя файла, как его увидит вендор")
    size: int = Field(ge=1, le=25 * 1024 * 1024, description="размер в байтах, до 25 МБ")


class FileRef(BaseModel):
    id: str
    name: str
    size: int


class Attachment(FileRef):
    tenant_id: str
    created_at: datetime
    issue_id: str | None = None
    deleted: bool = False


class IssueLink(BaseModel):
    kind: LinkKind = "other"
    url: str = Field(pattern=r"^https://\S+$", max_length=500)
    label: str = Field(default="", max_length=120)


class Issue(IssueIn):
    id: str
    vendor: str
    tenant_id: str
    user_id: str
    status: IssueStatus = "new"
    created_at: datetime
    status_at: datetime | None = None
    deliveries: list[Delivery] = Field(default_factory=list)
    idempotency_key: str | None = None
    reporter_email: str | None = None
    way_in: str | None = Field(default=None, description="proof | key | web | anonymous | cloud | gateway")
    redacted: list[str] = Field(default_factory=list,
                                description="что вырезано на приёме: токен, ключ, пароль, почта, телефон")
    files: list[FileRef] = Field(default_factory=list, description="вложения обращения")
    assignee: str | None = None
    duplicate_of: str | None = None
    reporters_count: int = Field(default=1, description="сколько авторов сообщили то же: основная + дубли")
    severity: Severity | None = Field(default=None, description="s1 – блокирует, обхода нет; s2 – мешает, обход "
                                                                "есть; s3 – мелочь, вопрос, пожелание")
    fixed_in: str | None = Field(default=None, max_length=64, description="версия продукта, где исправлено")
    links: list[IssueLink] = Field(default_factory=list, max_length=20, description="MR, коммит, апстрим, задача")
    first_response_at: datetime | None = Field(default=None, description="первая реакция: разбор или вопрос автору")
    resolved_at: datetime | None = Field(default=None, description="когда решена; переоткрытие сбрасывает")
    reopened: int = Field(default=0, description="сколько раз переоткрывали после resolved или closed")

    def sla(self, at: datetime) -> dict[str, Any]:
        """Сроки заявки и что просрочено сейчас (respond – нет реакции, resolve – не решена)."""
        respond, resolve = SLA[self.severity or "s2"]
        respond_by = self.created_at + respond
        resolve_by = self.created_at + resolve if (resolve and self.severity) else None
        open_ = self.status in OPEN_STATUSES
        overdue = None
        if open_ and self.first_response_at is None and at > respond_by:
            overdue = "respond"
        elif open_ and resolve_by is not None and self.resolved_at is None and at > resolve_by:
            overdue = "resolve"
        return {"severity": self.severity, "respond_by": respond_by.isoformat(),
                "resolve_by": resolve_by.isoformat() if resolve_by else None, "overdue": overdue}

    def view(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude={"idempotency_key"})

    def brief(self) -> dict[str, Any]:
        """Для списка трекера: без лога и без данных автора."""
        return self.model_dump(mode="json", include={
            "id", "kind", "title", "status", "status_at", "created_at", "item", "product", "assignee",
            "duplicate_of", "reporters_count", "way_in", "reply_ok", "redacted", "severity", "fixed_in"})


class Comment(BaseModel):
    id: str
    issue_id: str
    at: datetime
    author: str = Field(max_length=200)
    visibility: Visibility = "internal"
    text: str = Field(min_length=1, max_length=20_000)
