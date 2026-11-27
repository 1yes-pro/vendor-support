"""Режим организации: служба – основное приложение облака 1Yes своей организации (решение «Служба поддержки»)."""
from __future__ import annotations

import json

import httpx
from fastapi.testclient import TestClient
from test_products import DESKTOP, GOOD

from vendor_support.app import create_app
from vendor_support.config import Settings
from vendor_support.store import MemoryStore

STAFF = {"X-User-Email": "Lead@Acme.ru", "X-Caller": "agent"}
PUBLIC = {"X-OAF-Public": "1"}


def make(monkeypatch, operators: str = ""):
    monkeypatch.setenv("BASE_PATH", "/g/acme/support")
    monkeypatch.setenv("PUBLIC_URL", "https://cloud.test/g/acme/support/")
    monkeypatch.setenv("OAF_CLOUD_URL", "http://cloud.internal")
    store = MemoryStore()
    app = create_app(Settings(store="memory", org=True, operators=operators), store=store, run_worker=False)
    return app, store


def test_org_mode_vendor_and_public_url_from_cloud(monkeypatch):
    app, _ = make(monkeypatch)
    with TestClient(app) as c:
        assert c.put("/v1/admin/products/1yes-desktop", json=DESKTOP, headers=STAFF).status_code == 200
        p = c.get("/v1/products/1yes-desktop").json()
        assert "https://cloud.test/g/acme/support" in json.dumps(p, ensure_ascii=False)


def test_staff_operate_public_does_not(monkeypatch):
    app, _ = make(monkeypatch)
    with TestClient(app) as c:
        # открытый путь: заголовки сотрудника не действуют – облако их и так срезает
        assert c.put("/v1/admin/products/x", json=DESKTOP, headers={**STAFF, **PUBLIC}).status_code == 401
        assert c.get("/v1/tracker/issues", headers={**STAFF, **PUBLIC}).status_code == 401
        assert c.get("/v1/tracker/issues").status_code == 401
        assert c.get("/v1/tracker/issues", headers=STAFF).status_code == 200
        # пульт в фоне (веб-приложение организации без сотрудника) – только чтение
        desk = {"X-Caller": "web:acme/desk"}
        assert c.get("/v1/tracker/issues", headers=desk).status_code == 200
        assert c.post("/v1/tracker/issues/ri-000000/status", json={"status": "triaged"}, headers=desk
                      ).status_code == 401


def test_operators_list_narrows(monkeypatch):
    app, _ = make(monkeypatch, operators="sup@acme.ru")
    with TestClient(app) as c:
        assert c.get("/v1/tracker/issues", headers=STAFF).status_code == 401
        assert c.get("/v1/tracker/issues", headers={"X-User-Email": "sup@acme.ru"}).status_code == 200


def test_issue_from_staff_and_web_and_event_to_cloud(monkeypatch):
    app, store = make(monkeypatch)
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append({"url": str(request.url), "body": json.loads(request.content)})
        return httpx.Response(200, json={"ok": True})

    with TestClient(app) as c:
        app.state.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        c.put("/v1/admin/products/1yes-desktop", json=DESKTOP, headers=STAFF)
        r = c.post("/v1/issues", json=GOOD, headers=STAFF)
        assert r.status_code == 201, r.text
        iid = r.json()["data"]["id"]
        issue = store.issues[iid]
        assert issue.vendor == "acme" and issue.reporter_email == "lead@acme.ru" and issue.way_in == "org"
        # клиент вне организации – веб-форма открытого пути
        form = "kind=error&title=Не+работает&text=после+обновления&product=1yes-desktop&field_os=macos" \
               "&field_expected=работает&email=client@ext.ru"
        form_type = {"Content-Type": "application/x-www-form-urlencoded"}
        r = c.post("/v1/issues/web", content=form, headers={**PUBLIC, **form_type})
        assert r.status_code == 201, r.text
        listed = c.get("/v1/tracker/issues", headers=STAFF).json()["items"]
        assert len(listed) == 2
        assert {store.issues[i["id"]].vendor for i in listed} == {"acme"}
    assert [e["url"] for e in sent] == ["http://cloud.internal/cloud/v1/app-events"] * 2
    assert sent[0]["body"]["type"] == "issue.created" and sent[0]["body"]["data"]["id"] == iid
    assert "text" not in sent[0]["body"]["data"] and "reporter_email" not in sent[0]["body"]["data"]


def test_event_retried_until_cloud_answers(monkeypatch):
    """Облако обновляется (503, обрыв) – трекер повторяет с тем же id; отказ по сути (4xx) – не повторяет."""
    app, store = make(monkeypatch)
    answers = [503, "drop", 200]
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        a = answers.pop(0) if answers else 200
        if a == "drop":
            raise httpx.ConnectError("облако обновляется")
        return httpx.Response(a, json={})

    with TestClient(app) as c:
        app.state.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        app.state.event_delays = (0, 0, 0)
        c.put("/v1/admin/products/1yes-desktop", json=DESKTOP, headers=STAFF)
        iid = c.post("/v1/issues", json=GOOD, headers=STAFF).json()["data"]["id"]
        for _ in range(100):
            if len(sent) >= 3:
                break
            c.get("/health")
        assert len(sent) == 3 and {e["id"] for e in sent} == {f"issue.created:{iid}"}, sent
        answers[:] = [422]
        c.post("/v1/issues", json=GOOD, headers=STAFF)
        for _ in range(20):
            c.get("/health")
        assert len(sent) == 4, sent
