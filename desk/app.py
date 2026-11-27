"""Пульт поддержки – веб-интерфейс к трекеру заявок vendor-support для сотрудников отдела поддержки.

Облако 1Yes пускает сюда только вошедших сотрудников и передаёт X-User-Email. Приложение говорит с трекером по REST
одним токеном (секрет TRACKER_TOKEN) и подписывает каждое действие почтой сотрудника.
Только стандартная библиотека Python.
"""
from __future__ import annotations

import html
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = os.environ.get("BASE_PATH", "")
# Решение «Служба поддержки» в организации: трекер – основное приложение организации, бэкенд пульта (backends в
# webapp.yaml): адрес – в BACKEND_TRACKER, сотрудник – билетом облака X-User-Ticket, токен не нужен.
# Иначе (у поставщика) – трекер по адресу с токеном: внутренним путём облака или публичным.
BACKEND = os.environ.get("BACKEND_TRACKER", "")
TRACKER = BACKEND or os.environ.get("TRACKER_URL") or (
    os.environ.get("OAF_CLOUD_URL", "https://cloud.1yes.pro").rstrip("/") + "/apps/1yes/vendor-support")
TOKEN = os.environ.get("TRACKER_TOKEN", "")
CURRENT = threading.local()   # билет сотрудника текущего запроса – трекеру организации
BUILD = os.environ.get("BUILD", "dev")
HERE = Path(__file__).resolve().parent
ISSUE = re.compile(r"^ri-[0-9a-f]{6,20}$")
MAX_BODY = 64 << 10
LIST_TTL, CARD_TTL, STATS_TTL = 15, 10, 60   # трекер пускает 60 запросов в минуту с адреса – общий кеш на всех
OPEN = ("unverified", "new", "triaged", "in_progress", "waiting_reporter")
ACTIONS = {"status": "status", "tracking": "tracking", "assignee": "assignee", "comments": "comments",
           "duplicate": "duplicate", "reply": "reply", "ask": "ask"}


class TrackerError(Exception):
    def __init__(self, status: int, text: str):
        super().__init__(text)
        self.status, self.text = status, text


