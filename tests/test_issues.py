from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from vendor_support import delivery
from vendor_support.app import create_app
from vendor_support.channels import DeliveryError, render
from vendor_support.config import Settings
from vendor_support.routing import Routes
from vendor_support.store import MemoryStore, now

GW = {"X-Gateway-Token": "gw", "X-Tenant-ID": "t1", "X-User-ID": "u1"}
ADMIN = {"Authorization": "Bearer adm"}
ROUTES = Routes.model_validate({
    "vendors": [
        {"id": "1yes", "default": True, "items": ["1yes-executor"], "channels": ["tg"]},
        {"id": "acme", "items": ["acme-wms"], "channels": ["acme-mail", "tg"]},
    ],
    "channels": [
        {"id": "tg", "gateway": "https://gw.example/messenger", "params": {"channel": "telegram"}},
        {"id": "acme-mail", "gateway": "https://gw.example/mail", "path": "/send"},
    ],
})
ISSUE = {"kind": "error", "title": "Форма не показана", "text": "Сервер получил decline", "log": "trace…"}


class FakeSender:
    def __init__(self, fail: DeliveryError | None = None) -> None:
        self.sent: list[tuple[str, str]] = []
        self.fail = fail

    async def send(self, route, issue) -> str:
        if self.fail:
            raise self.fail
        self.sent.append((route.id, issue.id))
        return f"msg-{len(self.sent)}"


@pytest.fixture
def env():
    store, sender = MemoryStore(), FakeSender()
    app = create_app(Settings(gateway_token="gw", admin_token="adm", store="memory"),
                     store=store, routes=ROUTES, sender=sender, run_worker=False)
    with TestClient(app) as client:
        yield client, store, sender


def test_report_returns_bb_compatible_envelope(env):
    client, store, _ = env
    for path in ("/v1/issues", "/api/v1/catalog/issues"):
        response = client.post(path, json=ISSUE, headers=GW)
        assert response.status_code == 201
        data = response.json()["data"]
        assert data["id"].startswith("ri-") and len(data["id"]) == 13
        assert data["status"] == "new"
    assert len(store.issues) == 2


def test_legacy_gateway_header_accepted(env):
    client, _, _ = env
    headers = {**GW, "X-Config-Repos-Token": "gw"}
    del headers["X-Gateway-Token"]
    assert client.post("/v1/issues", json=ISSUE, headers=headers).status_code == 201


@pytest.mark.parametrize("headers,code", [
    ({}, 401),
    ({**GW, "X-Gateway-Token": "wrong"}, 401),
    ({"X-Gateway-Token": "gw", "X-Tenant-ID": "t1"}, 401),
])
def test_report_requires_gateway(env, headers, code):
    client, _, _ = env
    assert client.post("/v1/issues", json=ISSUE, headers=headers).status_code == code


def test_validation_limits(env):
    client, _, _ = env
    assert client.post("/v1/issues", json={**ISSUE, "kind": "bug"}, headers=GW).status_code == 422
    assert client.post("/v1/issues", json={**ISSUE, "title": "x" * 201}, headers=GW).status_code == 422
    bad_context = {f"k{i}": "v" for i in range(21)}
    assert client.post("/v1/issues", json={**ISSUE, "context": bad_context}, headers=GW).status_code == 422


def test_routing_by_item(env):
    client, store, _ = env
    a = client.post("/v1/issues", json={**ISSUE, "item": "acme-wms"}, headers=GW).json()["data"]["id"]
    b = client.post("/v1/issues", json={**ISSUE, "item": "unknown"}, headers=GW).json()["data"]["id"]
    assert store.issues[a].vendor == "acme"
    assert [d.channel for d in store.issues[a].deliveries] == ["acme-mail", "tg"]
    assert store.issues[b].vendor == "1yes"


def test_idempotency(env):
    client, store, _ = env
    headers = {**GW, "Idempotency-Key": "k1"}
    first = client.post("/v1/issues", json=ISSUE, headers=headers)
    second = client.post("/v1/issues", json=ISSUE, headers=headers)
    assert first.status_code == 201 and second.status_code == 200
    assert first.json()["data"]["id"] == second.json()["data"]["id"]
    assert len(store.issues) == 1


def test_admin_list_and_status(env):
    client, _, _ = env
    issue_id = client.post("/v1/issues", json=ISSUE, headers=GW).json()["data"]["id"]
    assert client.get("/v1/admin/issues").status_code == 401
    items = client.get("/v1/admin/issues", headers=ADMIN).json()["items"]
    assert [i["id"] for i in items] == [issue_id]
    assert "idempotency_key" not in items[0]
    changed = client.patch(f"/v1/admin/issues/{issue_id}", json={"status": "done"}, headers=ADMIN).json()
    assert changed["status"] == "done"
    assert client.get("/v1/admin/issues?status=new", headers=ADMIN).json()["items"] == []
    assert client.patch("/v1/admin/issues/ri-0000000000", json={"status": "seen"}, headers=ADMIN).status_code == 404


async def test_delivery_sends_and_marks(env):
    client, store, sender = env
    issue_id = client.post("/v1/issues", json={**ISSUE, "item": "acme-wms"}, headers=GW).json()["data"]["id"]
    assert await delivery.run_once(store, ROUTES, sender, max_attempts=3) == 1
    states = [(d.channel, d.state, d.ref) for d in store.issues[issue_id].deliveries]
    assert states == [("acme-mail", "sent", "msg-1"), ("tg", "sent", "msg-2")]
    assert await delivery.run_once(store, ROUTES, sender, max_attempts=3) == 0


