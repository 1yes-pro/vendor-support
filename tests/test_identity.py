from __future__ import annotations

import base64
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from vendor_support.app import create_app
from vendor_support.config import Settings
from vendor_support.identity import ConnectVerifier, IdentityError, Reporter
from vendor_support.store import MemoryStore

ISSUE = {"kind": "error", "title": "Форма не показана", "text": "decline без пользователя", "reply_ok": True}
PUBLIC = {"X-OAF-Public": "1"}


def proof(audience: str) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"audience": audience}).encode()).decode().rstrip("=")
    return f"bbid1.{payload}.sig"


class FakeVerifier:
    async def verify(self, p: str) -> Reporter:
        if p == "bad":
            raise IdentityError(401, "подтверждение не принято")
        return Reporter(email="anna@acme.ru", user_id="u-42")


def make(verifier=None, vendor_id="1yes"):
    store = MemoryStore()
    app = create_app(Settings(store="memory", vendor_id=vendor_id, cloud_callers="1yes"), store=store,
                     run_worker=False, verifier=verifier)
    return app, store


def test_public_intake_needs_identity_proof():
    app, store = make(FakeVerifier())
    with TestClient(app) as client:
        # без подтверждения личности – только по продукту
        assert client.post("/v1/issues", json=ISSUE, headers=PUBLIC).status_code == 422
        assert client.post("/v1/issues", json=ISSUE, headers={**PUBLIC, "X-Identity-Proof": "bad"}).status_code == 401
        r = client.post("/v1/issues", json=ISSUE, headers={**PUBLIC, "X-Identity-Proof": "ok",
                                                            "X-Tenant-ID": "forged", "X-OAF-Caller": "1yes"})
        assert r.status_code == 201
        issue = next(iter(store.issues.values()))
        assert (issue.tenant_id, issue.user_id, issue.reporter_email) == ("user:u-42", "u-42", "anna@acme.ru")
        assert issue.vendor == "1yes" and issue.reply_ok is True


def test_public_intake_off_without_vendor():
    app, _ = make(None, vendor_id="")
    with TestClient(app) as client:
        assert client.post("/v1/issues", json=ISSUE, headers={**PUBLIC, "X-Identity-Proof": "x"}).status_code == 503


async def test_connect_verifier():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append((str(request.url), body["audience"]))
        if "dev" in str(request.url):
            return httpx.Response(200, json={"email": "Anna@Acme.ru", "userId": "u-42"})
        return httpx.Response(401, json={"error": "invalid-proof"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        v = ConnectVerifier(["https://connect.1yes.pro", "https://connect.dev.2yes.pro"], "1yes", client)
        who = await v.verify(proof("support:1yes"))
        assert who == Reporter(email="anna@acme.ru", user_id="u-42")
        assert [a for _, a in seen] == ["support:1yes", "support:1yes"]   # прод отказал – принял тест
        with pytest.raises(IdentityError) as e:
            await v.verify(proof("1yes-api"))   # чужой получатель – отказ без обращения к connect
        assert e.value.status == 401 and len(seen) == 2
        only_prod = ConnectVerifier(["https://connect.1yes.pro"], "1yes", client)
        with pytest.raises(IdentityError):
            await only_prod.verify(proof("support:1yes"))
