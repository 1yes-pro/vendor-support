"""Правила назначения: кому решать по обращению. Агент процесса спрашивает трекер (resolveAssignees) и отдаёт ответ
решению человека: ask(deciders=assignees, fallback=fallback, route=route). Правила ведут люди – инженер внедрения и
руководитель поддержки – здесь, у продукта, а не в тексте навыка агента.

Правила продукта идут по порядку, первое подошедшее побеждает. Условия правила (when) все необязательны: между
условиями И, внутри списка ИЛИ. Ни одно правило не подошло – ответственный продукта (Product.contact)."""

from __future__ import annotations

import re
from datetime import datetime, time, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from vendor_support.models import NAME, Issue, IssueKind, Product, Severity

Day = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DAYS: tuple[str, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DAY_RU = {"mon": "пн", "tue": "вт", "wed": "ср", "thu": "чт", "fri": "пт", "sat": "сб", "sun": "вс"}
EMAIL = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"
HHMM = r"^([01][0-9]|2[0-3]):[0-5][0-9]$"
MAX_RULES = 50
Email = str


def zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ValueError(f"пояс {name!r} неизвестен – нужен пояс IANA, например Europe/Moscow") from e


def _emails(value: list[str]) -> list[str]:
    bad = [v for v in value if not re.fullmatch(EMAIL, v) or len(v) > 200]
    if bad:
        raise ValueError(f"не почта: {bad[0][:60]}")
    out: list[str] = []
    for v in value:
        if v.lower() not in out:
            out.append(v.lower())
    return out


class Schedule(BaseModel):
    """Когда правило действует. Окно через полночь (from 20:00, to 08:00) – ночь, начавшаяся в указанный день."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    days: list[Day] = Field(default_factory=list, description="пусто – каждый день")
    start: str | None = Field(default=None, alias="from", pattern=HHMM, description="ЧЧ:ММ, включительно")
    end: str | None = Field(default=None, alias="to", pattern=HHMM, description="ЧЧ:ММ, не включая")
    tz: str | None = Field(default=None, max_length=64, description="пояс IANA; пусто – tz правил продукта")

    @field_validator("tz")
    @classmethod
    def _tz(cls, value: str | None) -> str | None:
        if value:
            zone(value)
        return value or None

    @model_validator(mode="after")
    def _window(self) -> Schedule:
        if (self.start is None) != (self.end is None):
            raise ValueError("расписание: from и to – вместе или ни одного")
        if self.start is not None and self.start == self.end:
            raise ValueError("расписание: from и to совпадают – окно пустое; весь день – без from и to")
        if len(set(self.days)) != len(self.days):
            raise ValueError("расписание: день повторяется")
        return self

    def says(self, tz: str) -> str:
        days = self._days_text()
        hours = f"{self.start}–{self.end}" if self.start else "весь день"
        return f"{days} {hours} {self.tz or tz}".strip()

    def _days_text(self) -> str:
        if not self.days or len(self.days) == 7:
            return "ежедневно"
        idx = sorted(DAYS.index(d) for d in self.days)
        if len(idx) > 2 and idx == list(range(idx[0], idx[-1] + 1)):
            return f"{DAY_RU[DAYS[idx[0]]]}–{DAY_RU[DAYS[idx[-1]]]}"
        return ",".join(DAY_RU[DAYS[i]] for i in idx)

    def check(self, at: datetime, tz: str) -> str | None:
        """None – в окне; иначе – почему нет (для skipped)."""
        local = at.astimezone(zone(self.tz or tz))
        moment = local.time().replace(second=0, microsecond=0)
        day = local
        if self.start is not None and self.end is not None:
            start, end = time.fromisoformat(self.start), time.fromisoformat(self.end)
            if start < end:
                inside = start <= moment < end
            else:   # через полночь: вечер – этот день, утро – ночь предыдущего
                inside = moment >= start or moment < end
                if moment < end:
                    day = local - timedelta(days=1)
            if not inside:
                return f"расписание: {local:%H:%M} {self.tz or tz} – вне {self.start}–{self.end}"
        if self.days and DAYS[day.weekday()] not in self.days:
            return f"расписание: {DAY_RU[DAYS[day.weekday()]]} – не {self._days_text()}"
        return None


class When(BaseModel):
    """Условия правила. Все необязательны; между условиями И, внутри списка ИЛИ. Пусто – подходит всем."""

    model_config = ConfigDict(extra="forbid")

    component: list[str] = Field(default_factory=list, max_length=50)
    severity: list[Severity] = Field(default_factory=list)
    kind: list[IssueKind] = Field(default_factory=list)
    reporter: list[str] = Field(default_factory=list, max_length=100,
                                description="почта автора или домен: anna@example.com, example.com")
    tenant: list[str] = Field(default_factory=list, max_length=100, description="организация автора – tenant_id")
    version: list[str] = Field(default_factory=list, max_length=50, description="точно 2.4.1 или начало 2.4.*")
    fields: dict[str, list[str]] = Field(default_factory=dict, description="поле формы → допустимые значения")
    schedule: Schedule | None = None

    @field_validator("reporter")
    @classmethod
    def _reporter(cls, value: list[str]) -> list[str]:
        out = []
        for v in value:
            v = v.strip().lower().removeprefix("@")
            if not (re.fullmatch(EMAIL, v) or re.fullmatch(r"^[a-z0-9.-]+\.[a-z0-9-]+$", v)) or len(v) > 200:
                raise ValueError(f"reporter: почта или домен, не {v[:60]!r}")
            out.append(v)
        return out

    @field_validator("component", "tenant", "version")
    @classmethod
    def _plain(cls, value: list[str]) -> list[str]:
        if any(not v.strip() or len(v) > 200 for v in value):
            raise ValueError("пустое или длиннее 200 значение")
        return [v.strip() for v in value]

    @field_validator("fields")
    @classmethod
    def _fields(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        if len(value) > 30 or any(not v or len(v) > 50 for v in value.values()):
            raise ValueError("fields: до 30 полей, у каждого от 1 до 50 значений")
        return value

    def says(self, tz: str) -> str:
        """Условия словами – для route."""
        parts: list[str] = []
        if self.component:
            parts.append("часть " + " или ".join(self.component))
        if self.severity:
            parts.append("серьёзность " + " или ".join(self.severity))
        if self.kind:
            parts.append("вид " + " или ".join(self.kind))
        if self.reporter:
            parts.append("автор " + " или ".join(self.reporter))
        if self.tenant:
            parts.append("организация " + " или ".join(self.tenant))
        if self.version:
            parts.append("версия " + " или ".join(self.version))
        for name, values in self.fields.items():
            parts.append(f"{name} " + " или ".join(values))
        if self.schedule:
            parts.append(self.schedule.says(tz))
        return "; ".join(parts) or "для всех обращений"


class AssignmentRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str = Field(min_length=1, max_length=200, description="имя правила словами людей – попадёт в route")
    when: When = Field(default_factory=When)
    assignees: list[Email] = Field(min_length=1, max_length=20, description="ответственные – решает первый ответивший")
    fallback: list[Email] = Field(default_factory=list, max_length=20, description="запасные – если те не ответили")

    @field_validator("assignees", "fallback")
    @classmethod
    def _norm(cls, value: list[str]) -> list[str]:
        return _emails(value)


class AssignmentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tz: str = Field(default="UTC", max_length=64, description="пояс расписаний по умолчанию, IANA")
    rules: list[AssignmentRule] = Field(default_factory=list, max_length=MAX_RULES)

    @field_validator("tz")
    @classmethod
    def _tz(cls, value: str) -> str:
        zone(value)
        return value


class Assignment(AssignmentIn):
    """Правила назначения продукта – хранятся отдельно от продукта: putProduct их не стирает, наружу не публикуются."""

    product: str = Field(pattern=NAME)
    updated_at: datetime | None = None
    updated_by: str | None = Field(default=None, max_length=200)


class RouteQuery(BaseModel):
    """По обращению (issue_id) или по параметрам «что если» (product и остальное)."""

    model_config = ConfigDict(extra="forbid")

    issue_id: str | None = Field(default=None, max_length=40)
    product: str | None = Field(default=None, max_length=64)
    component: str | None = Field(default=None, max_length=64)
    version: str | None = Field(default=None, max_length=64)
    severity: Severity | None = None
    kind: IssueKind | None = None
    reporter: str | None = Field(default=None, max_length=200)
    tenant: str | None = Field(default=None, max_length=200)
    fields: dict[str, str] = Field(default_factory=dict)
    at: datetime | None = None

    @classmethod
    def of_issue(cls, issue: Issue, product: str, at: datetime | None = None) -> RouteQuery:
        ref = issue.product
        return cls(issue_id=issue.id, product=product, component=ref.component if ref else None,
                   version=ref.version if ref else None, severity=issue.severity, kind=issue.kind,
                   reporter=issue.reporter_email or issue.contact_email, tenant=issue.tenant_id,
                   fields=issue.fields, at=at)


def problems(product: Product, a: AssignmentIn) -> list[str]:
    """Что в правилах не сходится с продуктом: часть, поле формы, значение поля. Пусто – годится."""
    out: list[str] = []
    known = {f.name: f for f in product.fields}
    for n, rule in enumerate(a.rules):
        at = f"rules[{n}] «{rule.note}»"
        for c in rule.when.component:
            if c not in product.components:
                have = ", ".join(product.components) or "частей нет"
                out.append(f"{at}: часть {c} – нет у {product.name}; есть: {have}")
        for name, values in rule.when.fields.items():
            f = known.get(name)
            if f is None:
                out.append(f"{at}: поля {name} нет в форме {product.name}")
            elif f.type == "enum":
                out += [f"{at}: {name} – одно из {', '.join(f.options)}, не {v}" for v in values if v not in f.options]
            elif f.type == "bool":
                out += [f"{at}: {name} – true или false, не {v}" for v in values if v not in ("true", "false")]
    return out


def _miss(when: When, q: RouteQuery, at: datetime, tz: str) -> str | None:
    """Первое несовпавшее условие словами; None – правило подходит."""
    if when.component and q.component not in when.component:
        return f"component: {q.component or 'не указана'} – не {', '.join(when.component)}"
    if when.severity and q.severity not in when.severity:
        return f"severity: {q.severity or 'не поставлена'} – не {', '.join(when.severity)}"
    if when.kind and q.kind not in when.kind:
        return f"kind: {q.kind or 'нет'} – не {', '.join(when.kind)}"
    if when.reporter:
        email = (q.reporter or "").lower()
        domain = email.rsplit("@", 1)[-1] if "@" in email else ""
        if not email or not any(r == email or r == domain or domain.endswith("." + r) for r in when.reporter):
            return f"reporter: {email or 'автор неизвестен'} – не {', '.join(when.reporter)}"
    if when.tenant and q.tenant not in when.tenant:
        return f"tenant: {q.tenant or 'нет'} – не {', '.join(when.tenant)}"
    if when.version:
        v = q.version or ""
        if not v or not any(v == p or (p.endswith("*") and v.startswith(p[:-1])) for p in when.version):
            return f"version: {v or 'не указана'} – не {', '.join(when.version)}"
    for name, values in when.fields.items():
        got = (q.fields.get(name) or "").strip()
        if got.lower() not in {x.strip().lower() for x in values}:
            return f"fields.{name}: {got or 'пусто'} – не {', '.join(values)}"
    if when.schedule:
        return when.schedule.check(at, tz)
    return None


def resolve(product: Product, rules: Assignment | None, q: RouteQuery, at: datetime) -> dict[str, Any]:
    """Кому решать: первое подошедшее правило; ни одно – ответственный продукта (contact)."""
    a = rules or Assignment(product=product.name)
    skipped: list[dict[str, Any]] = []
    out: dict[str, Any] = {"product": product.name, "issue_id": q.issue_id, "at": at.isoformat()}
    for n, rule in enumerate(a.rules):
        why = _miss(rule.when, q, at, a.tz)
        if why is not None:
            skipped.append({"index": n, "note": rule.note, "why": why})
            continue
        route = f"правило «{rule.note}» продукта {product.name}: {rule.when.says(a.tz)}"
        return {**out, "assignees": rule.assignees, "fallback": [f for f in rule.fallback if f not in rule.assignees],
                "source": "rule", "rule": {"index": n, "note": rule.note}, "route": route, "skipped": skipped}
    why = f"ни одно из {len(a.rules)} правил не подошло" if a.rules else "правил назначения нет"
    if product.contact:
        return {**out, "assignees": [product.contact.lower()], "fallback": [], "source": "contact", "rule": None,
                "route": f"ответственный продукта {product.name}: {why}", "skipped": skipped}
    return {**out, "assignees": [], "fallback": [], "source": "none", "rule": None,
            "route": f"у продукта {product.name} некому решать: {why}, ответственного (contact) нет",
            "skipped": skipped}


def view(product: Product, a: Assignment | None) -> dict[str, Any]:
    """Правила продукта для чтения: с правилом по умолчанию и тем, что уже не сходится с продуктом."""
    a = a or Assignment(product=product.name)
    data = a.model_dump(mode="json", by_alias=True, exclude_none=False)
    for rule in data["rules"]:
        when = rule["when"]
        for k in [k for k, v in when.items() if v in ([], {}, None)]:
            when.pop(k)
        if when.get("schedule"):
            when["schedule"] = {k: v for k, v in when["schedule"].items() if v not in ([], None)}
    data["default"] = {"assignees": [product.contact.lower()] if product.contact else [], "source": "contact",
                       "note": "ответственный продукта (contact) – если ни одно правило не подошло"}
    data["problems"] = problems(product, a)
    return data
