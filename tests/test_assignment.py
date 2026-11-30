"""Правила назначения: кому решать по обращению – подбор правила, расписание, права, REST и MCP."""
from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from test_products import ADMIN, DESKTOP, GOOD, make

from vendor_support.app import create_app
from vendor_support.assignment import Assignment, AssignmentIn, RouteQuery, problems, resolve
from vendor_support.config import Settings
from vendor_support.models import Product
from vendor_support.store import MemoryStore

PUBLIC = {"X-OAF-Public": "1"}
PRODUCT = Product.model_validate({**DESKTOP, "contact": "Owner@Example.com",
                                  "fields": [*DESKTOP["fields"], {"name": "impact", "label": "Кого задевает",
                                                                  "type": "enum", "options": ["one", "team", "all"]}]})
# пятница 28.11.2026 – по Москве (UTC+3)
FRI_NOON = datetime(2026, 11, 27, 9, 0, tzinfo=UTC)       # пт 12:00 MSK
FRI_NIGHT = datetime(2026, 11, 27, 19, 30, tzinfo=UTC)    # пт 22:30 MSK
SAT_EARLY = datetime(2026, 11, 27, 23, 30, tzinfo=UTC)    # сб 02:30 MSK – ещё ночь пятницы
SAT_LATE = datetime(2026, 11, 28, 23, 30, tzinfo=UTC)     # вс 02:30 MSK – ночь субботы


def rules(*items: dict, tz: str = "Europe/Moscow") -> Assignment:
    return Assignment.model_validate({"product": PRODUCT.name, "tz": tz, "rules": list(items)})


def rule(note: str, who: str, **when) -> dict:
    return {"note": note, "assignees": [who], "fallback": ["lead@example.com"], "when": when}


def route(a: Assignment | None, at: datetime = FRI_NOON, **q) -> dict:
    return resolve(PRODUCT, a, RouteQuery(product=PRODUCT.name, **q), at)


def test_default_is_product_contact_and_none_without_it():
    r = route(None)
    assert (r["source"], r["assignees"], r["rule"], r["skipped"]) == ("contact", ["owner@example.com"], None, [])
    assert "правил назначения нет" in r["route"]
    r = route(rules(rule("только s1", "a@example.com", severity=["s1"])), severity="s2")
    assert r["source"] == "contact" and "ни одно из 1 правил" in r["route"]
    assert r["skipped"] == [{"index": 0, "note": "только s1", "why": "severity: s2 – не s1"}]
    bare = PRODUCT.model_copy(update={"contact": None})
    r = resolve(bare, None, RouteQuery(product=bare.name), FRI_NOON)
    assert (r["source"], r["assignees"]) == ("none", []) and "некому решать" in r["route"]


def test_first_matching_rule_wins_in_order():
    a = rules(rule("Codex", "codex@example.com", component=["provider-codex"]),
              rule("все остальные", "all@example.com"),
              rule("никогда", "never@example.com"))
    r = route(a, component="provider-codex")
    assert (r["assignees"], r["fallback"], r["rule"]) == (["codex@example.com"], ["lead@example.com"],
                                                          {"index": 0, "note": "Codex"})
    assert r["route"] == "правило «Codex» продукта 1yes-desktop: часть provider-codex"
    r = route(a, component="provider-claude-code")
    assert r["rule"]["index"] == 1 and r["route"].endswith("для всех обращений")
    assert [s["index"] for s in r["skipped"]] == [0]


