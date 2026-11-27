"""Кто пишет в поддержку по публичному адресу: подтверждение личности экосистемы агентов.

В 1Yes его выдаёт connect (`POST /api/ai/identity-proof {audience: "support:<вендор>"}`) – клиенту агента, а
поддержка проверяет его у того же connect (`POST /api/identity/verify`) и получает почту и id пользователя. Токенов
1Yes поддержка не получает, а подтверждение для неё не годится ни для 1Yes API, ни для поддержки другого вендора.
Другая экосистема подставляет свой `IdentityVerifier`.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Protocol

import httpx


@dataclass(frozen=True)
class Reporter:
    email: str
    user_id: str


class IdentityError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class IdentityVerifier(Protocol):
    async def verify(self, proof: str) -> Reporter: ...


def proof_audience(proof: str) -> str | None:
    """Получатель из полезной части bbid1.<payload>.<sig> – чтобы сразу отказать чужому; подпись проверяет connect."""
    try:
        payload = proof.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))).get("audience")
    except (IndexError, ValueError, AttributeError):
        return None


class ConnectVerifier:
    def __init__(self, connect_urls: list[str], vendor: str, client: httpx.AsyncClient) -> None:
        self.urls = [u.rstrip("/") for u in connect_urls if u.strip()]
        self.audience = f"support:{vendor}"
        self.client = client

    async def verify(self, proof: str) -> Reporter:
        if proof_audience(proof) != self.audience:
            raise IdentityError(401, f"подтверждение выдано не для {self.audience}")
        last = IdentityError(500, "не задан адрес проверки подтверждений (VS_CONNECT_URLS)")
        for base in self.urls:   # боевой и тестовый контур: подтверждение принимает выдавший
            try:
                r = await self.client.post(f"{base}/api/identity/verify",
                                           json={"audience": self.audience, "proof": proof}, timeout=15)
            except httpx.HTTPError as e:
                last = IdentityError(502, f"проверка подтверждения недоступна: {type(e).__name__}")
                continue
            if r.status_code == 200:
                data = r.json()
                email, user_id = str(data.get("email", "")).lower(), str(data.get("userId", ""))
                if "@" not in email or not user_id:
                    raise IdentityError(401, "подтверждение без почты или пользователя")
                return Reporter(email=email, user_id=user_id)
            last = IdentityError(429, "проверка просит подождать") if r.status_code == 429 else \
                IdentityError(401, "подтверждение не принято")
        raise last
