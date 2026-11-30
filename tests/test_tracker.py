from __future__ import annotations

from fastapi.testclient import TestClient
from test_products import ADMIN, DESKTOP, GOOD, make

PUBLIC = {"X-OAF-Public": "1"}


def setup(c: TestClient) -> tuple[dict, list[str]]:
    c.put("/v1/admin/products/1yes-desktop", json=DESKTOP, headers=ADMIN)
    token = c.post("/v1/admin/tracker/tokens?label=агент разбора", headers=ADMIN).json()
    auth = {**PUBLIC, "X-Tracker-Token": token["key"]}
    ids = [c.post("/v1/issues", json={**GOOD, "title": f"сбой {n}", "log": "trace"},
                  headers={**PUBLIC, "X-Identity-Proof": "bbid1.x.y"}).json()["data"]["id"] for n in range(3)]
    return auth, ids


def test_tracker_needs_its_token_and_hides_other_vendors():
    app, store = make()
    with TestClient(app) as c:
        auth, ids = setup(c)
        assert c.get("/v1/tracker/issues", headers=PUBLIC).status_code == 401
        assert c.get("/v1/tracker/issues", headers={**PUBLIC, "X-Tracker-Token": "nope"}).status_code == 401
        # токен трекера не годится как ключ продукта
        assert c.post("/v1/issues", json=GOOD, headers={**PUBLIC, "X-Product-Key": auth["X-Tracker-Token"]}
                      ).status_code == 401
        # вендор сам – подписанным вызовом облака
        assert c.get("/v1/tracker/issues", headers=ADMIN).status_code == 200
        assert c.get("/v1/tracker/issues", headers={**ADMIN, **PUBLIC}).status_code == 401
        store.issues[ids[0]].vendor = "acme"
        assert c.get(f"/v1/tracker/issues/{ids[0]}", headers=auth).status_code == 404
        listed = c.get("/v1/tracker/issues", headers=auth).json()["items"]
        assert ids[0] not in [i["id"] for i in listed] and len(listed) == 2
        assert "log" not in listed[0] and "reporter_email" not in listed[0] and "user_id" not in listed[0]
        tid = c.get("/v1/admin/tracker/tokens", headers=ADMIN).json()["tokens"][0]["id"]
        assert c.delete(f"/v1/admin/tracker/tokens/{tid}", headers=ADMIN).status_code == 200
        assert c.get("/v1/tracker/issues", headers=auth).status_code == 401


def test_work_on_an_issue():
    app, _ = make()
    with TestClient(app) as c:
        auth, ids = setup(c)
        one, two, three = ids
        card = c.get(f"/v1/tracker/issues/{one}", headers=auth).json()
        assert "log" not in card and card["log_size"] == 5 and card["reporter_email"] == "anna@acme.ru"
        assert c.get(f"/v1/tracker/issues/{one}?includeLog=true", headers=auth).json()["log"] == "trace"
        k = {**auth, "Idempotency-Key": "k1"}
        first = c.post(f"/v1/tracker/issues/{one}/comments", json={"text": "смотрю"}, headers=k).json()
        again = c.post(f"/v1/tracker/issues/{one}/comments", json={"text": "смотрю"}, headers=k).json()
        assert again["id"] == first["id"]
        r = c.post(f"/v1/tracker/issues/{one}/status", json={"status": "triaged", "note": "воспроизвёл"}, headers=auth)
        assert r.json()["status"] == "triaged" and r.json()["comments"][-1]["text"] == "new → triaged: воспроизвёл"
        assert r.json()["comments"][-1]["author"] == "агент разбора"
        r = c.post(f"/v1/tracker/issues/{one}/status", json={"status": "new"}, headers=auth)
        assert r.status_code == 409 and "in_progress" in r.json()["detail"]
        assert c.post(f"/v1/tracker/issues/{one}/assignee", json={"assignee": "nikita"}, headers=auth
                      ).json()["assignee"] == "nikita"
        assert [i["id"] for i in c.get("/v1/tracker/issues?assignee=nikita", headers=auth).json()["items"]] == [one]
        c.post(f"/v1/tracker/issues/{two}/duplicate", json={"of": one}, headers=auth)
        d = c.post(f"/v1/tracker/issues/{three}/duplicate", json={"of": two}, headers=auth).json()
        assert (d["status"], d["duplicate_of"]) == ("duplicate", one)   # дубль дубля – к основной
        assert c.get(f"/v1/tracker/issues/{one}", headers=auth).json()["reporters_count"] == 3
        assert c.post(f"/v1/tracker/issues/{one}/duplicate", json={"of": three}, headers=auth).status_code == 409
        assert c.get("/v1/tracker/issues?status=duplicate", headers=auth).json()["items"].__len__() == 2