@pytest.mark.parametrize(("when", "hit", "miss"), [
    ({"component": ["provider-codex", "provider-claude-code"]}, {"component": "provider-codex"},
     {"component": None}),
    ({"severity": ["s1", "s2"]}, {"severity": "s1"}, {"severity": "s3"}),
    ({"kind": ["gap"]}, {"kind": "gap"}, {"kind": "error"}),
    ({"reporter": ["example.com"]}, {"reporter": "Anna@Example.com"}, {"reporter": "anna@example.org"}),
    ({"reporter": ["example.com"]}, {"reporter": "anna@eu.example.com"}, {"reporter": None}),
    ({"reporter": ["vip@example.com"]}, {"reporter": "vip@example.com"}, {"reporter": "other@example.com"}),
    ({"tenant": ["org:acme"]}, {"tenant": "org:acme"}, {"tenant": "user:u1"}),
    ({"version": ["0.48.*", "1.0"]}, {"version": "0.48.6852"}, {"version": "0.49.1"}),
    ({"version": ["1.0"]}, {"version": "1.0"}, {"version": "1.0.1"}),
    ({"fields": {"impact": ["all", "team"]}}, {"fields": {"impact": "all"}}, {"fields": {"impact": "one"}}),
    ({"fields": {"impact": ["all"]}}, {"fields": {"impact": "all"}}, {"fields": {}}),
])
def test_each_condition(when, hit, miss):
    a = rules(rule("условие", "x@example.com", **when))
    assert route(a, **hit)["source"] == "rule"
    r = route(a, **miss)
    assert r["source"] == "contact" and r["skipped"][0]["why"].split(":")[0].split(".")[0] in str(when) + "fields"


def test_conditions_and_between_or_inside():
    a = rules(rule("s1 по Codex", "x@example.com", component=["provider-codex"], severity=["s1"]))
    assert route(a, component="provider-codex", severity="s1")["source"] == "rule"
    assert route(a, component="provider-codex", severity="s2")["source"] == "contact"
    assert route(a, component="provider-claude-code", severity="s1")["source"] == "contact"


def test_schedule_in_zone_and_over_midnight():
    night = rule("ночь пятницы – дежурный", "duty@example.com",
                 schedule={"days": ["fri"], "from": "20:00", "to": "08:00"})
    day = rule("будни, дневная смена", "day@example.com",
               schedule={"days": ["mon", "tue", "wed", "thu", "fri"], "from": "09:00", "to": "18:00"})
    a = rules(night, day)
    r = route(a, FRI_NOON)
    assert r["rule"]["note"] == "будни, дневная смена" and "пн–пт 09:00–18:00 Europe/Moscow" in r["route"]
    assert route(a, FRI_NIGHT)["assignees"] == ["duty@example.com"]
    assert route(a, SAT_EARLY)["assignees"] == ["duty@example.com"]        # 02:30 субботы – ночь пятницы
    late = route(a, SAT_LATE)                                               # 02:30 воскресенья – ночь субботы
    assert late["source"] == "contact" and "сб" in late["skipped"][0]["why"]
    # тот же момент в другом поясе правила: 09:00 UTC – в Нью-Йорке ночь
    ny = rules(rule("ночь", "ny@example.com", schedule={"from": "22:00", "to": "06:00", "tz": "America/New_York"}))
    assert route(ny, FRI_NOON)["source"] == "rule"
    assert route(ny, datetime(2026, 11, 27, 18, 0, tzinfo=UTC))["source"] == "contact"
    # без from/to – весь день; без days – каждый день
    weekend = rules(rule("выходные", "we@example.com", schedule={"days": ["sat", "sun"]}))
    assert route(weekend, SAT_EARLY)["source"] == "rule" and route(weekend, FRI_NIGHT)["source"] == "contact"


