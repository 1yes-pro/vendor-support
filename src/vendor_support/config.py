from __future__ import annotations

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Service settings. Every value comes from the environment (prefix VS_)."""

    model_config = SettingsConfigDict(env_prefix="VS_", env_file=".env", extra="ignore")

    # Режим организации (решение федерации «Служба поддержки»): сервис – основное приложение облака 1Yes своей
    # организации (/g/<организация>/<имя>/). Кто зовёт, решает облако: сотрудники и их агенты приходят с
    # X-User-Email (их пускает публикация приложения), веб-приложения организации – с X-Caller: web:…, открытые пути
    # (public в app.yaml) – с X-OAF-Public: 1. База – YDB, которую облако завело приложению (YDB_*). Поставщик и
    # публичный адрес – из BASE_PATH и PUBLIC_URL облака.
    org: bool = False
    # Операторы трекера и API оператора в режиме организации: почты через запятую; пусто – все, кого пускает облако.
    operators: str = ""
    # Кто меняет правила назначения (кому решать по обращению) в режиме организации: почты через запятую; пусто –
    # любой оператор. Работать в трекере это не ограничивает – только правила.
    assignment_editors: str = ""
    # Shared secret of the edge gateway that authenticates the caller and passes X-Tenant-ID / X-User-ID.
    gateway_token: str = ""
    # Bearer token for the operator API (list issues, change status).
    admin_token: str = ""
    # Сервис размещён в облаке 1Yes: контейнер закрыт, его вызывает только шлюз облака и передаёт проверенного по
    # подписи участника в X-OAF-Caller. Кто из участников может сообщать обращения (шлюз организации, например 1yes)
    # и кто – оператор поддержки. Через запятую; пусто – только токены выше.
    cloud_callers: str = ""
    cloud_admins: str = ""
    # Публичный адрес поддержки (вход облака /apps/<вендор>/<приложение>/, X-OAF-Public: 1): кто пишет – по
    # подтверждению личности для support:<vendor_id>, проверка – у connect.
    vendor_id: str = ""
    connect_urls: str = "https://connect.1yes.pro"
    # Публичный адрес этой поддержки – из него строятся страницы продуктов (support.page) и адрес приёма
    public_url: str = ""
    # Метка сборки: в каждом ответе X-Build; запрос с чужой меткой – 409 (требование облака).
    build: str = Field(default="dev", validation_alias=AliasChoices("VS_BUILD", "BUILD"))
    # Vendor routing and delivery channels, see routes.example.yaml.
    routes_file: str = "routes.yaml"
    # Delivery worker.
    delivery_interval_s: float = 5.0
    delivery_max_attempts: int = 8
    delivery_timeout_s: float = 10.0
    # Хранилище: "ydb" – YDB Serverless (база от шлюза облака: VS_YDB_CLOUD_DATABASE, или VS_YDB_ENDPOINT,
    # VS_YDB_DATABASE, VS_YDB_TOKEN), "memory" – проверки и локальный запуск.
    store: str = "ydb"
    # Вложения: "cloud" – хранилище объектов облака 1Yes (ссылки подписывает шлюз облака по запросу, подписанному
    # узким ключом участника VS_OAF_KEY – секрет приложения), "memory" – проверки, "" – вложения не принимаются.
    files: str = ""
    cloud_url: str = "https://cloud.1yes.pro"
    oaf_participant: str = ""
    oaf_key: str = ""
    space: str = "vendor-support"
    # Ответ автору: «Сообщения» 1Yes, адрес поддержки вендора – токен его агента (секрет VS_MESSAGES_TOKEN)
    messages_url: str = "https://messages.1yes.pro"
    messages_token: str = ""


def org_settings(s: Settings) -> Settings:
    """Режим организации: поставщик – организация из BASE_PATH (/g/<организация>/<имя>), публичный адрес – PUBLIC_URL,
    база – YDB облака, вложения – без хранилища (пока), операторы облака – не нужны."""
    import os

    if not s.org:
        return s
    update: dict = {}
    parts = os.environ.get("BASE_PATH", "").strip("/").split("/")
    if not s.vendor_id and len(parts) >= 2 and parts[0] == "g":
        update["vendor_id"] = parts[1]
    if not s.public_url and os.environ.get("PUBLIC_URL"):
        update["public_url"] = os.environ["PUBLIC_URL"].rstrip("/")
    return s.model_copy(update=update) if update else s