def test_mcp_for_vendor_agents():
    app, _ = make()
    with TestClient(app) as c:
        auth, ids = setup(c)
        rpc = lambda method, params=None, rid=1: c.post(  # noqa: E731
            "/mcp", json={"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}, headers=auth)
        init = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                  "clientInfo": {"name": "t", "version": "1"}}).json()["result"]
        assert init["protocolVersion"] == "2025-06-18" and "tools" in init["capabilities"]
        assert c.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                      headers=auth).status_code == 202
        names = [t["name"] for t in rpc("tools/list").json()["result"]["tools"]]
        assert names == ["list_issues", "get_issue", "comment", "set_status", "assign", "update_issue", "stats",
                         "mark_duplicate", "ask_reporter", "reply_to_reporter", "attach_reply_file",
                         "get_assignment_rules", "resolve_assignees", "set_assignment_rules"]
        listed = rpc("tools/call", {"name": "list_issues", "arguments": {}}).json()["result"]
        assert len(listed["structuredContent"]["items"]) == 3 and not listed.get("isError")
        bad = rpc("tools/call", {"name": "set_status", "arguments": {"issue_id": ids[0], "status": "resolved2"}})
        assert bad.json()["result"]["isError"] is True
        moved = rpc("tools/call", {"name": "set_status", "arguments": {"issue_id": ids[0], "status": "in_progress"}})
        assert moved.json()["result"]["structuredContent"]["status"] == "in_progress"
        assert rpc("nope").json()["error"]["code"] == -32601
        assert c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=PUBLIC
                      ).status_code == 401


def test_attachments_go_with_the_issue_and_expire():
    import asyncio
    from datetime import timedelta

    from test_products import OkVerifier

    from vendor_support import files as vfiles
    from vendor_support.app import create_app, drop_stale_files
    from vendor_support.config import Settings
    from vendor_support.store import MemoryStore, now

    store, fs = MemoryStore(), vfiles.MemoryFiles()
    app = create_app(Settings(store="memory", vendor_id="1yes", cloud_callers="1yes", cloud_admins="1yes"),
                     store=store, run_worker=False, verifier=OkVerifier(), files=fs)
    with TestClient(app) as c:
        auth, _ = setup(c)
        proof = {**PUBLIC, "X-Identity-Proof": "bbid1.x.y"}
        assert c.post("/v1/attachments", json={"name": "big.zip", "size": 26 * 2**20}, headers=proof).status_code == 422
        r = c.post("/v1/attachments", json={"name": "trace.log", "size": 1200}, headers=proof)
        assert r.status_code == 201, r.text
        aid, upload = r.json()["data"]["attachment"], r.json()["data"]["upload"]
        assert upload["method"] == "PUT" and aid in upload["url"]
        body = {**GOOD, "attachments": [aid]}
        r = c.post("/v1/issues", json=body, headers=proof)
        assert r.status_code == 422 and "не загружен" in r.text
        fs.uploaded[aid] = 1180
        # чужой (аноним) приложить не может
        assert c.post("/v1/issues", json=body, headers=PUBLIC).status_code == 422
        r = c.post("/v1/issues", json=body, headers=proof)
        assert r.status_code == 201, r.text
        issue_id = r.json()["data"]["id"]
        assert store.issues[issue_id].files[0].model_dump() == {"id": aid, "name": "trace.log", "size": 1180}
        again = c.post("/v1/issues", json=body, headers=proof)
        assert again.status_code == 422 and "уже приложено" in again.text
        card = c.get(f"/v1/tracker/issues/{issue_id}", headers=auth).json()
        assert card["files"][0]["download"]["url"] == f"memory://download/{aid}"
        assert "contact_email" not in card and "attachments" not in card
        # не приложенное – сутки, приложенное – 30 дней
        lone = c.post("/v1/attachments", json={"name": "x.png", "size": 10}, headers=proof).json()["data"]["attachment"]
        store.files[lone].created_at = now() - timedelta(days=2)
        assert asyncio.run(drop_stale_files(store, fs)) == 1 and fs.deleted == [lone]
        store.files[aid].created_at = now() - timedelta(days=31)
        assert asyncio.run(drop_stale_files(store, fs)) == 1 and aid in fs.deleted
        assert c.get(f"/v1/tracker/issues/{issue_id}", headers=auth).json()["files"][0]["deleted"] is True


