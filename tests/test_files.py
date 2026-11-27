from __future__ import annotations

import base64
import shutil
import subprocess
from pathlib import Path

import pytest

from vendor_support.files import Signer


@pytest.mark.skipif(not shutil.which("ssh-keygen"), reason="нужен ssh-keygen")
def test_signature_is_what_ssh_keygen_accepts(tmp_path: Path):
    key = tmp_path / "k"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    s = Signer(key.read_text())
    pub = key.with_suffix(".pub").read_text().split()
    blob = base64.b64decode(pub[1])
    assert s.pub_blob == blob
    out = subprocess.run(["ssh-keygen", "-lf", str(key) + ".pub"], capture_output=True, text=True).stdout
    assert s.fingerprint in out
    data = b'{"v":1}'
    sig = tmp_path / "sig"
    body = s.sshsig(data)
    sig.write_text("-----BEGIN SSH SIGNATURE-----\n" + "\n".join(body[i:i + 70] for i in range(0, len(body), 70))
                   + "\n-----END SSH SIGNATURE-----\n")
    r = subprocess.run(["ssh-keygen", "-Y", "check-novalidate", "-n", "oaf", "-s", str(sig)], input=data,
                       capture_output=True)
    assert r.returncode == 0, r.stderr


@pytest.mark.skipif(not shutil.which("ssh-keygen"), reason="нужен ssh-keygen")
async def test_channel_through_cloud_is_signed_with_narrow_key(tmp_path: Path):
    import hashlib
    import json
    from datetime import UTC, datetime

    import httpx

    from vendor_support.channels import GatewaySender
    from vendor_support.models import Issue
    from vendor_support.routing import ChannelRoute

    key = tmp_path / "k"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"], seen["headers"], seen["body"] = str(request.url), dict(request.headers), request.content
        return httpx.Response(200, json={"data": {"id": "-100:5"}})

    route = ChannelRoute(id="tg", gateway="https://cloud.example/cloud/v1/call/1yes/telegram-gateway", auth="oaf",
                         params={"channel": "telegram", "target": "support"})
    issue = Issue(id="ri-1", vendor="1yes", tenant_id="anonymous", user_id="", status="unverified", kind="error",
                  title="Сбой", text="текст", created_at=datetime.now(UTC))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        ref = await GatewaySender(client, Signer(key.read_text()), "1yes").send(route, issue)
    assert ref == "-100:5" and seen["url"].endswith("/call/1yes/telegram-gateway/messages")
    packed = seen["headers"]["oaf-auth"]
    auth = json.loads(base64.urlsafe_b64decode(packed + "=" * (-len(packed) % 4)))
    doc = auth["doc"]
    assert doc["path"] == "/cloud/v1/call/1yes/telegram-gateway/messages" and doc["participant"] == "1yes"
    assert doc["body"] == "sha256:" + hashlib.sha256(seen["body"]).hexdigest()
    assert seen["headers"]["idempotency-key"] == "ri-1:tg"
    sent = json.loads(seen["body"])
    assert sent["target"] == "support" and "автор не подтверждён" in sent["text"]