@pytest.mark.parametrize(("body", "what"), [
    ({"rules": [{"note": "x", "assignees": ["не почта"]}]}, "не почта"),
    ({"rules": [{"note": "x", "assignees": []}]}, "at least 1"),
    ({"rules": [{"note": "x", "assignees": ["a@example.com"], "fallback": ["@example"]}]}, "не почта"),
    ({"rules": [{"note": "x", "assignees": ["a@example.com"], "when": {"schedule": {"from": "25:00", "to": "08:00"}}}]},
     "pattern"),
    ({"rules": [{"note": "x", "assignees": ["a@example.com"], "when": {"schedule": {"from": "08:00"}}}]},
     "вместе"),
    ({"rules": [{"note": "x", "assignees": ["a@example.com"], "when": {"schedule": {"from": "08:00", "to": "08:00"}}}]},
     "совпадают"),
    ({"rules": [{"note": "x", "assignees": ["a@example.com"], "when": {"schedule": {"days": ["fri", "fri"]}}}]},
     "повторяется"),
    ({"rules": [{"note": "x", "assignees": ["a@example.com"], "when": {"schedule": {"days": ["friday"]}}}]},
     "mon"),
    ({"tz": "Mars/Base", "rules": []}, "неизвестен"),
    ({"rules": [{"note": "x", "assignees": ["a@example.com"], "when": {"schedule": {"tz": "Nope/Nope"}}}]},
     "неизвестен"),
    ({"rules": [{"note": "x", "assignees": ["a@example.com"], "when": {"colour": ["red"]}}]}, "colour"),
])
def test_rules_validation(body, what):
    with pytest.raises(ValueError, match=what):
        AssignmentIn.model_validate(body)


def test_rules_checked_against_product():
    a = AssignmentIn.model_validate({"rules": [
        {"note": "часть", "assignees": ["a@example.com"], "when": {"component": ["billing"]}},
        {"note": "поле", "assignees": ["a@example.com"], "when": {"fields": {"colour": ["red"], "impact": ["huge"]}}},
        {"note": "годится", "assignees": ["a@example.com"], "when": {"fields": {"impact": ["all"]}}}]})
    found = problems(PRODUCT, a)
    assert len(found) == 3
    assert "часть billing" in found[0] and "поля colour нет" in found[1] and "не huge" in found[2]


# --- REST, MCP и права ------------------------------------------------------------------------------------------------

BODY = {"tz": "Europe/Moscow", "rules": [
    {"note": "Codex, дневная смена", "assignees": ["codex@example.com", "codex2@example.com"],
     "fallback": ["lead@example.com"],
     "when": {"component": ["provider-codex"], "schedule": {"days": ["mon", "tue", "wed", "thu", "fri"],
                                                             "from": "09:00", "to": "18:00"}}},
    {"note": "клиент example.org", "assignees": ["vip@example.com"], "when": {"reporter": ["example.org"]}},
    {"note": "сбои macOS", "assignees": ["mac@example.com"], "when": {"fields": {"os": ["macos"]},
                                                                     "kind": ["error"]}},
]}


def setup(c: TestClient) -> tuple[dict, str]:
    c.put("/v1/admin/products/1yes-desktop", json={**DESKTOP, "contact": "owner@example.com"}, headers=ADMIN)
    token = c.post("/v1/admin/tracker/tokens?label=агент разбора", headers=ADMIN).json()["key"]
    issue = c.post("/v1/issues", json=GOOD, headers={**PUBLIC, "X-Identity-Proof": "bbid1.x.y"}).json()["data"]["id"]
    return {**PUBLIC, "X-Tracker-Token": token}, issue