def test_answer_reporter_only_with_consent():
    from test_products import OkVerifier

    from vendor_support.app import create_app
    from vendor_support.config import Settings
    from vendor_support.store import MemoryStore

    class Box:
        def __init__(self):
            self.sent = []

        async def send(self, to, text, mid, files=None):
            self.sent.append((to, text, mid))
            self.files = list(files or [])
            return "delivered"

        async def attach(self, name, size):
            return {"artifact": "a_" + "0" * 15 + "1", "upload": {"url": "memory://put", "method": "PUT"}}

    box, store = Box(), MemoryStore()
    app = create_app(Settings(store="memory", vendor_id="1yes", cloud_callers="1yes", cloud_admins="1yes"),
                     store=store, run_worker=False, verifier=OkVerifier(), messages=box)
    with TestClient(app) as c:
        auth, ids = setup(c)                       # авторы ids – без согласия на ответ
        proof = {**PUBLIC, "X-Identity-Proof": "bbid1.x.y"}
        r = c.post(f"/v1/tracker/issues/{ids[0]}/reply", json={"text": "исправлено"}, headers=auth)
        assert r.status_code == 409 and box.sent == []
        ok = c.post("/v1/issues", json={**GOOD, "reply_ok": True}, headers=proof).json()["data"]["id"]
        dup = c.post("/v1/issues", json={**GOOD, "reply_ok": True}, headers=proof).json()["data"]["id"]
        c.post(f"/v1/tracker/issues/{dup}/duplicate", json={"of": ok}, headers=auth)
        k = {**auth, "Idempotency-Key": "q1"}
        a = c.post(f"/v1/tracker/issues/{ok}/ask", json={"text": "Какая версия macOS?"}, headers=k).json()
        assert a["to"] == "anna@acme.ru" and a["issue"]["status"] == "waiting_reporter"
        to, text, mid = box.sent[-1]
        assert ok in text and "Какая версия macOS?" in text and "Ответьте" in text
        assert c.post(f"/v1/tracker/issues/{ok}/ask", json={"text": "Какая версия macOS?"}, headers=k
                      ).json()["message"] == mid   # тот же ключ – тот же id письма, «Сообщения» не задвоят
        r = c.post(f"/v1/tracker/issues/{ok}/reply", json={"text": "Исправим в 0.51", "resolve": True},
                   headers=auth).json()
        assert [s["to"] for s in r["sent"]] == ["anna@acme.ru", "anna@acme.ru"]   # автор и автор дубля
        assert r["issue"]["status"] == "resolved"
        assert [x["visibility"] for x in r["issue"]["comments"]].count("reporter") == 3
        # ответ с файлом: место в «Сообщениях», загрузка мимо трекера, id – в files
        f = c.post(f"/v1/tracker/issues/{ok}/reply-files", json={"name": "fix.patch", "size": 42}, headers=auth).json()
        assert f["file"] == "a_" + "0" * 15 + "1" and f["upload"]["url"] == "memory://put"
        r = c.post(f"/v1/tracker/issues/{ok}/reply", json={"text": "Патч во вложении", "files": [f["file"]]},
                   headers=auth).json()
        assert box.files == [f["file"]] and r["sent"][0]["files"] == 1
        assert c.post(f"/v1/tracker/issues/{ok}/reply", json={"text": "x", "files": ["../etc"]},
                      headers=auth).status_code == 422
        assert c.post(f"/v1/tracker/issues/{ids[0]}/reply-files", json={"name": "a", "size": 1},
                      headers=auth).status_code == 409   # автор не согласился на ответ – и файл не к чему


