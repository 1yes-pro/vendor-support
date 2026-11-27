"""Вложения обращений: файлы лежат в хранилище объектов облака 1Yes (/cloud/v1/spaces/<хранилище>), сервис выдаёт
только временные ссылки – загрузка и скачивание идут мимо него, напрямую в хранилище.

Ссылки подписывает шлюз облака по запросу сервиса. Запрос подписан узким ключом участника (OAF-Auth, SSHSIG над
каноническим JSON, Ed25519) с правами только на объекты вложений этого хранилища. Ключ – секрет приложения
VS_OAF_KEY (oafcloud.py secret), в образе и манифесте его нет."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
import struct
import time
import urllib.error
import urllib.request
from typing import Any, Protocol

MAX_FILE = 25 * 1024 * 1024
MAX_FILES = 10
RETENTION_DAYS = 30
LINK_TTL = 900
PREFIX = "attachments/"


def new_attachment_id() -> str:
    return "va_" + secrets.token_hex(8)


class Files(Protocol):
    async def upload_link(self, aid: str) -> dict[str, Any]: ...
    async def download_link(self, aid: str) -> dict[str, Any]: ...
    async def size(self, aid: str) -> int | None: ...
    async def delete(self, aid: str) -> None: ...


class FilesError(Exception):
    pass


class MemoryFiles:
    """Для проверок: «загружено» – то, что положили в uploaded."""

    def __init__(self) -> None:
        self.uploaded: dict[str, int] = {}
        self.deleted: list[str] = []

    async def upload_link(self, aid: str) -> dict[str, Any]:
        return {"url": f"memory://upload/{aid}", "method": "PUT", "expires_in": LINK_TTL}

    async def download_link(self, aid: str) -> dict[str, Any]:
        return {"url": f"memory://download/{aid}", "method": "GET", "expires_in": LINK_TTL}

    async def size(self, aid: str) -> int | None:
        return self.uploaded.get(aid)

    async def delete(self, aid: str) -> None:
        self.uploaded.pop(aid, None)
        self.deleted.append(aid)


def _string(b: bytes) -> bytes:
    return struct.pack(">I", len(b)) + b


def canonical(doc: Any) -> bytes:
    return json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


class Signer:
    """Ключ участника – OpenSSH ed25519 без пароля; подпись SSHSIG, пространство имён «oaf»."""

    def __init__(self, text: str) -> None:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        key = serialization.load_ssh_private_key(text.strip().encode() + b"\n", password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError("нужен ключ ssh-ed25519")
        self.key = key
        raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        self.pub_blob = _string(b"ssh-ed25519") + _string(raw)
        self.fingerprint = "SHA256:" + base64.b64encode(hashlib.sha256(self.pub_blob).digest()).decode().rstrip("=")

    def sshsig(self, data: bytes, namespace: str = "oaf") -> str:
        signed = (b"SSHSIG" + _string(namespace.encode()) + _string(b"") + _string(b"sha512")
                  + _string(hashlib.sha512(data).digest()))
        sig = _string(b"ssh-ed25519") + _string(self.key.sign(signed))
        blob = (b"SSHSIG" + struct.pack(">I", 1) + _string(self.pub_blob) + _string(namespace.encode())
                + _string(b"") + _string(b"sha512") + _string(sig))
        return base64.b64encode(blob).decode()


class CloudFiles:
    def __init__(self, base: str, participant: str, key_text: str, space: str, timeout: float = 30) -> None:
        self.base, self.participant, self.space, self.timeout = base.rstrip("/"), participant, space, timeout
        self.signer = Signer(key_text)

    def _call(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        data = json.dumps(body, ensure_ascii=False).encode() if body is not None else b""
        doc: dict[str, Any] = {"v": 1, "method": method, "path": "/cloud/v1" + path, "participant": self.participant,
                               "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                               "nonce": secrets.token_hex(12)}
        if data:
            doc["body"] = "sha256:" + hashlib.sha256(data).hexdigest()
        auth = {"doc": doc, "key": self.signer.fingerprint, "sig": self.signer.sshsig(canonical(doc))}
        headers = {"OAF-Auth": base64.urlsafe_b64encode(canonical(auth)).decode().rstrip("=")}
        if data:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + "/cloud/v1" + path, data=data or None, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            raise FilesError(f"облако ответило {e.code}: {e.read(500).decode(errors='replace')}") from None
        except (urllib.error.URLError, TimeoutError) as e:
            raise FilesError(f"облако недоступно: {e}") from None

    def _link(self, aid: str, method: str, ttl: int = LINK_TTL) -> dict[str, Any]:
        r = self._call("POST", f"/spaces/{self.space}/link", {"object": PREFIX + aid, "method": method, "ttl": ttl})
        return {"url": r["url"], "method": method, "expires_in": r.get("expires_in", ttl)}

    async def upload_link(self, aid: str) -> dict[str, Any]:
        return await asyncio.to_thread(self._link, aid, "PUT")

    async def download_link(self, aid: str) -> dict[str, Any]:
        return await asyncio.to_thread(self._link, aid, "GET")

    def _size(self, aid: str) -> int | None:
        url = self._link(aid, "GET", 60)["url"]
        req = urllib.request.Request(url, headers={"Range": "bytes=0-0"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                total = r.headers.get("Content-Range", "").rpartition("/")[2]
                return int(total) if total.isdigit() else int(r.headers.get("Content-Length") or 0)
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                return None
            raise FilesError(f"хранилище ответило {e.code}") from None

    async def size(self, aid: str) -> int | None:
        return await asyncio.to_thread(self._size, aid)

    async def delete(self, aid: str) -> None:
        await asyncio.to_thread(self._call, "DELETE", f"/spaces/{self.space}/objects/{PREFIX}{aid}")
