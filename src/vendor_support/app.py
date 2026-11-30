from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs

import httpx
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from vendor_support import delivery, web
from vendor_support import files as vfiles
from vendor_support.channels import GatewaySender, Sender
from vendor_support.config import Settings, org_settings
from vendor_support.identity import ConnectVerifier, IdentityError, IdentityVerifier, Reporter
from vendor_support.models import (
    VENDOR,
    Attachment,
    AttachmentIn,
    FileRef,
    Issue,
    IssueIn,
    IssueStatus,
    IssueStatusIn,
    Product,
    ProductRef,
)
from vendor_support.products import check_issue
from vendor_support.redact import redact
from vendor_support.routing import Routes, load_routes
from vendor_support.store import MemoryStore, Store, new_issue_id, now
from vendor_support.tracker import TOKEN_PREFIX, Messages, MessagesClient, tracker_router

log = logging.getLogger(__name__)
MAX_LIST = 500
EVENT_DELAYS = (1, 2, 4, 8, 16, 32, 64)   # повтор события облаку: ~2 минуты – дольше обновления облака


@dataclass(frozen=True)
class Who:
    """Кто прислал обращение и как это подтверждено."""

    tenant_id: str
    user_id: str
    email: str | None
    way_in: str                       # proof | key | web | cloud | gateway
    key_product: str | None = None    # ключ продукта – только этот продукт


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _ok(data: Any, status_code: int = 200) -> JSONResponse:
    # Envelope {"data": ...} – what bb clients already parse.
    return JSONResponse(content={"data": jsonable_encoder(data)}, status_code=status_code)


async def drop_stale_files(st: Store, fs: vfiles.Files) -> int:
    """Вложения обращений живут RETENTION_DAYS, не приложенные ни к одному обращению – сутки."""
    moment = now()
    n = 0
    for att in await st.stale_attachments(moment - timedelta(days=vfiles.RETENTION_DAYS), moment - timedelta(days=1),
                                          200):
        try:
            await fs.delete(att.id)
            await st.attachment_deleted(att.id)
            n += 1
        except Exception:
            log.exception("удаление вложения %s", att.id)
    return n


async def files_retention(st: Store, fs: vfiles.Files, every_s: float = 3600) -> None:
    while True:
        try:
            await drop_stale_files(st, fs)
        except Exception:
            log.exception("срок хранения вложений")
        await asyncio.sleep(every_s)