def tracker(method: str, path: str, body: dict | None = None, key: str | None = None) -> dict:
    headers = {"Content-Type": "application/json", "User-Agent": "support-desk/1"}
    if BACKEND:   # трекер организации: кто – решает облако по билету; в фоне (без билета) – только чтение
        ticket = getattr(CURRENT, "ticket", "")
        if ticket:
            headers["X-User-Ticket"] = ticket
    elif TOKEN:
        headers["X-Tracker-Token"] = TOKEN
    else:
        raise TrackerError(503, "приложению не задан трекер: backends: [tracker] в webapp.yaml или секрет TRACKER_TOKEN")
    if key:
        headers["Idempotency-Key"] = key
    req = urllib.request.Request(TRACKER + path, method=method, headers=headers,
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            detail = json.load(e).get("detail") or e.reason
        except ValueError:
            detail = e.reason
        raise TrackerError(e.code, str(detail)) from None
    except (urllib.error.URLError, TimeoutError) as e:
        raise TrackerError(502, f"трекер недоступен: {e}") from None


class Cache:
    """Ответы трекера на всех сотрудников: одновременные запросы ждут один вызов, а не идут каждый сам."""

    def __init__(self) -> None:
        self.data: dict[str, tuple[float, dict]] = {}
        self.locks: dict[str, threading.Lock] = {}
        self.guard = threading.Lock()

    STALE = 600   # дольше – ждём свежий ответ, а не показываем старый

    def get(self, key: str, ttl: int, load) -> dict:
        """Свежее – сразу; устаревшее (до 10 минут) – тоже сразу, а свежее подтягиваем в фоне: пользователь не ждёт
        ни трекер, ни его «холодный старт» после простоя."""
        hit = self.data.get(key)
        age = time.time() - hit[0] if hit else None
        if hit and age < ttl:
            return hit[1]
        with self.guard:
            lock = self.locks.setdefault(key, threading.Lock())
        if hit and age < self.STALE:
            if lock.acquire(blocking=False):
                threading.Thread(target=self._refresh, args=(key, load, lock), daemon=True).start()
            return hit[1]
        with lock:
            hit = self.data.get(key)
            if hit and time.time() - hit[0] < ttl:
                return hit[1]
            value = load()
            self.data[key] = (time.time(), value)
            return value

    def _refresh(self, key: str, load, lock: threading.Lock) -> None:
        try:
            self.data[key] = (time.time(), load())
        except Exception as e:   # трекер не ответил – остаётся прежнее, в следующий раз попробуем снова
            print(f"обновление {key}: {e}", flush=True)
        finally:
            lock.release()

    def drop(self, *keys: str) -> None:
        for k in keys:
            self.data.pop(k, None)


CACHE = Cache()


def all_issues() -> list[dict]:
    """Все заявки одним-двумя вызовами: последние 200 и все просроченные (старые тоже)."""
    def load() -> dict:
        latest = tracker("GET", "/v1/tracker/issues?limit=200")["items"]
        overdue = tracker("GET", "/v1/tracker/issues?overdue=true&limit=200")["items"]
        seen = {i["id"] for i in latest}
        return {"items": latest + [i for i in overdue if i["id"] not in seen]}
    return CACHE.get("issues", LIST_TTL, load)["items"]


def queue(items: list[dict], q: dict[str, str], me: str) -> list[dict]:
    name = q.get("queue", "all")
    if name == "overdue":
        items = [i for i in items if (i.get("sla") or {}).get("overdue")]
    elif name == "mine":
        items = [i for i in items if i.get("assignee") == me and i["status"] not in ("closed", "duplicate")]
    elif name == "open":
        items = [i for i in items if i["status"] in OPEN]
    elif name != "all":
        items = [i for i in items if i["status"] == name]
    if q.get("severity"):
        items = [i for i in items if i.get("severity") == q["severity"]]
    if q.get("product"):
        items = [i for i in items if (i.get("product") or {}).get("name") == q["product"]]
    return items


def signed(text: str | None, user: str) -> str | None:
    """Трекер видит один токен – кто сделал, пишем в текст."""
    return f"{text.strip()} — {user}" if text and text.strip() else (f"— {user}" if text is not None else None)


class App(BaseHTTPRequestHandler):
    server_version = "support-desk"

    def user(self) -> str:
        return self.headers.get("X-User-Email") or "неизвестный"

    def send(self, status: int, data: bytes, ctype: str = "application/json; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def json(self, status: int, obj: object) -> None:
        self.send(status, json.dumps(obj, ensure_ascii=False).encode())

    def do_GET(self) -> None:
        CURRENT.ticket = self.headers.get("X-User-Ticket", "")
        u = urllib.parse.urlsplit(self.path)
        if u.path == "/health":
            return self.json(200, {"ok": True, "build": BUILD})
        if u.path in ("/", "/index.html"):
            page = (HERE / "index.html").read_text(encoding="utf-8")
            page = page.replace("{{BASE}}", html.escape(BASE)).replace("{{BUILD}}", html.escape(BUILD))
            return self.send(200, page.encode(), "text/html; charset=utf-8")
        if u.path.startswith("/static/"):   # в облаке статику отдаёт оно само; это – для запуска на своей машине
            f = (HERE / u.path.lstrip("/")).resolve()
            if f.is_file() and (HERE / "static") in f.parents:
                ctype = {".js": "text/javascript", ".css": "text/css"}.get(f.suffix, "application/octet-stream")
                return self.send(200, f.read_bytes(), f"{ctype}; charset=utf-8")
            return self.json(404, {"error": "нет такого файла"})
        try:
            if u.path == "/api/me":
                return self.json(200, {"email": self.user(), "org": urllib.parse.unquote(
                    self.headers.get("X-User-Org", "")), "tracker": bool(BACKEND or TOKEN), "build": BUILD})
            if u.path == "/api/issues":
                q = dict(urllib.parse.parse_qsl(u.query))
                items = all_issues()
                base = queue(items, {**q, "queue": "all"}, self.user())
                counts = {name: len(queue(base, {"queue": name}, self.user())) for name in
                          ("overdue", "unverified", "new", "triaged", "in_progress", "waiting_reporter", "resolved",
                           "mine", "all")}
                products = sorted({(i.get("product") or {}).get("name") for i in items} - {None})
                return self.json(200, {"items": queue(items, q, self.user()), "counts": counts,
                                       "products": products})
            m = re.fullmatch(r"/api/issues/([^/]+)", u.path)
            if m and ISSUE.match(m[1]):
                return self.json(200, CACHE.get(f"card:{m[1]}", CARD_TTL,
                                                lambda: tracker("GET", f"/v1/tracker/issues/{m[1]}")))
            if u.path == "/api/stats":
                q = {k: v for k, v in urllib.parse.parse_qsl(u.query) if k in ("days", "product") and v}
                key = "stats:" + urllib.parse.urlencode(q)
                return self.json(200, CACHE.get(key, STATS_TTL,
                                                lambda: tracker("GET", "/v1/tracker/stats?" + urllib.parse.urlencode(q))))
        except TrackerError as e:
            return self.json(e.status, {"error": e.text})
        self.json(404, {"error": "нет такой страницы"})

    def do_POST(self) -> None:
        CURRENT.ticket = self.headers.get("X-User-Ticket", "")
        u = urllib.parse.urlsplit(self.path)
        m = re.fullmatch(r"/api/issues/([^/]+)/([a-z]+)", u.path)
        if not m or not ISSUE.match(m[1]) or m[2] not in ACTIONS:
            return self.json(404, {"error": "нет такого действия"})
        size = int(self.headers.get("Content-Length") or 0)
        if size > MAX_BODY:
            return self.json(413, {"error": "слишком большой запрос"})
        try:
            body = json.loads(self.rfile.read(size) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self.json(400, {"error": "тело – JSON"})
        issue, action, who = m[1], m[2], self.user()
        key = self.headers.get("Idempotency-Key")
        try:
            if action == "status":
                out = tracker("POST", f"/v1/tracker/issues/{issue}/status",
                              {"status": body.get("status"), "note": signed(body.get("note") or "", who)})
            elif action == "tracking":
                b = {k: body[k] for k in ("severity", "fixed_in", "add_links") if k in body}
                b["note"] = signed(body.get("note") or "", who)
                out = tracker("POST", f"/v1/tracker/issues/{issue}/tracking", b)
            elif action == "assignee":
                out = tracker("POST", f"/v1/tracker/issues/{issue}/assignee", {"assignee": body.get("assignee")})
                tracker("POST", f"/v1/tracker/issues/{issue}/comments",
                        {"text": signed(f"исполнитель: {body.get('assignee') or 'снят'}", who)})
            elif action == "comments":
                out = tracker("POST", f"/v1/tracker/issues/{issue}/comments", {"text": signed(body.get("text"), who)},
                              key)
            elif action == "duplicate":
                out = tracker("POST", f"/v1/tracker/issues/{issue}/duplicate", {"of": body.get("of")})
                tracker("POST", f"/v1/tracker/issues/{issue}/comments", {"text": signed("отмечено дублем", who)})
            else:   # ask / reply – письмо автору обращения: текст подтверждает человек в интерфейсе
                out = tracker("POST", f"/v1/tracker/issues/{issue}/{action}",
                              {"text": body.get("text"), **({"resolve": bool(body.get("resolve"))}
                                                            if action == "reply" else {})}, key)
                tracker("POST", f"/v1/tracker/issues/{issue}/comments",
                        {"text": signed("письмо автору отправлено из пульта", who)})
        except TrackerError as e:
            return self.json(e.status, {"error": e.text})
        finally:
            CACHE.drop("issues", f"card:{issue}")   # следующий взгляд – уже с изменением
        if isinstance(out, dict) and out.get("id") == issue:
            CACHE.data[f"card:{issue}"] = (time.time(), out)
        self.json(200, out)

    def log_message(self, fmt: str, *args: object) -> None:
        print(f"{self.headers.get('X-User-Email', '-') if hasattr(self, 'headers') else '-'} {fmt % args}",
              flush=True)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    print(f"пульт поддержки: 0.0.0.0:{port}{BASE}, трекер {TRACKER}, "
          f"{'бэкенд организации' if BACKEND else 'токен ' + ('есть' if TOKEN else 'нет')}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), App).serve_forever()
