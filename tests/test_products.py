from __future__ import annotations

from fastapi.testclient import TestClient

from vendor_support.app import create_app
from vendor_support.config import Settings
from vendor_support.identity import Reporter
from vendor_support.models import Product
from vendor_support.store import MemoryStore

ADMIN = {"X-OAF-Caller": "1yes"}
CLOUD = {"X-OAF-Caller": "1yes", "X-Tenant-ID": "t1", "X-User-ID": "u1"}
DESKTOP = {
    "name": "1yes-desktop", "kind": "client", "title": "Приложение 1Yes",
    "description": "Приложение 1Yes на Mac и Windows", "components": ["provider-claude-code", "provider-codex"],
    "accepts": ["proof", "key", "web"],
    "links": [{"label": "Документация", "url": "https://docs.1yes.pro/desktop"}],
    "notice": "Claude Code не показывает формы MCP (elicitation) – исправление в работе.",
    "fields": [
        {"name": "os", "label": "ОС", "type": "enum", "options": ["macos", "windows", "linux"], "required": True,
         "auto": "client.os"},
        {"name": "thread_id", "label": "Тред", "auto": "thread.id"},
        {"name": "expected", "label": "Что ждали", "type": "text", "required": True},
    ],
}
GOOD = {"kind": "error", "title": "Форма MCP не показана", "text": "decline без пользователя",
        "product": {"name": "1yes-desktop", "version": "0.48.6852", "component": "provider-claude-code"},
        "fields": {"os": "macos", "expected": "карточка формы в треде", "thread_id": "thr_x"}}


class OkVerifier:
    async def verify(self, proof: str) -> Reporter:
        return Reporter(email="anna@acme.ru", user_id="u-42")


def make():
    store = MemoryStore()
    app = create_app(Settings(store="memory", vendor_id="1yes", cloud_callers="1yes", cloud_admins="1yes",
                              public_url="https://cloud.1yes.pro/apps/1yes/vendor-support/"),
                     store=store, run_worker=False, verifier=OkVerifier())
    return app, store


def test_vendor_publishes_forms_and_clients_read_them():
    app, _ = make()
    with TestClient(app) as c:
        assert c.put("/v1/admin/products/1yes-desktop", json=DESKTOP).status_code == 401   # не оператор
        r = c.put("/v1/admin/products/1yes-desktop", json=DESKTOP, headers=ADMIN)
        assert r.status_code == 200 and r.json()["updated_at"]
        assert c.put("/v1/admin/products/other", json=DESKTOP, headers=ADMIN).status_code == 422
        listed = c.get("/v1/products").json()   # публично, без входа
        assert listed["vendor"] == "1yes" and listed["products"][0]["fields"][0]["auto"] == "client.os"
        one = c.get("/v1/products/1yes-desktop").json()
        assert one["components"][0] == "provider-claude-code" and one["notice"].startswith("Claude Code")
        assert one["support"] == {"page": "https://cloud.1yes.pro/apps/1yes/vendor-support/p/1yes-desktop",
                                  "issues": "https://cloud.1yes.pro/apps/1yes/vendor-support/v1/issues",
                                  "form": "https://cloud.1yes.pro/apps/1yes/vendor-support/v1/products/1yes-desktop",
                                  "anonymous": True,
                                  "agents": "https://cloud.1yes.pro/apps/1yes/vendor-support/p/1yes-desktop/llms.txt",
                                  "releases": "https://cloud.1yes.pro/apps/1yes/vendor-support/p/1yes-desktop/releases.md"}
        assert c.get("/v1/products/nope").status_code == 404