def test_operator_sets_rules_tracker_token_only_reads_and_resolves():
    app, _ = make()
    with TestClient(app) as c:
        agent, issue = setup(c)
        url = "/v1/tracker/products/1yes-desktop/assignment"
        empty = c.get(url, headers=agent).json()
        assert empty["rules"] == [] and empty["default"]["assignees"] == ["owner@example.com"]
        # токен трекера не вправе менять продукт – и правила тоже
        r = c.put(url, json=BODY, headers=agent)
        assert r.status_code == 403 and "оператор" in r.json()["detail"]
        assert c.put(url, json=BODY).status_code == 401
        # оператор: подписанный вызов вендора через облако
        saved = c.put(url, json=BODY, headers=ADMIN)
        assert saved.status_code == 200, saved.text
        got = c.get(url, headers=agent).json()
        assert got["updated_by"] == "вендор 1yes" and got["problems"] == []
        assert got["rules"][0]["when"]["schedule"] == {"days": ["mon", "tue", "wed", "thu", "fri"],
                                                       "from": "09:00", "to": "18:00"}
        assert "kind" not in got["rules"][1]["when"]
        # проверка против продукта: части billing нет
        bad = {"rules": [{"note": "x", "assignees": ["a@example.com"], "when": {"component": ["billing"]}}]}
        r = c.put(url, json=bad, headers=ADMIN)
        assert r.status_code == 422 and "billing" in r.json()["detail"]
        assert c.put(url, json={"rules": [{"note": "x", "assignees": ["nope"]}]}, headers=ADMIN).status_code == 422
        assert c.get("/v1/tracker/products/nope/assignment", headers=agent).status_code == 404
        # правила не публикуются и putProduct их не стирает
        assert "assignment" not in c.get("/v1/products/1yes-desktop").text
        assert "codex@example.com" not in c.get("/v1/products/1yes-desktop").text
        c.put("/v1/admin/products/1yes-desktop", json={**DESKTOP, "contact": "owner@example.com"}, headers=ADMIN)
        assert len(c.get(url, headers=agent).json()["rules"]) == 3

        # по обращению: provider-claude-code, macos, error, автор anna@acme.ru → «сбои macOS»
        r = c.post("/v1/tracker/assignment/resolve", json={"issue_id": issue}, headers=agent).json()
        assert (r["source"], r["assignees"], r["rule"]["note"]) == ("rule", ["mac@example.com"], "сбои macOS")
        assert r["issue_id"] == issue and r["route"].startswith("правило «сбои macOS» продукта 1yes-desktop")
        assert [s["index"] for s in r["skipped"]] == [0, 1]
        # «что если» поверх обращения: Codex в среду днём по Москве
        wed = {"issue_id": issue, "component": "provider-codex", "at": "2026-11-25T10:00:00+03:00"}
        r = c.post("/v1/tracker/assignment/resolve", json=wed, headers=agent).json()
        assert r["assignees"] == ["codex@example.com", "codex2@example.com"] and r["fallback"] == ["lead@example.com"]
        # без обращения
        q = {"product": "1yes-desktop", "reporter": "boss@example.org", "at": "2026-11-29T03:00:00Z"}
        r = c.post("/v1/tracker/assignment/resolve", json=q, headers=agent).json()
        assert r["rule"] == {"index": 1, "note": "клиент example.org"}
        r = c.post("/v1/tracker/assignment/resolve", json={"product": "1yes-desktop"}, headers=agent).json()
        assert (r["source"], r["assignees"]) == ("contact", ["owner@example.com"])
        assert c.post("/v1/tracker/assignment/resolve", json={}, headers=agent).status_code == 422
        assert c.post("/v1/tracker/assignment/resolve", json={"issue_id": "ri-0000000000"},
                      headers=agent).status_code == 404


def test_rules_of_other_vendor_hidden_and_admin_bearer_can_set():
    store = MemoryStore()
    app = create_app(Settings(store="memory", vendor_id="1yes", cloud_admins="1yes", admin_token="t0k"),
                     store=store, run_worker=False)
    with TestClient(app) as c:
        c.put("/v1/admin/products/acme-app", json={**DESKTOP, "name": "acme-app", "vendor": "acme"}, headers=ADMIN)
        assert c.get("/v1/tracker/products/acme-app/assignment", headers=ADMIN).status_code == 404
        token = c.post("/v1/admin/tracker/tokens?label=acme&vendor=acme", headers=ADMIN).json()["key"]
        assert c.get("/v1/tracker/products/acme-app/assignment", headers={"X-Tracker-Token": token}
                     ).status_code == 200
        c.put("/v1/admin/products/1yes-desktop", json=DESKTOP, headers=ADMIN)
        bearer = {"Authorization": "Bearer t0k"}
        r = c.put("/v1/tracker/products/1yes-desktop/assignment", json=BODY, headers=bearer)
        assert r.status_code == 200 and r.json()["updated_by"] == "оператор"
        assert c.put("/v1/tracker/products/1yes-desktop/assignment", json=BODY,
                     headers={"Authorization": "Bearer nope"}).status_code == 401


