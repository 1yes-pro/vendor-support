"""Одни и те же проверки для всех хранилищ. YDB – если задана база: VS_YDB_TEST_ENDPOINT, VS_YDB_TEST_DATABASE,
VS_YDB_TEST_TOKEN (например, база от шлюза облака: oafcloud.py db create … и db credentials …)."""

from __future__ import annotations

import os
from datetime import timedelta

import pytest

from vendor_support.models import Delivery, Issue, IssueLink
from vendor_support.store import MemoryStore, new_issue_id, now

YDB_ENV = ("VS_YDB_TEST_ENDPOINT", "VS_YDB_TEST_DATABASE", "VS_YDB_TEST_TOKEN")


pytestmark = pytest.mark.asyncio(loop_scope="module")


@pytest.fixture(scope="module")
async def ydb_store():
    """Один драйвер на модуль – как в сервисе: драйвер живёт всё время работы."""
    if not all(os.environ.get(k) for k in YDB_ENV):
        yield None
        return
    from vendor_support.ydb_store import YdbStore

    st = YdbStore(endpoint=os.environ["VS_YDB_TEST_ENDPOINT"], database=os.environ["VS_YDB_TEST_DATABASE"],
                  token=os.environ["VS_YDB_TEST_TOKEN"])
    await st.init()
    yield st
    await st.close()


@pytest.fixture(params=["memory", "ydb"])
async def store(request, ydb_store):
    if request.param == "memory":
        yield MemoryStore()
        return
    if ydb_store is None:
        pytest.skip("нет базы YDB для проверки (VS_YDB_TEST_*)")
    st = ydb_store
    await st._q("DELETE FROM deliveries")
    await st._q("DELETE FROM issues")
    await st._q("DELETE FROM product_keys")
    await st._q("DELETE FROM assignment")
    yield st


def make(vendor="1yes", tenant="t1", key=None, deliveries=0, at=None):
    return Issue(kind="error", title="Форма не показана", text="decline без пользователя", item="1yes-executor",
                 log="trace", context={"thread": "thr_1"}, id=new_issue_id(), vendor=vendor, tenant_id=tenant,
                 user_id="u1", created_at=at or now(), idempotency_key=key, reply_ok=True,
                 reporter_email="anna@acme.ru",
                 deliveries=[Delivery(channel=f"ch{i}", next_at=now()) for i in range(deliveries)])


async def test_insert_get(store):
    await store.init()
    issue = make(deliveries=2)
    await store.insert(issue)
    got = await store.get(issue.id)
    assert got is not None
    assert (got.title, got.text, got.item, got.log, got.context) == (issue.title, issue.text, issue.item, "trace",
                                                                      {"thread": "thr_1"})
    assert [d.channel for d in got.deliveries] == ["ch0", "ch1"] and got.status == "new"
    assert got.reply_ok is True and got.reporter_email == "anna@acme.ru"
    assert abs((got.created_at - issue.created_at).total_seconds()) < 0.001
    assert await store.get("ri-0000000000") is None


async def test_tracking_fields_survive_save(store):
    await store.init()
    issue = make()
    await store.insert(issue)
    got = await store.get(issue.id)
    assert (got.severity, got.fixed_in, got.links, got.first_response_at, got.reopened) == (None, None, [], None, 0)
    moment = now()
    await store.save(got.model_copy(update={
        "severity": "s1", "fixed_in": "0.48.6861", "first_response_at": moment, "resolved_at": moment, "reopened": 2,
        "links": [IssueLink(kind="mr", url="https://git.example/mr/188", label="фикс")]}))
    got = await store.get(issue.id)
    assert (got.severity, got.fixed_in, got.reopened) == ("s1", "0.48.6861", 2)
    assert got.links == [IssueLink(kind="mr", url="https://git.example/mr/188", label="фикс")]
    assert abs((got.first_response_at - moment).total_seconds()) < 0.001 and got.resolved_at is not None
    await store.set_status(issue.id, "closed")
    assert (await store.get(issue.id)).severity == "s1"   # смена статуса не теряет разбор


async def test_idempotency(store):
    issue = make(tenant="t-idem", key="k1")
    await store.insert(issue)
    assert (await store.by_idempotency("t-idem", "k1")).id == issue.id
    assert await store.by_idempotency("t-other", "k1") is None


async def test_list_filters_and_order(store):
    base = now()
    a = make(vendor="va", at=base - timedelta(seconds=3))
    b = make(vendor="va", at=base - timedelta(seconds=1))
    c = make(vendor="vb", at=base - timedelta(seconds=2))
    for i in (a, b, c):
        await store.insert(i)
    await store.set_status(c.id, "done")
    assert [i.id for i in await store.list(None, "va", 10)] == [b.id, a.id]
    assert [i.id for i in await store.list("done", None, 10)] == [c.id]
    assert [i.id for i in await store.list("new", "va", 1)] == [b.id]


async def test_status(store):
    issue = make()
    await store.insert(issue)
    changed = await store.set_status(issue.id, "seen")
    assert changed.status == "seen" and changed.status_at is not None
    assert await store.set_status("ri-0000000000", "seen") is None