def test_issue_is_checked_against_the_current_form():
    app, store = make()
    with TestClient(app) as c:
        c.put("/v1/admin/products/1yes-desktop", json=DESKTOP, headers=ADMIN)
        r = c.post("/v1/issues", json=GOOD, headers=CLOUD)
        assert r.status_code == 201, r.text
        issue = store.issues[r.json()["data"]["id"]]
        assert issue.product.component == "provider-claude-code" and issue.fields["os"] == "macos"
        assert issue.way_in == "cloud" and issue.status == "new"

        bad = {**GOOD, "fields": {"os": "beos", "extra": "x"}, "product": {"name": "1yes-desktop", "component": "x"}}
        r = c.post("/v1/issues", json=bad, headers=CLOUD)
        problems = r.json()["detail"]["problems"]
        assert r.status_code == 422 and any("expected" in p for p in problems) and any("extra" in p for p in problems)
        assert any(p.startswith("fields.os") for p in problems) and any(p.startswith("component") for p in problems)
        r = c.post("/v1/issues", json={**GOOD, "product": {"name": "nope"}}, headers=CLOUD)
        assert r.status_code == 422 and r.json()["detail"]["products"] == ["1yes-desktop"]

        # вендор поменял форму – действует сразу
        c.put("/v1/admin/products/1yes-desktop", json={**DESKTOP, "fields": DESKTOP["fields"] + [
            {"name": "provider_log", "label": "Лог провайдера", "type": "text", "required": True}]}, headers=ADMIN)
        assert c.post("/v1/issues", json=GOOD, headers=CLOUD).status_code == 422
        # без продукта – по-прежнему принимается (старые клиенты)
        assert c.post("/v1/issues", json={"kind": "other", "title": "t", "text": "x"}, headers=CLOUD).status_code == 201


def test_product_reports_about_itself_with_its_key():
    app, store = make()
    with TestClient(app) as c:
        c.put("/v1/admin/products/1yes-desktop", json=DESKTOP, headers=ADMIN)
        k = c.post("/v1/admin/products/1yes-desktop/keys?label=mac-build-farm", headers=ADMIN).json()
        assert k["key"].startswith("vsk_") and not any(k["key"] in str(v) for v in store.product_keys.values())
        body = {**GOOD, "product": {"name": "1yes-desktop", "version": "0.48.6852"}}
        r = c.post("/v1/issues", json=body, headers={"X-OAF-Public": "1", "X-Product-Key": k["key"]})
        assert r.status_code == 201
        issue = store.issues[r.json()["data"]["id"]]
        assert (issue.way_in, issue.tenant_id, issue.user_id) == ("key", "key:1yes-desktop", "mac-build-farm")
        other = {**GOOD, "product": {"name": "1yes-executor"}}
        assert c.post("/v1/issues", json=other, headers={"X-Product-Key": k["key"]}).status_code == 403
        assert c.post("/v1/issues", json=GOOD, headers={"X-Product-Key": "vsk_wrong"}).status_code == 401
        keys = c.get("/v1/admin/products/1yes-desktop/keys", headers=ADMIN).json()["keys"]
        assert keys[0]["label"] == "mac-build-farm" and "key" not in keys[0]
        assert c.delete(f"/v1/admin/products/1yes-desktop/keys/{k['id']}", headers=ADMIN).status_code == 200
        assert c.post("/v1/issues", json=body, headers={"X-Product-Key": k["key"]}).status_code == 401