def create_app(settings: Settings | None = None, store: Store | None = None,
               routes: Routes | None = None, sender: Sender | None = None,
               run_worker: bool = True, verifier: IdentityVerifier | None = None,
               files: vfiles.Files | None = None, messages: Messages | None = None) -> FastAPI:
    settings = org_settings(settings or Settings())

    def operator(email: str | None) -> bool:
        """Режим организации: оператор – тот, кого пустило облако (и кто в VS_OPERATORS, если список задан)."""
        if not settings.org or not email:
            return False
        allowed = {x.strip().lower() for x in settings.operators.split(",") if x.strip()}
        return not allowed or email.lower() in allowed

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        client: httpx.AsyncClient | None = None
        st = store
        if st is None:
            if settings.store == "memory":
                st = MemoryStore()
            else:
                from vendor_support.ydb_store import ydb_store_from_env

                st = ydb_store_from_env()
        await st.init()
        app.state.store = st
        app.state.routes = routes or load_routes(settings.routes_file)
        if sender is None:
            client = httpx.AsyncClient(timeout=settings.delivery_timeout_s)
            signer = None
            if settings.oaf_key:
                signer = vfiles.Signer(settings.oaf_key)
            app.state.sender = GatewaySender(client, signer, settings.oaf_participant)
        else:
            app.state.sender = sender
        app.state.files = files
        if files is None and settings.files == "memory":
            app.state.files = vfiles.MemoryFiles()
        elif files is None and settings.files == "cloud":
            app.state.files = vfiles.CloudFiles(settings.cloud_url, settings.oaf_participant, settings.oaf_key,
                                                settings.space)
        app.state.messages = messages
        if messages is None and settings.messages_token:
            app.state.msg_http = httpx.AsyncClient()
            app.state.messages = MessagesClient(settings.messages_url, settings.messages_token, app.state.msg_http)
        app.state.verifier = verifier
        if settings.org or (verifier is None and settings.vendor_id):
            app.state.http = httpx.AsyncClient(timeout=15)
        if verifier is None and settings.vendor_id:
            app.state.verifier = ConnectVerifier(settings.connect_urls.split(","), settings.vendor_id, app.state.http)
        tasks = []
        if run_worker:
            tasks.append(asyncio.create_task(delivery.worker(st, app.state.routes, app.state.sender,
                                                             settings.delivery_interval_s,
                                                             settings.delivery_max_attempts)))
            if app.state.files is not None:
                tasks.append(asyncio.create_task(files_retention(st, app.state.files)))
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            if client:
                await client.aclose()
            if hasattr(st, "close"):
                await st.close()
            if getattr(app.state, "http", None):
                await app.state.http.aclose()
            if getattr(app.state, "msg_http", None):
                await app.state.msg_http.aclose()

    app = FastAPI(title="vendor-support", version="0.1.0", lifespan=lifespan)

    def listed(value: str, who: str | None) -> bool:
        return bool(who) and who in {x.strip() for x in value.split(",") if x.strip()}

    @app.middleware("http")
    async def build_label(request: Request, call_next):
        asked = request.headers.get("X-Build")
        if asked and asked != settings.build:
            return JSONResponse({"error": f"сборка {settings.build}, запрошена {asked}"}, status_code=409,
                                headers={"X-Build": settings.build})
        response = await call_next(request)
        response.headers["X-Build"] = settings.build
        return response

    async def gateway_caller(
        request: Request,
        x_oaf_public: str | None = Header(default=None, alias="X-OAF-Public"),
        x_identity_proof: str | None = Header(default=None, alias="X-Identity-Proof", max_length=2048),
        x_oaf_caller: str | None = Header(default=None, alias="X-OAF-Caller"),
        x_gateway_token: str | None = Header(default=None, alias="X-Gateway-Token"),
        x_config_repos_token: str | None = Header(default=None, alias="X-Config-Repos-Token"),
        x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
        x_user_id: str | None = Header(default=None, alias="X-User-ID"),
        x_product_key: str | None = Header(default=None, alias="X-Product-Key", max_length=200),
        x_user_email: str | None = Header(default=None, alias="X-User-Email", max_length=200),
    ) -> Who:
        if x_product_key:
            # сам продукт о себе: ключ, выданный вендором этой установке продукта
            found = await request.app.state.store.key_product(hash_key(x_product_key))
            if not found or found[0].startswith(TOKEN_PREFIX):
                raise HTTPException(status_code=401, detail="Ключ продукта не принят")
            product, label = found
            return Who(f"key:{product}", label, None, "key", product)
        if x_oaf_public == "1":
            # публичный адрес поддержки: только подтверждение личности, заголовкам организации не верим
            verifier = request.app.state.verifier
            if verifier is None:
                raise HTTPException(status_code=503, detail="Публичный приём обращений не настроен")
            if not x_identity_proof:
                # агент или скрипт вне экосистемы: принимаем как неподтверждённое, если продукт это разрешает
                return Who("anonymous", "", None, "anonymous")
            try:
                who: Reporter = await verifier.verify(x_identity_proof)
            except IdentityError as e:
                raise HTTPException(status_code=e.status, detail=str(e)) from None
            return Who(f"user:{who.user_id}", who.user_id, who.email, "proof")
        if settings.org and x_user_email:
            # сотрудник организации или его агент: облако проверило вход и пустило по публикации приложения
            email = x_user_email.lower()
            return Who(f"org:{settings.vendor_id}", email, email, "org")
        if listed(settings.cloud_callers, x_oaf_caller):
            if not x_tenant_id or not x_user_id:
                raise HTTPException(status_code=401, detail="Нет доступа – войдите в аккаунт заново")
            return Who(x_tenant_id, x_user_id, None, "cloud")
        token = x_gateway_token or x_config_repos_token  # second name: header the current edge gateway sends
        if not settings.gateway_token:
            raise HTTPException(status_code=503, detail="Обращения сейчас не принимаются")
        if not token or not hmac.compare_digest(token, settings.gateway_token):
            raise HTTPException(status_code=401, detail="Обращения сейчас не принимаются")
        if not x_tenant_id or not x_user_id:
            raise HTTPException(status_code=401, detail="Нет доступа – войдите в аккаунт заново")
        return Who(x_tenant_id, x_user_id, None, "gateway")

    def admin(authorization: str | None = Header(default=None),
              x_oaf_caller: str | None = Header(default=None, alias="X-OAF-Caller"),
              x_oaf_public: str | None = Header(default=None, alias="X-OAF-Public"),
              x_user_email: str | None = Header(default=None, alias="X-User-Email")) -> None:
        if listed(settings.cloud_admins, x_oaf_caller):
            return
        if x_oaf_public != "1" and operator(x_user_email):
            return
        expected = settings.admin_token
        given = (authorization or "").removeprefix("Bearer ").strip()
        if not expected or not given or not hmac.compare_digest(given, expected):
            raise HTTPException(status_code=401, detail="Нужен токен оператора")

    public = APIRouter()

    async def accept(request: Request, payload: IssueIn, who: Who, idempotency_key: str | None,
                     status: str = "new") -> tuple[Issue, bool]:
        """Проверить по форме продукта и записать. Возвращает обращение и признак «новое»."""
        st: Store = request.app.state.store
        rt: Routes = request.app.state.routes
        if who.way_in == "anonymous":
            status = "unverified"
            who = Who(who.tenant_id, who.user_id, payload.contact_email, who.way_in)
        if who.key_product:
            if payload.product and payload.product.name != who.key_product:
                raise HTTPException(status_code=403,
                                    detail=f"ключ продукта {who.key_product} – не {payload.product.name}")
            if not payload.product:
                payload = payload.model_copy(update={"product": ProductRef(name=who.key_product)})
        if payload.product:
            product = await st.product(payload.product.name)
            if product is None:
                names = [p.name for p in await st.products()]
                raise HTTPException(status_code=422, detail={"error": f"продукта {payload.product.name} нет",
                                                             "products": names})
            way = "web" if status == "unverified" else who.way_in
            if way in ("proof", "key", "web") and way not in product.accepts:
                hint = " без подтверждения личности" if who.way_in == "anonymous" else ""
                raise HTTPException(status_code=403,
                                    detail=f"{product.name} не принимает обращения{hint} ({way})")
            problems = check_issue(product, payload)
            if problems:
                raise HTTPException(status_code=422, detail={
                    "error": "обращение не по форме продукта", "problems": problems,
                    "form": f"/v1/products/{product.name}"})
        if idempotency_key:
            existing = await st.by_idempotency(who.tenant_id, idempotency_key)
            if existing is not None:
                return existing, False
        vendor = rt.vendor_for(payload.item or (payload.product.name if payload.product else None)).id
        if vendor == "unrouted" and settings.vendor_id:
            vendor = settings.vendor_id   # поддержка одного вендора: всё, что пришло, – ему
        owner = product if payload.product and product.vendor and product.vendor != settings.vendor_id else None
        if owner:   # продукт организации: заявка – в её трекер, каналы поставщика её не получают
            vendor = owner.vendor
        files: list[FileRef] = []
        if payload.attachments:
            fs = request.app.state.files
            if fs is None:
                raise HTTPException(status_code=422, detail="вложения здесь не принимаются")
            for aid in dict.fromkeys(payload.attachments):
                att = await st.attachment(aid)
                if att is None or att.tenant_id != who.tenant_id or att.deleted:
                    raise HTTPException(status_code=422, detail=f"вложения {aid} нет – сначала POST /v1/attachments")
                if att.issue_id:
                    raise HTTPException(status_code=422, detail=f"вложение {aid} уже приложено к {att.issue_id}")
                size = await fs.size(aid)
                if size is None:
                    raise HTTPException(status_code=422, detail=f"файл {att.name} ({aid}) не загружен по ссылке")
                if size > vfiles.MAX_FILE:
                    await fs.delete(aid)
                    raise HTTPException(status_code=422, detail=f"файл {att.name} больше 25 МБ – удалён")
                files.append(FileRef(id=aid, name=att.name, size=size))
        found: set[str] = set()
        clean = {"title": redact(payload.title, found), "text": redact(payload.text, found),
                 "log": redact(payload.log, found),
                 "fields": {k: redact(v, found) for k, v in payload.fields.items()},
                 "context": {k: redact(v, found) for k, v in payload.context.items()}}
        payload = payload.model_copy(update=clean)
        issue = Issue(**payload.model_dump(exclude={"contact_email", "attachments"}), redacted=sorted(found),
                      files=files, id=new_issue_id(),
                      vendor=vendor,
                      tenant_id=who.tenant_id,
                      user_id=who.user_id, status=status, created_at=now(),
                      deliveries=[] if owner else delivery.plan(rt, vendor),
                      idempotency_key=idempotency_key, reporter_email=who.email, way_in=who.way_in)
        await st.insert(issue)
        if files:
            await st.bind_attachments([f.id for f in files], issue.id)
        if issue.deliveries and run_worker:
            asyncio.create_task(_deliver_now(request.app, issue))
        if settings.org:   # подписчикам организации (агент разбора) – событие облака
            _in_background(request.app, _app_event(request.app, "issue.created", issue))
        if owner and owner.contact:
            asyncio.create_task(_notify_owner(request.app, owner, issue))
        return issue, True

    async def report_issue(
        payload: IssueIn,
        request: Request,
        who: Who = Depends(gateway_caller),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=200),
    ) -> JSONResponse:
        """Сообщить поставщику о сбое или пробеле. Запись сохраняется сразу; доставка в каналы – отдельно."""
        if who.way_in == "anonymous" and not payload.product:
            raise HTTPException(status_code=422, detail={
                "error": "без подтверждения личности обращение принимается только по продукту: укажите product",
                "products": f"{settings.public_url.rstrip('/')}/v1/products"})
        issue, created = await accept(request, payload, who, idempotency_key)
        data: dict[str, Any] = {"id": issue.id, "status": issue.status}
        if issue.redacted:
            data["redacted"] = issue.redacted
        if issue.status == "unverified":
            data["note"] = ("Принято как неподтверждённое: личность автора и почта не проверялись. "
                            "Пользователи 1Yes пишут с подтверждением – X-Identity-Proof.")
        return _ok(data, status_code=201 if created else 200)

    async def add_attachment(
        body: AttachmentIn, request: Request, who: Who = Depends(gateway_caller),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=200),
    ) -> JSONResponse:
        """Вложение к будущему обращению: ссылка на загрузку (PUT файла), затем id – в attachments обращения."""
        fs = request.app.state.files
        if fs is None:
            raise HTTPException(status_code=503, detail="вложения здесь не принимаются")
        st: Store = request.app.state.store
        aid = ("va_" + hashlib.sha256(f"{who.tenant_id}:{idempotency_key}".encode()).hexdigest()[:16]
               if idempotency_key else vfiles.new_attachment_id())
        att = await st.attachment(aid)
        if att is None:
            att = await st.add_attachment(Attachment(id=aid, tenant_id=who.tenant_id, name=body.name,
                                                     size=body.size, created_at=now()))
        try:
            link = await fs.upload_link(att.id)
        except vfiles.FilesError as e:
            log.warning("ссылка на загрузку: %s", e)
            raise HTTPException(status_code=503, detail="хранилище вложений недоступно – повторите позже") from None
        return _ok({"attachment": att.id, "upload": link,
                    "next": "PUT файла по upload.url (curl -sf -X PUT -T <файл> <url>), затем id – в attachments "
                            "обращения; без обращения файл удаляется через сутки, с обращением – через "
                            f"{vfiles.RETENTION_DAYS} дней"}, status_code=201)

    async def report_web(request: Request) -> HTMLResponse:
        """Веб-форма для тех, кто не в экосистеме: обращение ждёт – unverified, почта автора не подтверждена."""
        form = {k: v[0] for k, v in parse_qs((await request.body()).decode("utf-8", "replace"),
                                              keep_blank_values=True).items()}
        try:
            payload = IssueIn(
                kind=form.get("kind") or "other", title=form.get("title", ""), text=form.get("text", ""),
                reply_ok=form.get("reply_ok") == "on",
                product=ProductRef(name=form["product"], version=form.get("version") or None,
                                   component=form.get("component") or None) if form.get("product") else None,
                fields={k[6:]: v for k, v in form.items() if k.startswith("field_") and v.strip()},
                context={"via": "web"})
        except ValueError as e:
            return HTMLResponse(web.page("Обращение не принято", web.esc(str(e)[:500])), status_code=422)
        email = form.get("email", "").strip()[:200] or None
        try:
            issue, _ = await accept(request, payload, Who("web", "", email, "web"), None, status="unverified")
        except HTTPException as e:
            return HTMLResponse(web.page("Обращение не принято", web.esc(str(e.detail)[:1000])),
                                status_code=e.status_code)
        return HTMLResponse(web.page("Обращение принято", web.accepted(issue.id)), status_code=201)

    def published(p: Product) -> dict:
        """Продукт для клиентов: форма и адреса – страница поддержки для людей и приём для агентов."""
        base = settings.public_url.rstrip("/")
        return {**p.model_dump(mode="json"),
                "support": {"page": f"{base}/p/{p.name}" if "web" in p.accepts else None,
                            "issues": f"{base}/v1/issues", "form": f"{base}/v1/products/{p.name}",
                            "anonymous": "web" in p.accepts, "agents": f"{base}/p/{p.name}/llms.txt",
                            "releases": f"{base}/p/{p.name}/releases.md"}}

    def own(p: Product) -> bool:
        """В общем списке – продукты поставщика; продукты организаций (и его собственной – приложения сотрудников)
        открываются по имени: страница, форма."""
        return not p.vendor

    async def list_products(request: Request) -> dict:
        return {"vendor": settings.vendor_id or None,
                "products": [published(p) for p in await request.app.state.store.products() if own(p)]}

    async def get_product(name: str, request: Request) -> dict:
        product = await request.app.state.store.product(name)
        if product is None:
            raise HTTPException(status_code=404, detail="такого продукта нет")
        return published(product)

    async def llms(request: Request) -> PlainTextResponse:
        return PlainTextResponse(web.llms(settings.vendor_id, settings.public_url,
                                          await request.app.state.store.products()))

    async def product_llms(name: str, request: Request) -> PlainTextResponse:
        product = await request.app.state.store.product(name)
        if product is None:
            raise HTTPException(status_code=404, detail="такого продукта нет")
        return PlainTextResponse(web.product_llms(settings.vendor_id, settings.public_url, product))

    async def product_releases_md(name: str, request: Request) -> PlainTextResponse:
        product = await request.app.state.store.product(name)
        if product is None:
            raise HTTPException(status_code=404, detail="такого продукта нет")
        return PlainTextResponse(web.releases(product, settings.public_url), media_type="text/markdown")

    async def product_releases(name: str, request: Request) -> HTMLResponse:
        product = await request.app.state.store.product(name)
        if product is None:
            return HTMLResponse(web.page("Нет такого продукта", ""), status_code=404)
        md = web.releases(product, settings.public_url)
        return HTMLResponse(web.markdown_page(f"Что нового: {product.title}", md))

    async def guide_md() -> PlainTextResponse:
        return PlainTextResponse(web.guide(settings.vendor_id, settings.public_url), media_type="text/markdown")

    async def guide_html() -> HTMLResponse:
        md = web.guide(settings.vendor_id, settings.public_url)
        return HTMLResponse(web.markdown_page(md.splitlines()[0].lstrip("# "), md))

    async def home(request: Request) -> HTMLResponse:
        products = [p for p in await request.app.state.store.products() if own(p)]
        return HTMLResponse(web.home(settings.vendor_id, products))

    async def product_page(name: str, request: Request) -> HTMLResponse:
        product = await request.app.state.store.product(name)
        if product is None or "web" not in product.accepts:
            return HTMLResponse(web.page("Нет такого продукта", ""), status_code=404)
        return HTMLResponse(web.form(product, web.prefill(dict(request.query_params)), settings.public_url))

    async def _app_event(app: FastAPI, kind: str, issue: Issue) -> None:
        """Событие облака организации (<приложение>/<kind>): кто подписан – например, фоновый агент разбора. Только
        поля для выбора и ключа; содержимое агент берёт в трекере. Облако при обновлении недоступно до минуты –
        повторяем в фоне, пока не ответит; id события – то же событие при повторе, второго разбора нет."""
        import os

        cloud = os.environ.get("OAF_CLOUD_URL")
        if not cloud:
            return
        data = {"id": issue.id, "title": issue.title, "kind": issue.kind, "status": issue.status,
                "product": issue.product.name if issue.product else None, "item": issue.item,
                "way_in": issue.way_in}
        body = {"type": kind, "id": f"{kind}:{issue.id}", "subject": issue.id, "data": data}
        client = getattr(app.state, "http", None) or httpx.AsyncClient(timeout=10)
        delays = getattr(app.state, "event_delays", EVENT_DELAYS)
        for attempt in range(len(delays) + 1):
            try:
                r = await client.post(f"{cloud.rstrip('/')}/cloud/v1/app-events", json=body, timeout=10)
                if r.status_code < 300:
                    return
                if r.status_code < 500 and r.status_code != 429:   # отказ по сути – повтор не поможет
                    log.warning("событие %s %s: облако ответило %s", kind, issue.id, r.status_code)
                    return
                why = f"облако ответило {r.status_code}"
            except httpx.HTTPError as e:
                why = type(e).__name__
            if attempt == len(delays):
                log.error("событие %s %s не доставлено за %s попыток: %s", kind, issue.id, attempt + 1, why)
                return
            await asyncio.sleep(delays[attempt])

    def _in_background(app: FastAPI, coro: Any) -> None:
        """Фоновая задача со ссылкой (иначе сборщик мусора может снять её до конца повторов)."""
        tasks = app.state.__dict__.setdefault("background", set())
        task = asyncio.create_task(coro)
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async def _notify_owner(app: FastAPI, product: Product, issue: Issue) -> None:
        """Автору продукта организации – о новой заявке в «Сообщения»: что, от кого и где разбирать."""
        messages = getattr(app.state, "messages", None)
        if messages is None or not product.contact:
            return
        base = settings.public_url.rstrip("/")
        text = (f"Новая заявка {issue.id} по «{product.title}»: {issue.title}\n"
                f"Вид: {issue.kind}. Автор: {issue.reporter_email or 'не подтверждён'}.\n"
                f"Разобрать – трекер вашей организации ({base}/docs/tracker.md, токен – `oafapp.py support "
                f"{product.name.removeprefix(product.vendor + '-') if product.vendor else product.name}`).")
        try:
            await messages.send(product.contact, text, f"vs-new-{issue.id}")
        except Exception:
            log.exception("notify owner of %s", issue.id)

    async def _deliver_now(app: FastAPI, issue: Issue) -> None:
        try:
            await delivery.deliver_issue(app.state.store, app.state.routes, app.state.sender, issue,
                                         settings.delivery_max_attempts)
        except Exception:
            log.exception("immediate delivery of %s", issue.id)

    public.add_api_route("/v1/issues", report_issue, methods=["POST"], operation_id="reportIssue")
    public.add_api_route("/v1/issues/web", report_web, methods=["POST"], include_in_schema=False)
    public.add_api_route("/v1/attachments", add_attachment, methods=["POST"], operation_id="addAttachment")
    public.add_api_route("/v1/products", list_products, methods=["GET"], operation_id="listProducts")
    public.add_api_route("/v1/products/{name}", get_product, methods=["GET"], operation_id="getProduct")
    public.add_api_route("/", home, methods=["GET"], include_in_schema=False)
    public.add_api_route("/llms.txt", llms, methods=["GET"], include_in_schema=False)
    public.add_api_route("/docs/tracker.md", guide_md, methods=["GET"], include_in_schema=False)
    public.add_api_route("/docs/tracker", guide_html, methods=["GET"], include_in_schema=False)
    public.add_api_route("/p/{name}/llms.txt", product_llms, methods=["GET"], include_in_schema=False)
    public.add_api_route("/p/{name}/releases.md", product_releases_md, methods=["GET"], include_in_schema=False)
    public.add_api_route("/p/{name}/releases", product_releases, methods=["GET"], include_in_schema=False)
    public.add_api_route("/p/{name}", product_page, methods=["GET"], include_in_schema=False)
    # Path the bb plugin reaches today through the edge gateway (/api/catalog/issues -> /api/v1/catalog/issues).
    public.add_api_route("/api/v1/catalog/issues", report_issue, methods=["POST"], include_in_schema=False)

    ops = APIRouter(prefix="/v1/admin", dependencies=[Depends(admin)])

    @ops.get("/issues", operation_id="adminListIssues")
    async def list_issues(
        request: Request,
        status: IssueStatus | None = Query(default=None),
        vendor: str | None = Query(default=None, max_length=64),
        limit: int = Query(default=200, ge=1, le=MAX_LIST),
    ) -> dict:
        issues = await request.app.state.store.list(status, vendor, limit)
        return {"items": [i.view() for i in issues]}

    @ops.get("/issues/{issue_id}", operation_id="adminGetIssue")
    async def get_issue(issue_id: str, request: Request) -> dict:
        issue = await request.app.state.store.get(issue_id)
        if issue is None:
            raise HTTPException(status_code=404, detail="такого обращения нет")
        return issue.view()

    @ops.patch("/issues/{issue_id}", operation_id="adminSetIssueStatus")
    async def set_status(issue_id: str, payload: IssueStatusIn, request: Request) -> dict:
        issue = await request.app.state.store.set_status(issue_id, payload.status)
        if issue is None:
            raise HTTPException(status_code=404, detail="такого обращения нет")
        return issue.view()

    @ops.post("/issues/{issue_id}/deliver", operation_id="adminDeliverIssue")
    async def deliver(issue_id: str, request: Request) -> dict:
        """Доставить обращение в каналы вендора, куда оно ещё не ушло: обращения до подключения канала, упавшие
        доставки. Уже отправленное второй раз не уходит (ключ идемпотентности у шлюза канала)."""
        st: Store = request.app.state.store
        issue = await st.get(issue_id)
        if issue is None:
            raise HTTPException(status_code=404, detail="такого обращения нет")
        sent = {d.channel for d in issue.deliveries if d.state == "sent"}
        fresh = [d for d in delivery.plan(request.app.state.routes, issue.vendor) if d.channel not in sent]
        kept = [d for d in issue.deliveries if d.state == "sent"]
        for index, d in enumerate(kept + fresh):
            await st.save_delivery(issue.id, index, d)
        issue = await st.get(issue_id)
        await delivery.deliver_issue(st, request.app.state.routes, request.app.state.sender, issue,
                                     settings.delivery_max_attempts)
        return (await st.get(issue_id)).view()

    @ops.get("/products", operation_id="adminListProducts")
    async def admin_products(request: Request) -> dict:
        return {"products": [p.model_dump(mode="json") for p in await request.app.state.store.products()]}

    @ops.put("/products/{name}", operation_id="putProduct")
    async def put_product(name: str, product: Product, request: Request) -> dict:
        if product.name != name:
            raise HTTPException(status_code=422, detail="имя в пути и в теле расходятся")
        return (await request.app.state.store.put_product(product)).model_dump(mode="json")

    @ops.delete("/products/{name}", operation_id="deleteProduct")
    async def delete_product(name: str, request: Request) -> dict:
        if not await request.app.state.store.delete_product(name):
            raise HTTPException(status_code=404, detail="такого продукта нет")
        return {"deleted": name}

    @ops.post("/products/{name}/keys", operation_id="addProductKey")
    async def add_key(name: str, request: Request, label: str = Query(min_length=1, max_length=120)) -> dict:
        """Ключ установки продукта: продукт сам сообщает о себе (X-Product-Key). Ключ показывается один раз."""
        if await request.app.state.store.product(name) is None:
            raise HTTPException(status_code=404, detail="такого продукта нет")
        key = "vsk_" + secrets.token_urlsafe(32)
        await request.app.state.store.add_key(hash_key(key), name, label)
        return {"product": name, "label": label, "key": key, "id": hash_key(key)[:12]}

    @ops.get("/products/{name}/keys", operation_id="listProductKeys")
    async def list_keys(name: str, request: Request) -> dict:
        return {"keys": jsonable_encoder(await request.app.state.store.keys(name))}

    @ops.delete("/products/{name}/keys/{key_id}", operation_id="revokeProductKey")
    async def revoke_key(name: str, key_id: str, request: Request) -> dict:
        if not await request.app.state.store.revoke_key(name, key_id):
            raise HTTPException(status_code=404, detail="такого ключа нет")
        return {"revoked": key_id}

    @app.get("/health", include_in_schema=False)
    async def health() -> dict:
        return {"ok": True}

    @ops.post("/tracker/tokens", operation_id="adminAddTrackerToken", status_code=201)
    async def add_tracker_token(request: Request, label: str = Query(min_length=1, max_length=120),
                                vendor: str | None = Query(default=None, pattern=VENDOR)) -> dict:
        """Токен трекера для агента или человека поставщика – или организации (vendor): видны только её заявки.
        Показывается один раз, хранится только хеш."""
        key = "vst_" + secrets.token_urlsafe(32)
        await request.app.state.store.add_key(hash_key(key), TOKEN_PREFIX + (vendor or settings.vendor_id), label)
        return {"key": key, "label": label, "vendor": vendor or settings.vendor_id, "id": hash_key(key)[:12],
                "header": "X-Tracker-Token"}

    @ops.get("/tracker/tokens", operation_id="adminListTrackerTokens")
    async def list_tracker_tokens(request: Request, vendor: str | None = Query(default=None, pattern=VENDOR)) -> dict:
        return {"tokens": await request.app.state.store.keys(TOKEN_PREFIX + (vendor or settings.vendor_id))}

    @ops.delete("/tracker/tokens/{key_id}", operation_id="adminRevokeTrackerToken")
    async def revoke_tracker_token(key_id: str, request: Request,
                                   vendor: str | None = Query(default=None, pattern=VENDOR)) -> dict:
        if not await request.app.state.store.revoke_key(TOKEN_PREFIX + (vendor or settings.vendor_id), key_id):
            raise HTTPException(status_code=404, detail="такого токена нет")
        return {"revoked": key_id}

    app.include_router(public)
    app.include_router(ops)
    app.include_router(tracker_router(settings.vendor_id, {x.strip() for x in settings.cloud_admins.split(",")
                                                          if x.strip()}, settings.build, hash_key,
                                      operator if settings.org else None, settings.admin_token,
                                      {x.strip().lower() for x in settings.assignment_editors.split(",") if x.strip()}))
    return app


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO)
    import os

    uvicorn.run(create_app(), host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))


if __name__ == "__main__":
    main()