def test_org_mode_staff_operator_sets_desk_only_reads(monkeypatch):
    monkeypatch.setenv("BASE_PATH", "/g/acme/support")
    app = create_app(Settings(store="memory", org=True), store=MemoryStore(), run_worker=False)
    staff = {"X-User-Email": "Lead@Example.com"}
    with TestClient(app) as c:
        assert c.put("/v1/admin/products/1yes-desktop", json=DESKTOP, headers=staff).status_code == 200
        url = "/v1/tracker/products/1yes-desktop/assignment"
        r = c.put(url, json=BODY, headers=staff)
        assert r.status_code == 200 and r.json()["updated_by"] == "lead@example.com"
        desk = {"X-Caller": "web:acme/desk"}
        assert len(c.get(url, headers=desk).json()["rules"]) == 3
        assert c.put(url, json=BODY, headers=desk).status_code == 401
        assert c.put(url, json=BODY, headers={**staff, **PUBLIC}).status_code == 401


def test_mcp_tools_for_agent_and_fde():
    app, _ = make()
    with TestClient(app) as c:
        agent, issue = setup(c)

        def call(name: str, args: dict, headers: dict = agent) -> dict:
            return c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                        "params": {"name": name, "arguments": args}}, headers=headers
                          ).json()["result"]

        denied = call("set_assignment_rules", {"product": "1yes-desktop", **BODY})
        assert denied["isError"] and denied["content"][0]["text"].startswith("403")
        saved = call("set_assignment_rules", {"product": "1yes-desktop", **BODY}, ADMIN)
        assert not saved.get("isError") and len(saved["structuredContent"]["rules"]) == 3
        bad = call("set_assignment_rules", {"product": "1yes-desktop", "rules": [{"note": "x", "assignees": ["y"]}]},
                   ADMIN)
        assert bad["isError"] and bad["content"][0]["text"].startswith("422")
        got = call("get_assignment_rules", {"product": "1yes-desktop"})["structuredContent"]
        assert got["rules"][2]["note"] == "сбои macOS"
        r = call("resolve_assignees", {"issue_id": issue})["structuredContent"]
        assert r["assignees"] == ["mac@example.com"] and r["route"]
        r = call("resolve_assignees", {"product": "1yes-desktop", "component": "provider-codex",
                                       "at": "2026-11-28T12:00:00+03:00"})["structuredContent"]
        assert r["source"] == "contact" and "сб" in r["skipped"][0]["why"]
        assert call("resolve_assignees", {"product": "1yes-desktop", "colour": "red"})["isError"]


def test_assignment_editors_limit_rules_not_work():
    """VS_ASSIGNMENT_EDITORS: правила меняют только названные; остальные операторы работают и смотрят правила."""
    app = create_app(Settings(store="memory", org=True, assignment_editors="Lead@Example.com"), store=MemoryStore(),
                     run_worker=False)
    lead, staff = {"X-User-Email": "lead@example.com"}, {"X-User-Email": "anna@example.com"}
    with TestClient(app) as c:
        assert c.put("/v1/admin/products/1yes-desktop", json={**DESKTOP, "contact": "owner@example.com"},
                     headers=staff).status_code == 200   # работать в трекере – может
        url = "/v1/tracker/products/1yes-desktop/assignment"
        r = c.put(url, json=BODY, headers=staff)
        assert r.status_code == 403 and "lead@example.com" in r.json()["detail"]
        assert c.get(url, headers=staff).status_code == 200
        assert c.put(url, json=BODY, headers=lead).status_code == 200