def test_web_form_for_people_outside_the_ecosystem():
    app, store = make()
    with TestClient(app) as c:
        c.put("/v1/admin/products/1yes-desktop", json=DESKTOP, headers=ADMIN)
        home = c.get("/")
        assert home.status_code == 200 and 'href="p/1yes-desktop"' in home.text
        page = c.get("/p/1yes-desktop")
        assert "Сейчас известно" in page.text and "elicitation" in page.text and "docs.1yes.pro/desktop" in page.text
        assert "есть объявление" in home.text
        assert 'name="field_os"' in page.text and "<option value=\"macos\">" in page.text and "required" in page.text
        pre = c.get("/p/1yes-desktop?v=0.48.6852&os=darwin&field_thread_id=thr_1").text
        assert 'value="0.48.6852"' in pre and '<option value="macos" selected>' in pre and 'value="thr_1"' in pre
        assert "<script" not in c.get('/p/1yes-desktop?v="><script>x</script>').text   # подстановка экранируется
        form = {"product": "1yes-desktop", "kind": "error", "title": "Не открывается", "text": "белый экран",
                "version": "0.48.6852", "component": "provider-codex", "field_os": "windows",
                "field_expected": "открывается", "email": "ivan@example.com", "reply_ok": "on"}
        r = c.post("/v1/issues/web", data=form, headers={"X-OAF-Public": "1"})
        assert r.status_code == 201 and "ri-" in r.text
        issue = next(i for i in store.issues.values() if i.way_in == "web")
        assert (issue.status, issue.reporter_email, issue.reply_ok, issue.deliveries) == (
            "unverified", "ivan@example.com", True, [])
        r = c.post("/v1/issues/web", data={**form, "field_os": "beos"})
        assert r.status_code == 422 and "fields.os" in r.text
        c.put("/v1/admin/products/1yes-desktop", json={**DESKTOP, "accepts": ["proof", "key"]}, headers=ADMIN)
        assert c.get("/p/1yes-desktop").status_code == 404
        assert c.post("/v1/issues/web", data=form).status_code == 403
        listed = c.get("/v1/admin/issues?status=unverified", headers=ADMIN).json()["items"]
        assert [i["way_in"] for i in listed] == ["web"]


def test_proof_way_in_is_recorded():
    app, store = make()
    with TestClient(app) as c:
        c.put("/v1/admin/products/1yes-desktop", json=DESKTOP, headers=ADMIN)
        r = c.post("/v1/issues", json=GOOD, headers={"X-OAF-Public": "1", "X-Identity-Proof": "bbid1.x.y"})
        issue = store.issues[r.json()["data"]["id"]]
        assert (issue.way_in, issue.reporter_email) == ("proof", "anna@acme.ru")


def test_product_model_names():
    assert Product(name="1yes-desktop", kind="client", title="x").accepts == ["proof", "key", "web"]


def test_agent_without_account_reports_unverified():
    app, store = make()
    with TestClient(app) as c:
        c.put("/v1/admin/products/1yes-desktop", json=DESKTOP, headers=ADMIN)
        guide = c.get("/llms.txt")
        assert guide.status_code == 200
        assert "X-Identity-Proof" in guide.text
        assert c.get("/v1/products/1yes-desktop").json()["support"]["anonymous"] is True
        assert 'href="1yes-desktop/llms.txt"' in c.get("/p/1yes-desktop").text
        assert "p/1yes-desktop/llms.txt" in guide.text
        own = c.get("/p/1yes-desktop/llms.txt")
        assert own.status_code == 200 and own.headers["content-type"].startswith("text/plain")
        for part in ("# Поддержка: Приложение 1Yes", "`os` – ОС (обязательное", "macos | windows | linux",
                     "заполните сами – ОС клиента", "`provider-claude-code`", "elicitation", "docs.1yes.pro/desktop",
                     '"name": "1yes-desktop"', "без заголовков: обращение примут неподтверждённым"):
            assert part in own.text, part
        assert c.get("/p/nope/llms.txt").status_code == 404
        body = {**GOOD, "contact_email": "bot-owner@example.com", "reply_ok": True}
        r = c.post("/v1/issues", json=body, headers={"X-OAF-Public": "1", "Idempotency-Key": "k1"})
        assert r.status_code == 201 and r.json()["data"]["status"] == "unverified" and "note" in r.json()["data"]
        issue = store.issues[r.json()["data"]["id"]]
        assert (issue.way_in, issue.tenant_id, issue.reporter_email, issue.deliveries) == (
            "anonymous", "anonymous", "bot-owner@example.com", [])
        again = c.post("/v1/issues", json=body, headers={"X-OAF-Public": "1", "Idempotency-Key": "k1"})
        assert again.status_code == 200 and again.json()["data"]["id"] == issue.id
        bad = c.post("/v1/issues", json={**GOOD, "fields": {"os": "beos"}}, headers={"X-OAF-Public": "1"})
        assert bad.status_code == 422 and "problems" in bad.text
        no_product = {k: v for k, v in GOOD.items() if k not in ("product", "fields")}
        assert c.post("/v1/issues", json=no_product, headers={"X-OAF-Public": "1"}).status_code == 422
        r = c.post("/v1/issues", json={**GOOD, "contact_email": "spoof@example.com"},
                   headers={"X-OAF-Public": "1", "X-Identity-Proof": "bbid1.x.y"})
        assert store.issues[r.json()["data"]["id"]].reporter_email == "anna@acme.ru"   # почта – из подтверждения
        c.put("/v1/admin/products/1yes-desktop", json={**DESKTOP, "accepts": ["proof", "key"]}, headers=ADMIN)
        assert c.post("/v1/issues", json=GOOD, headers={"X-OAF-Public": "1"}).status_code == 403