async def test_delivery_retries_then_fails(env):
    client, store, _ = env
    issue_id = client.post("/v1/issues", json=ISSUE, headers=GW).json()["data"]["id"]
    sender = FakeSender(fail=DeliveryError("503"))
    for _ in range(2):
        await delivery.run_once(store, ROUTES, sender, max_attempts=2)
        d = store.issues[issue_id].deliveries[0]
        d.next_at = now() - timedelta(seconds=1)  # skip backoff
    d = store.issues[issue_id].deliveries[0]
    assert (d.state, d.attempts, d.error) == ("failed", 2, "503")
    assert store.issues[issue_id].status == "new"  # the issue itself is never lost


async def test_policy_refusal_is_not_retried(env):
    client, store, _ = env
    issue_id = client.post("/v1/issues", json=ISSUE, headers=GW).json()["data"]["id"]
    await delivery.run_once(store, ROUTES, FakeSender(fail=DeliveryError("403 policy", retry=False)), max_attempts=5)
    d = store.issues[issue_id].deliveries[0]
    assert (d.state, d.attempts) == ("failed", 1)


def test_render_never_includes_log():
    from vendor_support.models import Issue

    issue = Issue(**ISSUE, id="ri-0123456789", vendor="1yes", tenant_id="t1", user_id="u1", created_at=now())
    text = render(ROUTES.channel("tg"), issue)
    assert "trace" not in text and "ri-0123456789" in text and "Сервер получил decline" in text


def test_routes_validation():
    with pytest.raises(ValueError):
        Routes.model_validate({"vendors": [{"id": "a", "channels": ["missing"]}]})
    with pytest.raises(ValueError):
        Routes.model_validate({"vendors": [{"id": "a", "default": True}, {"id": "b", "default": True}]})


def test_cloud_caller_and_build_label():
    store = MemoryStore()
    app = create_app(Settings(store="memory", cloud_callers="1yes", cloud_admins="1yes", build="b7"),
                     store=store, routes=ROUTES, sender=FakeSender(), run_worker=False)
    with TestClient(app) as client:
        cloud = {"X-OAF-Caller": "1yes", "X-Tenant-ID": "t1", "X-User-ID": "u1"}
        r = client.post("/api/v1/catalog/issues", json=ISSUE, headers=cloud)
        assert r.status_code == 201 and r.headers["X-Build"] == "b7"
        assert client.post("/v1/issues", json=ISSUE, headers={**cloud, "X-OAF-Caller": "other"}).status_code == 503
        assert client.post("/v1/issues", json=ISSUE, headers={"X-OAF-Caller": "1yes"}).status_code == 401
        assert client.get("/v1/admin/issues", headers={"X-OAF-Caller": "1yes"}).status_code == 200
        assert client.get("/v1/admin/issues", headers={"X-OAF-Caller": "acme"}).status_code == 401
        assert client.get("/health", headers={"X-Build": "old"}).status_code == 409
        assert client.get("/health", headers={"X-Build": "b7"}).status_code == 200


def test_notify_channel_from_manifest(monkeypatch):
    from vendor_support.routing import load_routes

    monkeypatch.setenv("VS_NOTIFY_GATEWAY", "https://cloud.example/cloud/v1/call/1yes/telegram-gateway")
    monkeypatch.setenv("VS_NOTIFY_TARGET", "support")
    monkeypatch.setenv("VS_VENDOR_ID", "1yes")
    r = load_routes("nope.yaml")
    assert r.vendor_for(None).id == "1yes" and r.vendor_for(None).channels == ["notify"]
    ch = r.channel("notify")
    assert ch.auth == "oaf" and ch.params == {"channel": "telegram", "target": "support"} and ch.path == "/messages"


def test_deliver_older_issue_after_channel_appears():
    from vendor_support.routing import ChannelRoute, Routes, VendorRoute

    class Sink:
        def __init__(self):
            self.sent = []

        async def send(self, route, issue):
            self.sent.append((route.id, issue.id))
            return "m1"

    sink = Sink()
    routes = Routes(vendors=[VendorRoute(id="1yes", default=True, channels=["notify"])],
                    channels=[ChannelRoute(id="notify", gateway="https://gw.example")])
    store = MemoryStore()
    app = create_app(Settings(store="memory", cloud_callers="1yes", cloud_admins="1yes"), store=store,
                     routes=routes, sender=sink, run_worker=False)
    admin = {"X-OAF-Caller": "1yes"}
    with TestClient(app) as c:
        r = c.post("/v1/issues", json={"kind": "error", "title": "t", "text": "x"},
                   headers={"X-OAF-Caller": "1yes", "X-Tenant-ID": "t", "X-User-ID": "u"})
        iid = r.json()["data"]["id"]
        store.issues[iid].deliveries = []          # пришло до подключения канала
        d = c.post(f"/v1/admin/issues/{iid}/deliver", headers=admin).json()["deliveries"]
        assert [(x["channel"], x["state"]) for x in d] == [("notify", "sent")]
        again = c.post(f"/v1/admin/issues/{iid}/deliver", headers=admin).json()["deliveries"]
        assert len(again) == 1 and sink.sent.count(("notify", iid)) <= 2
        assert c.post("/v1/admin/issues/ri-0000000000/deliver", headers=admin).status_code == 404
