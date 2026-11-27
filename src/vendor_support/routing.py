"""Which vendor owns an issue and through which channels it reaches them.

routes.yaml:

    vendors:
      - id: 1yes
        default: true            # issues about unknown items land here
        items: [1yes-executor, 1yes-developer]
        channels: [support-telegram]
    channels:
      - id: support-telegram
        gateway: https://gateway.example/messenger   # channel gateway base URL
        operation: messengerSend                       # operationId in the gateway contract
        path: /messages                                # HTTP path of the operation
        token_env: VS_CHANNEL_SUPPORT_TELEGRAM_TOKEN   # bearer token, read from the environment
        params: {channel: telegram, target: support, topic: agent-issues}
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, model_validator


class ChannelRoute(BaseModel):
    id: str
    gateway: str
    operation: str = "messengerSend"
    path: str = "/messages"
    token_env: str | None = None
    # oaf – шлюз канала в облаке 1Yes: вызов /cloud/v1/call/<вендор>/<приложение> подписан узким ключом участника
    # (VS_OAF_KEY, scope calls/<вендор>/<приложение>); bearer – токен из token_env
    auth: str = "bearer"
    params: dict[str, Any] = Field(default_factory=dict)
    # Data class of what we send (x-behavior dataClass). The channel gateway's policy decides whether it may leave.
    data_class: str = "commercial"
    # Free-form issue text may carry anything the reporter typed; logs are never sent to channels.
    include_text: bool = True
    text_limit: int = 1500

    def token(self) -> str | None:
        return os.environ.get(self.token_env) if self.token_env else None


class VendorRoute(BaseModel):
    id: str
    default: bool = False
    items: list[str] = Field(default_factory=list)
    channels: list[str] = Field(default_factory=list)


class Routes(BaseModel):
    vendors: list[VendorRoute] = Field(default_factory=list)
    channels: list[ChannelRoute] = Field(default_factory=list)

    @model_validator(mode="after")
    def _consistent(self) -> Routes:
        if sum(v.default for v in self.vendors) > 1:
            raise ValueError("only one vendor can be default")
        known = {c.id for c in self.channels}
        for vendor in self.vendors:
            missing = [c for c in vendor.channels if c not in known]
            if missing:
                raise ValueError(f"vendor {vendor.id}: unknown channels {missing}")
        return self

    def vendor_for(self, item: str | None) -> VendorRoute:
        if item:
            for vendor in self.vendors:
                if item in vendor.items:
                    return vendor
        for vendor in self.vendors:
            if vendor.default:
                return vendor
        return VendorRoute(id="unrouted")

    def channel(self, channel_id: str) -> ChannelRoute | None:
        return next((c for c in self.channels if c.id == channel_id), None)


def load_routes(path: str) -> Routes:
    gateway = os.environ.get("VS_NOTIFY_GATEWAY", "").strip()
    if gateway:   # один канал уведомлений из манифеста: всё – вендору VS_VENDOR_ID через шлюз канала
        params = {"channel": os.environ.get("VS_NOTIFY_CHANNEL", "telegram"),
                  "target": os.environ.get("VS_NOTIFY_TARGET", "support")}
        if os.environ.get("VS_NOTIFY_TOPIC"):
            params["topic"] = os.environ["VS_NOTIFY_TOPIC"]
        return Routes(vendors=[VendorRoute(id=os.environ.get("VS_VENDOR_ID") or "default", default=True,
                                           channels=["notify"])],
                      channels=[ChannelRoute(id="notify", gateway=gateway, auth=os.environ.get("VS_NOTIFY_AUTH", "oaf"),
                                             data_class=os.environ.get("VS_NOTIFY_CLASS", "commercial"),
                                             params=params)])
    file = Path(path)
    if not file.exists():
        return Routes()
    return Routes.model_validate(yaml.safe_load(file.read_text(encoding="utf-8")) or {})