def test_tracker_guide_for_vendor_agents():
    app, _ = make()
    with TestClient(app) as c:
        md = c.get("/docs/tracker.md")
        assert md.status_code == 200 and md.headers["content-type"].startswith("text/markdown")
        assert "# Как разбирать заявки поддержки 1yes" in md.text and "/apps/1yes/vendor-support/mcp" in md.text
        assert "{vendor}" not in md.text and "{base}" not in md.text
        html = c.get("/docs/tracker")
        assert html.status_code == 200 and "<table>" in html.text and "<h2>4. Статусы</h2>" in html.text
        assert "<h2>3. Серьёзность и сроки</h2>" in html.text
        assert "<h2>11. Инциденты: разбор после сбоя</h2>" in html.text
        assert "<code>mark_duplicate</code>" in html.text and "<b>сначала покажи текст" in html.text
        assert 'href="docs/tracker"' in c.get("/").text


def test_releases_for_people_and_agents():
    app, _ = make()
    releases = [{"version": "0.48.6861", "date": "2026-11-25", "title": "Формы MCP в Claude Code",
                 "notes": "- Формы подтверждения от MCP-серверов показываются в треде\n"
                          "- Обращения в поддержку из приложения"},
                {"version": "0.48.6852", "date": "2026-11-23", "notes": "- Сообщения по любому адресу"}]
    with TestClient(app) as c:
        assert c.get("/p/1yes-desktop/releases.md").status_code == 404
        c.put("/v1/admin/products/1yes-desktop", json=DESKTOP, headers=ADMIN)
        assert "Что нового" not in c.get("/p/1yes-desktop/llms.txt").text
        assert "Выпусков пока нет" in c.get("/p/1yes-desktop/releases.md").text
        c.put("/v1/admin/products/1yes-desktop", json={**DESKTOP, "releases": releases}, headers=ADMIN)
        llms = c.get("/p/1yes-desktop/llms.txt").text
        assert "## Что нового" in llms and "### 0.48.6861 (2026-11-25) – Формы MCP в Claude Code" in llms
        assert "0.48.6852" not in llms and "p/1yes-desktop/releases.md" in llms
        md = c.get("/p/1yes-desktop/releases.md")
        assert md.headers["content-type"].startswith("text/markdown")
        assert md.text.index("## 0.48.6861") < md.text.index("## 0.48.6852")
        page = c.get("/p/1yes-desktop").text
        assert "<h2>Что нового</h2>" in page and "<li>Формы подтверждения" in page and "1yes-desktop/releases" in page
        full = c.get("/p/1yes-desktop/releases").text
        assert "<h2>0.48.6852 (2026-11-23)</h2>" in full
        assert c.get("/v1/products/1yes-desktop").json()["releases"][0]["version"] == "0.48.6861"
        bad = {**DESKTOP, "releases": [{"version": "1", "date": "вчера"}]}
        assert c.put("/v1/admin/products/1yes-desktop", json=bad, headers=ADMIN).status_code == 422