async def test_products_and_keys(store):
    from vendor_support.models import Product, ProductRef

    for p in await store.products():
        await store.delete_product(p.name)
    p = Product(name="1yes-desktop", kind="client", title="Приложение", components=["provider-codex"],
                fields=[{"name": "os", "label": "ОС", "type": "enum", "options": ["macos"], "required": True}])
    saved = await store.put_product(p)
    assert saved.updated_at is not None
    got = await store.product("1yes-desktop")
    assert got.fields[0].options == ["macos"] and got.components == ["provider-codex"]
    assert [x.name for x in await store.products()] == ["1yes-desktop"]
    await store.add_key("h" * 64, "1yes-desktop", "farm")
    assert await store.key_product("h" * 64) == ("1yes-desktop", "farm")
    assert [k["label"] for k in await store.keys("1yes-desktop")] == ["farm"]
    assert await store.revoke_key("1yes-desktop", "h" * 12) is True
    assert await store.key_product("h" * 64) is None
    assert await store.delete_product("1yes-desktop") is True and await store.product("1yes-desktop") is None

    issue = make()
    issue = issue.model_copy(update={"product": ProductRef(name="1yes-desktop", version="0.48", component="x"),
                                     "fields": {"os": "macos"}, "way_in": "proof"})
    await store.insert(issue)
    got = await store.get(issue.id)
    assert (got.product.version, got.fields, got.way_in) == ("0.48", {"os": "macos"}, "proof")
    await store.save(got.model_copy(update={"fields": {"os": "windows"}, "status": "seen"}))
    again = await store.get(issue.id)
    assert (again.fields, again.status, len(again.deliveries)) == ({"os": "windows"}, "seen", 0)


async def test_assignment_rules_survive_and_replace(store):
    from vendor_support.assignment import Assignment

    await store.init()
    assert await store.assignment("1yes-desktop") is None
    night = {"note": "ночь – дежурный", "assignees": ["Duty@Example.com"], "fallback": ["lead@example.com"],
             "when": {"component": ["provider-codex"], "severity": ["s1"], "fields": {"os": ["macos"]},
                      "reporter": ["example.com"], "schedule": {"days": ["fri"], "from": "20:00", "to": "08:00"}}}
    rules = Assignment.model_validate({"product": "1yes-desktop", "tz": "Europe/Moscow",
                                       "updated_by": "lead@example.com", "rules": [night]})
    saved = await store.put_assignment(rules)
    assert saved.updated_at is not None
    got = await store.assignment("1yes-desktop")
    assert got.tz == "Europe/Moscow" and got.updated_by == "lead@example.com" and got.updated_at is not None
    rule = got.rules[0]
    assert rule.assignees == ["duty@example.com"] and rule.fallback == ["lead@example.com"]
    assert (rule.when.schedule.start, rule.when.schedule.end, rule.when.schedule.days) == ("20:00", "08:00", ["fri"])
    assert rule.when.fields == {"os": ["macos"]} and rule.when.reporter == ["example.com"]
    await store.put_assignment(Assignment(product="1yes-desktop", rules=[]))   # замена целиком
    again = await store.assignment("1yes-desktop")
    assert again.rules == [] and again.tz == "UTC" and again.updated_by is None
    assert await store.assignment("other") is None


async def test_due_deliveries(store):
    issue = make(deliveries=2)
    await store.insert(issue)
    due = await store.due_deliveries(10)
    assert issue.id in [i.id for i in due]
    sent = issue.deliveries[0].model_copy(update={"state": "sent", "attempts": 1, "sent_at": now(), "ref": "m1"})
    later = issue.deliveries[1].model_copy(update={"attempts": 1, "error": "503",
                                                    "next_at": now() + timedelta(hours=1)})
    await store.save_delivery(issue.id, 0, sent)
    await store.save_delivery(issue.id, 1, later)
    assert issue.id not in [i.id for i in await store.due_deliveries(10)]
    got = await store.get(issue.id)
    assert [(d.state, d.ref, d.error) for d in got.deliveries] == [("sent", "m1", None), ("pending", None, "503")]


@pytest.mark.parametrize("how", ["token", "anonymous", "metadata"])
def test_ydb_store_picks_credentials_for_every_way_in(how, monkeypatch):
    """Конструктор выбирает вход без ошибки при любом способе (драйвер подменён – без сети)."""
    import ydb.aio
    import ydb.iam

    from vendor_support.ydb_store import YdbStore

    made = {}
    monkeypatch.setattr(ydb.aio, "Driver", lambda **kw: made.update(kw) or object())
    monkeypatch.setattr(ydb.iam, "MetadataUrlCredentials", lambda: "metadata-credentials")
    kwargs = {"token": "t"} if how == "token" else {"metadata": True} if how == "metadata" else {}
    YdbStore(endpoint="grpcs://ydb.example:2135", database="/ru-central1/x/y", **kwargs)
    kind = {"token": "AccessTokenCredentials", "anonymous": "AnonymousCredentials", "metadata": "str"}[how]
    assert type(made["credentials"]).__name__ == kind and made["database"] == "/ru-central1/x/y"