def test_severity_deadlines_fix_links_and_stats():
    from datetime import timedelta

    from vendor_support.store import now

    app, store = make()
    with TestClient(app) as c:
        auth, ids = setup(c)
        one, two, three = ids
        card = c.get(f"/v1/tracker/issues/{one}", headers=auth).json()
        assert card["sla"]["severity"] is None and card["sla"]["overdue"] is None and card["sla"]["resolve_by"] is None
        r = c.post(f"/v1/tracker/issues/{one}/tracking", headers=auth, json={
            "severity": "s1", "note": "блокирует подтверждения",
            "add_links": [{"kind": "mr", "url": "https://git.example/mr/188"},
                          {"kind": "upstream", "url": "https://github.com/get-bb/bb/issues/8191"}]}).json()
        assert r["severity"] == "s1" and [link["kind"] for link in r["links"]] == ["mr", "upstream"]
        assert r["comments"][-1]["text"].startswith("серьёзность s1; mr: https://git.example/mr/188")
        assert r["sla"]["resolve_by"] is not None
        again = c.post(f"/v1/tracker/issues/{one}/tracking", headers=auth,
                       json={"add_links": [{"kind": "mr", "url": "https://git.example/mr/188"}]}).json()
        assert len(again["links"]) == 2 and again["severity"] == "s1"   # не переданное поле не меняется
        assert c.post(f"/v1/tracker/issues/{one}/tracking", headers=auth,
                      json={"add_links": [{"url": "http://plain"}]}).status_code == 422
        # S1 без реакции два часа – просрочена по реакции
        store.issues[one].created_at = now() - timedelta(hours=2)
        overdue = c.get("/v1/tracker/issues?overdue=true", headers=auth).json()["items"]
        assert [(i["id"], i["sla"]["overdue"]) for i in overdue] == [(one, "respond")]
        assert [i["id"] for i in c.get("/v1/tracker/issues?severity=s1", headers=auth).json()["items"]] == [one]
        c.post(f"/v1/tracker/issues/{one}/status", json={"status": "in_progress"}, headers=auth)
        assert store.issues[one].first_response_at is not None
        # реакция была, но S1 не решена за день
        store.issues[one].created_at = now() - timedelta(days=2)
        assert c.get(f"/v1/tracker/issues/{one}", headers=auth).json()["sla"]["overdue"] == "resolve"
        c.post(f"/v1/tracker/issues/{one}/tracking", headers=auth, json={"fixed_in": "0.48.6861"})
        c.post(f"/v1/tracker/issues/{one}/status", json={"status": "resolved"}, headers=auth)
        fixed = c.get("/v1/tracker/issues?fixedIn=0.48.6861", headers=auth).json()["items"]
        assert [(i["id"], i["fixed_in"], i["sla"]["overdue"]) for i in fixed] == [(one, "0.48.6861", None)]
        # переоткрыли – решение сбрасывается, счётчик растёт
        c.post(f"/v1/tracker/issues/{one}/status", json={"status": "in_progress"}, headers=auth)
        assert store.issues[one].reopened == 1 and store.issues[one].resolved_at is None
        c.post(f"/v1/tracker/issues/{one}/status", json={"status": "resolved"}, headers=auth)
        c.post(f"/v1/tracker/issues/{two}/duplicate", json={"of": one}, headers=auth)
        s = c.get("/v1/tracker/stats?days=30", headers=auth).json()
        assert (s["created"], s["duplicates"], s["reporters"]) == (3, 1, 3)
        assert s["by_severity"] == {"s1": 1, "—": 1} and s["by_component"] == {"provider-claude-code": 2}
        assert s["by_version"] == {"0.48.6852": 2} and s["resolution"]["count"] == 1
        assert s["first_response"]["count"] == 1 and s["first_response"]["within_sla"] == 0.0
        assert s["reopen_rate"] == 1.0 and s["open_now"] == 1 and s["overdue_now"] == {}
        assert c.get("/v1/tracker/stats?product=nope", headers=auth).json()["created"] == 0
        rpc = c.post("/mcp", headers=auth, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "update_issue", "arguments": {"issue_id": three, "severity": "s3"}}}).json()["result"]
        assert rpc["structuredContent"]["severity"] == "s3"
        rpc = c.post("/mcp", headers=auth, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "stats", "arguments": {"days": 7}}}).json()["result"]
        assert rpc["structuredContent"]["period_days"] == 7


