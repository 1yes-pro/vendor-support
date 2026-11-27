from __future__ import annotations

from fastapi.testclient import TestClient
from test_products import ADMIN, DESKTOP, GOOD, make

from vendor_support.redact import redact


def cut(text: str) -> tuple[str, set[str]]:
    found: set[str] = set()
    return redact(text, found), found


def test_secrets_and_personal_data_are_cut():
    cases = {
        "push with glpat-AbCdEf1234567890xyz failed": "токен",
        "Authorization: Bearer abcdefghijklmnop1234": "токен",
        "proof bbid1.eyJhdWQiOiJ4In0.c2lnbmF0dXJlMTIz": "токен",
        "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.abcdefghijk": "токен",
        "key sk-ant-api03-abcdefghijklmnop": "токен",
        "postgres://app:Sup3rS3cret@db.local/x": "пароль",
        "password=hunter2hunter": "пароль",
        "пароль: Qwerty12345": "пароль",
        '"api_key": "abcd1234efgh"': "пароль",
        "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n-----END OPENSSH PRIVATE KEY-----": "ключ",
        "пишите anna.petrova@acme.ru": "почта",
        "звоните +7 (912) 345-67-89": "телефон",
        "или 8 912 345 67 89": "телефон",
        "london +44 20 7946 0958": "телефон",
    }
    for text, kind in cases.items():
        out, found = cut(text)
        assert found == {kind}, (text, out, found)
        assert "[вырезано: " in out, (text, out)
    out, _ = cut("postgres://app:Sup3rS3cret@db.local/x")
    assert out == "postgres://app:[вырезано: пароль]@db.local/x"


def test_ordinary_text_stays():
    for text in ("версия 0.48.6852 на macos", "thr_abc123 ri-15d2592ea6", "сборка 20261125-050426-d4866e21c",
                 "ошибка 401 в 12:30:45", "token budget 2000", "1С:Предприятие 8.3.24.1586", "ИНН 7701234567"):
        out, found = cut(text)
        assert (out, found) == (text, set()), (text, out, found)


def test_intake_stores_only_the_cut_text():
    app, store = make()
    with TestClient(app) as c:
        c.put("/v1/admin/products/1yes-desktop", json=DESKTOP, headers=ADMIN)
        body = {**GOOD, "text": "токен glpat-AbCdEf1234567890xyz в логе, пишите ivan@acme.ru",
                "log": "Authorization: Bearer abcdefghijklmnop1234",
                "fields": {**GOOD["fields"], "expected": "ответ на +7 912 345-67-89"}}
        r = c.post("/v1/issues", json=body, headers={"X-OAF-Public": "1"})
        assert r.status_code == 201 and r.json()["data"]["redacted"] == ["почта", "телефон", "токен"]
        issue = store.issues[r.json()["data"]["id"]]
        dumped = issue.model_dump_json()
        for secret in ("glpat-AbCd", "ivan@acme.ru", "abcdefghijklmnop1234", "345-67-89"):
            assert secret not in dumped
        assert issue.redacted == ["почта", "телефон", "токен"]
