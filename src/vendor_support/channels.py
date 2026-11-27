"""Delivery to the vendor goes only through channel gateways (Agentic Enterprise: the service never talks to
Telegram, MAX or mail directly). A channel is one operation of a gateway contract, by default `messengerSend`."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx

from vendor_support.models import Issue
from vendor_support.routing import ChannelRoute

KIND_LABEL = {"error": "Сбой", "gap": "Не умеет / не нашёл", "other": "Прочее"}


class DeliveryError(Exception):
    def __init__(self, message: str, retry: bool = True) -> None:
        super().__init__(message)
        self.retry = retry


class Sender(Protocol):
    async def send(self, route: ChannelRoute, issue: Issue) -> str: ...


def render(route: ChannelRoute, issue: Issue) -> str:
    who = {"unverified": "автор не подтверждён"}.get(issue.status, f"организация {issue.tenant_id}")
    lines = [
        f"{KIND_LABEL.get(issue.kind, issue.kind)}: {issue.title}",
        f"Обращение {issue.id} · {who}" + (f" · {len(issue.files)} влож." if issue.files else ""),
    ]
    if issue.product:
        lines.append(" · ".join(x for x in (issue.product.name, issue.product.version, issue.product.component) if x))
    if issue.item:
        lines.append(f"Про: {issue.item}")
    if issue.context:
        lines.append(" · ".join(f"{k}: {v}" for k, v in sorted(issue.context.items())))
    if route.include_text:
        text = issue.text if len(issue.text) <= route.text_limit else issue.text[: route.text_limit] + "…"
        lines += ["", text]
    if issue.log:
        lines += ["", f"Лог: {len(issue.log)} знаков – в карточке обращения"]
    return "\n".join(lines)


def oaf_auth(signer: Any, participant: str, method: str, path: str, raw: bytes) -> dict[str, str]:
    """Заголовок OAF-Auth: подпись запроса к шлюзу облака (как у oafcloud.py), путь – с /cloud/v1."""
    doc: dict[str, Any] = {"v": 1, "method": method, "path": path, "participant": participant,
                           "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "nonce": secrets.token_hex(12)}
    if raw:
        doc["body"] = "sha256:" + hashlib.sha256(raw).hexdigest()
    canon = json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    auth = {"doc": doc, "key": signer.fingerprint, "sig": signer.sshsig(canon)}
    packed = json.dumps(auth, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return {"OAF-Auth": base64.urlsafe_b64encode(packed).decode().rstrip("=")}


class GatewaySender:
    """Calls the channel gateway operation over HTTP with an idempotency key, so a retry never posts twice."""

    def __init__(self, client: httpx.AsyncClient, signer: Any = None, participant: str = "") -> None:
        self._client, self._signer, self._participant = client, signer, participant

    async def send(self, route: ChannelRoute, issue: Issue) -> str:
        body: dict[str, Any] = {
            **route.params,
            "text": render(route, issue),
            "dataClass": route.data_class,
            "subject": issue.id,
        }
        headers = {"Idempotency-Key": f"{issue.id}:{route.id}"}
        url = route.gateway.rstrip("/") + route.path
        if route.auth == "oaf":
            if self._signer is None:
                raise DeliveryError(f"{route.id}: нет ключа участника (VS_OAF_KEY) для вызова через облако",
                                    retry=False)
            raw = json.dumps(body, ensure_ascii=False).encode()
            headers.update(oaf_auth(self._signer, self._participant, "POST", urlsplit(url).path, raw))
            headers["Content-Type"] = "application/json"
            try:
                response = await self._client.post(url, content=raw, headers=headers)
            except httpx.HTTPError as error:
                raise DeliveryError(f"{route.operation}: {type(error).__name__}: {error}") from error
            return self._answer(route, response)
        token = route.token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            response = await self._client.post(url, json=body, headers=headers)
        except httpx.HTTPError as error:
            raise DeliveryError(f"{route.operation}: {type(error).__name__}: {error}") from error
        return self._answer(route, response)

    @staticmethod
    def _answer(route: ChannelRoute, response: httpx.Response) -> str:
        if response.status_code in (401, 403):
            # Policy refusal (data class, channel) or bad token: retrying will not help.
            raise DeliveryError(f"{route.operation}: {response.status_code} {response.text[:300]}", retry=False)
        if response.status_code == 422:
            raise DeliveryError(f"{route.operation}: rejected {response.text[:300]}", retry=False)
        if response.status_code >= 400:
            raise DeliveryError(f"{route.operation}: {response.status_code} {response.text[:300]}")
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        data = payload.get("data", payload) if isinstance(payload, dict) else {}
        return str(data.get("id", "")) if isinstance(data, dict) else ""