def test_organization_product_goes_to_its_own_tracker():
    """Продукт организации (облако заводит его для приложения сотрудника): заявки – только в её трекер, автору –
    уведомление в «Сообщения»; в общем списке поддержки продукта нет, токены 1Yes его заявок не видят."""
    import asyncio

    from test_products import OkVerifier

    from vendor_support.app import create_app
    from vendor_support.config import Settings
    from vendor_support.store import MemoryStore

    class Box:
        def __init__(self):
            self.sent = []

        async def send(self, to, text, mid, files=None):
            self.sent.append((to, text, mid))
            return "delivered"

    box, store = Box(), MemoryStore()
    app = create_app(Settings(store="memory", vendor_id="1yes", cloud_callers="1yes", cloud_admins="1yes",
                              public_url="https://cloud.1yes.pro/apps/1yes/vendor-support/"),
                     store=store, run_worker=False, verifier=OkVerifier(), messages=box)
    notes = {"name": "starship-notes", "kind": "service", "title": "Заметки", "vendor": "starship",
             "contact": "lead@starship.pro", "accepts": ["proof", "web"]}
    with TestClient(app) as c:
        ours, ids = setup(c)
        assert c.put("/v1/admin/products/starship-notes", json={**notes, "vendor": "Bad Org"},
                     headers=ADMIN).status_code == 422
        assert c.put("/v1/admin/products/starship-notes", json=notes, headers=ADMIN).status_code == 200
        assert [p["name"] for p in c.get("/v1/products").json()["products"]] == ["1yes-desktop"]
        inner = {**notes, "name": "1yes-notes", "vendor": "1yes", "contact": "sup@1yes.pro"}
        assert c.put("/v1/admin/products/1yes-notes", json=inner, headers=ADMIN).status_code == 200
        assert [p["name"] for p in c.get("/v1/products").json()["products"]] == ["1yes-desktop"]
        assert c.get("/v1/products/starship-notes").json()["vendor"] == "starship"
        proof = {**PUBLIC, "X-Identity-Proof": "bbid1.x.y"}
        r = c.post("/v1/issues", json={"kind": "error", "title": "заметка пропала", "text": "была и нет",
                                       "product": {"name": "starship-notes"}}, headers=proof)
        nid = r.json()["data"]["id"]
        assert store.issues[nid].vendor == "starship" and store.issues[nid].deliveries == []
        for _ in range(20):
            if box.sent:
                break
            asyncio.run(asyncio.sleep(0.01))
        assert box.sent and box.sent[0][0] == "lead@starship.pro" and nid in box.sent[0][1], box.sent
        assert "oafapp.py support notes" in box.sent[0][1]
        # трекер 1Yes этой заявки не видит, трекер организации видит только её
        assert c.get(f"/v1/tracker/issues/{nid}", headers=ours).status_code == 404
        tok = c.post("/v1/admin/tracker/tokens?label=автор&vendor=starship", headers=ADMIN).json()
        assert tok["vendor"] == "starship"
        theirs = {**PUBLIC, "X-Tracker-Token": tok["key"]}
        assert [i["id"] for i in c.get("/v1/tracker/issues", headers=theirs).json()["items"]] == [nid]
        assert c.get(f"/v1/tracker/issues/{ids[0]}", headers=theirs).status_code == 404
        assert c.post(f"/v1/tracker/issues/{nid}/status", json={"status": "triaged"}, headers=theirs).status_code == 200
        listed = c.get("/v1/admin/tracker/tokens?vendor=starship", headers=ADMIN).json()["tokens"]
        assert len(listed) == 1
        assert c.delete(f"/v1/admin/tracker/tokens/{listed[0]['id']}", headers=ADMIN).status_code == 404
        assert c.delete(f"/v1/admin/tracker/tokens/{listed[0]['id']}?vendor=starship", headers=ADMIN).status_code == 200
