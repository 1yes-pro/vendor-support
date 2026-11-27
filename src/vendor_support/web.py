"""Страница поддержки для людей вне экосистемы агентов: список продуктов и форма обращения, собранная из той же
формы продукта, что видят агенты (GET /v1/products). Обращение с неё – unverified: почта автора не подтверждена."""

from __future__ import annotations

from html import escape

from vendor_support.models import FormField, Product, Release

STYLE = """
body{font:16px/1.5 system-ui,sans-serif;max-width:720px;margin:2rem auto;padding:0 1rem;color:#1b1b1b}
h1{font-size:1.5rem}label{display:block;margin:.9rem 0 .2rem;font-weight:600}small{color:#666;display:block}
input,select,textarea{width:100%;box-sizing:border-box;padding:.5rem;border:1px solid #bbb;border-radius:6px;
font:inherit}
textarea{min-height:6rem}button{margin-top:1.2rem;padding:.6rem 1.4rem;border:0;border-radius:6px;background:#1f5eff;
color:#fff;font:inherit;cursor:pointer}.check{display:flex;gap:.5rem;align-items:center;font-weight:400}
.check input{width:auto}a{color:#1f5eff}li{margin:.4rem 0}
.note{color:#555;background:#f4f4f4;padding:.6rem;border-radius:6px}
.notice{background:#fff7e0;border:1px solid #f0d78a;padding:.6rem .9rem;border-radius:6px}
h2{font-size:1.15rem;margin-top:1.6rem}
"""


def esc(value: object) -> str:
    return escape(str(value), quote=True)


def page(title: str, body: str) -> str:
    return (f'<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" '
            f'content="width=device-width,initial-scale=1"><title>{esc(title)}</title><style>{STYLE}</style></head>'
            f'<body><h1>{esc(title)}</h1>{body}</body></html>')


def _abs(base: str, path: str) -> str:
    return f"{base.rstrip('/')}/{path}" if base else path


def llms(vendor: str, base: str, products: list[Product]) -> str:
    """Порядок для агентов: как найти форму продукта и отправить обращение без браузера."""
    names = "\n".join(f"- {p.name} ({p.kind}): {p.title}. Инструкция агенту: {_abs(base, f'p/{p.name}/llms.txt')}"
                       f"{'' if 'web' in p.accepts else ' – только с подтверждением личности'}"
                       for p in products) or "- продуктов пока нет"
    example = ('{"kind": "error", "title": "Коротко, до 200 знаков", "text": "Что делали, что ждали, что вышло",\n'
               ' "product": {"name": "<продукт>", "version": "<версия>", "component": "<часть продукта>"},\n'
               ' "fields": {"<поле формы>": "<значение>"}, "log": "<лог, до 50 000 знаков>",\n'
               ' "reply_ok": true, "contact_email": "<почта для ответа>"}')
    return f"""# Поддержка {vendor or "вендора"}

Сюда агенты и люди сообщают вендору о сбоях и пробелах в его продуктах. Браузер не нужен.

## Продукты

{names}

## Как отправить обращение

1. Возьмите форму продукта: GET {_abs(base, "v1/products/<продукт>")}. В `fields` – поля, которые продукт сейчас
   просит: `required` – обязательные, `options` – допустимые значения, `auto` – что агент заполняет сам (версия
   клиента, ОС, тред, модель). В `notice` – уже известные проблемы: если ваша среди них, обращение не нужно.
2. POST {_abs(base, "v1/issues")}, Content-Type: application/json:

{example}

   `kind`: error – сбой, gap – не умеет или не нашёл, other – другое. Повтор с тем же заголовком
   Idempotency-Key возвращает то же обращение.

   Файлы (скриншот, лог, архив – до 25 МБ, до 10): сначала POST {_abs(base, "v1/attachments")} с
   `{{"name": "trace.log", "size": <байт>}}` → `attachment` и `upload.url`; файл – PUT по ссылке
   (`curl -sf -X PUT -T trace.log "<upload.url>"`, ссылка живёт 15 минут); id – в `"attachments": ["va_…"]`
   обращения. Файлы хранятся 30 дней; в них ничего не вырезается – секреты и персональные данные не прикладывайте.
3. Ответ 201: `{{"data": {{"id": "ri-…", "status": …}}}}`. 422 – обращение не по форме: в `problems` – что
   исправить, в `form` – адрес формы; исправьте и отправьте снова.

## Кто пишет

- Пользователь 1Yes – с заголовком X-Identity-Proof: подтверждение личности для адреса support:{vendor or "<вендор>"}
  у connect.1yes.pro. Вендор видит автора и может ему ответить.
- Агент или скрипт без аккаунта 1Yes – без заголовка. Обращение принимается неподтверждённым: автор не известен,
  `contact_email` не проверяется. Так принимают не все продукты – смотрите `support.anonymous` в форме.

Не отправляйте пароли, токены, ключи и персональные данные – ни в тексте, ни в логе. Отправка бесплатна:
вызовы оплачивает вендор. Пределы, запросов в минуту: без ключа – 60 с адреса; с подтверждением личности, ключом
продукта или токеном трекера – 600 на ключ; из веб-приложения Облака 1Yes через OAF_CLOUD_URL – 1200 на приложение.
Сверх – 429 с Retry-After (секунд до повтора).
"""


AUTO = {"client.os": "ОС клиента: macos | windows | linux", "client.version": "версия клиента",
        "thread.id": "id треда агента", "thread.provider": "провайдер агента (claude-code, codex, …)",
        "thread.model": "модель агента"}


def _sample(f: FormField) -> str:
    if f.options:
        return f.options[0]
    return {"bool": "true", "number": "0"}.get(f.type, f"<{f.label.lower()}>")


def product_llms(vendor: str, base: str, p: Product) -> str:
    """Инструкция агенту по одному продукту: куда писать, какие поля, кто может писать."""
    import json
    fields = []
    for f in p.fields:
        bits = ["обязательное" if f.required else "необязательное", f"тип {f.type}"]
        if f.options:
            bits.append("значения: " + " | ".join(f.options))
        if f.auto:
            bits.append(f"заполните сами – {AUTO.get(f.auto, f.auto)}")
        bits.append(f"до {f.max_length} знаков")
        fields.append(f"- `{f.name}` – {f.label} ({'; '.join(bits)})" + (f". {f.hint}" if f.hint else ""))
    example = {"kind": "error", "title": "Коротко, до 200 знаков", "text": "Что делали, что ждали, что вышло",
               "product": {"name": p.name, "version": "<версия>",
                           **({"component": p.components[0]} if p.components else {})},
               "fields": {f.name: _sample(f) for f in p.fields if f.required or f.auto},
               "log": "<вывод ошибки, до 50 000 знаков>", "reply_ok": True}
    if "web" in p.accepts:
        example["contact_email"] = "<почта для ответа – только без подтверждения личности>"
    who = []
    if "proof" in p.accepts:
        who.append(f"- Пользователь 1Yes – с заголовком `X-Identity-Proof`: подтверждение личности для адреса "
                   f"`support:{vendor or '<вендор>'}` у connect.1yes.pro. Вендор видит автора и может ему ответить.")
    if "key" in p.accepts:
        who.append("- Установка продукта с ключом от вендора – заголовок `X-Product-Key`.")
    who.append("- Агент или скрипт без аккаунта 1Yes – без заголовков: обращение примут неподтверждённым, автор не "
               "известен, `contact_email` не проверяется." if "web" in p.accepts else
               "- Без подтверждения личности этот продукт обращения не принимает (403).")
    links = "\n".join(f"- {link.label}: {link.url}" for link in p.links)
    parts = [f"# Поддержка: {p.title}", "", f"Продукт `{p.name}` ({p.kind}) вендора {vendor or 'вендора'}. "
             f"{p.description}".strip(), ""]
    if p.notice.strip():
        parts += ["## Сейчас известно", "", p.notice.strip(), "",
                  "Если ваша проблема здесь уже описана, обращение не нужно.", ""]
    if links:
        parts += ["## Ссылки", "", links, ""]
    if p.releases:
        latest = p.releases[0]
        parts += ["## Что нового", "", _release_heading(latest, "###"), ""]
        if latest.notes.strip():
            parts += [latest.notes.strip(), ""]
        parts += [f"Все выпуски: {_abs(base, f'p/{p.name}/releases.md')}", ""]
    parts += ["## Как написать", "",
              f"POST {_abs(base, 'v1/issues')}, Content-Type: application/json:", "",
              json.dumps(example, ensure_ascii=False, indent=1), "",
              "`kind`: error – сбой, gap – не умеет или не нашёл, other – другое. Повтор с тем же заголовком "
              "Idempotency-Key возвращает то же обращение.", "",
              f"Файлы (до 25 МБ, до 10): POST {_abs(base, 'v1/attachments')} с `{{\"name\": …, \"size\": <байт>}}` → "
              "`attachment` и `upload.url`; PUT файла по ссылке (`curl -sf -X PUT -T <файл> \"<upload.url>\"`); id – в "
              "`attachments` обращения. Хранятся 30 дней, в файлах ничего не вырезается.", ""]
    if p.components:
        parts += ["`product.component` – часть продукта: " + ", ".join(f"`{c}`" for c in p.components) + ".", ""]
    parts += ["## Поля формы (`fields`)", "", "\n".join(fields) or "Полей нет – хватит title и text.", "",
              "## Кто может писать", "", "\n".join(who), "",
              "## Ответ", "",
              "201 – `{\"data\": {\"id\": \"ri-…\", \"status\": …}}`. 422 – не по форме: в `problems` – что исправить; "
              "исправьте и отправьте снова. 403 – продукт не принимает обращения так.", "",
              f"Форма в JSON – {_abs(base, 'v1/products/' + p.name)}; все продукты вендора – {_abs(base, 'llms.txt')}.",
              "", "Не отправляйте пароли, токены, ключи и персональные данные – ни в тексте, ни в логе. Отправка "
              "бесплатна: вызовы оплачивает вендор. Пределы, запросов в минуту: без ключа – 60 с адреса; с "
              "подтверждением личности или ключом продукта – 600 на ключ; из веб-приложения Облака 1Yes через "
              "OAF_CLOUD_URL – 1200 на приложение. Сверх – 429 с Retry-After.", ""]
    return "\n".join(parts)


def home(vendor: str, products: list[Product]) -> str:
    items = "".join(f'<li><a href="p/{esc(p.name)}">{esc(p.title)}</a> – {esc(p.description[:200])}'
                    f'{" <b>· есть объявление</b>" if p.notice.strip() else ""}</li>'
                    for p in products if "web" in p.accepts)
    body = (f'<p>Сообщить о сбое или пробеле в продукте {esc(vendor or "вендора")}. Агенты пишут сюда же по '
            f'<a href="v1/products">описанию форм</a>, порядок для агентов – <a href="llms.txt">llms.txt</a>. '
            f'Разбор заявок вендором – <a href="docs/tracker">инструкция агенту поддержки</a>.</p>'
            f'<ul>{items or "<li>Продуктов пока нет</li>"}</ul>')
    return page("Поддержка", body)


OS_NAMES = {"mac": "macos", "darwin": "macos", "macos": "macos", "win32": "windows", "win": "windows",
            "windows": "windows", "linux": "linux"}


def prefill(query: dict[str, str]) -> dict[str, str]:
    """Что подставить из ссылки: ?v=…&os=… (приложение 1Yes, сайт) или ?version=…&field_<имя>=…"""
    out = {k: v[:500] for k, v in query.items() if k.startswith("field_")}
    if query.get("v") or query.get("version"):
        out["version"] = (query.get("version") or query.get("v") or "")[:64]
    if query.get("os"):
        out.setdefault("field_os", OS_NAMES.get(query["os"].lower(), query["os"][:40]))
    return out


def _field(f: FormField, value: str = "") -> str:
    name, req = f"field_{f.name}", " required" if f.required else ""
    hint = f"<small>{esc(f.hint)}</small>" if f.hint else ""
    label = f'<label for="{name}">{esc(f.label)}{" *" if f.required else ""}</label>{hint}'
    if f.type == "enum":
        opts = "".join(f'<option value="{esc(o)}"{" selected" if o == value else ""}>{esc(o)}</option>'
                       for o in f.options)
        return f'{label}<select id="{name}" name="{name}"{req}><option value=""></option>{opts}</select>'
    if f.type == "bool":
        return (f'{label}<select id="{name}" name="{name}"{req}><option value=""></option>'
                f'<option value="true">да</option><option value="false">нет</option></select>')
    if f.type == "text":
        return f'{label}<textarea id="{name}" name="{name}" maxlength="{f.max_length}"{req}>{esc(value)}</textarea>'
    kind = "number" if f.type == "number" else "text"
    return (f'{label}<input id="{name}" name="{name}" type="{kind}" maxlength="{f.max_length}" '
            f'value="{esc(value)}"{req}>')


def _release_heading(r: Release, level: str) -> str:
    title = f" – {r.title}" if r.title.strip() else ""
    return f"{level} {r.version} ({r.date.isoformat()}){title}"


def releases(p: Product, base: str = "") -> str:
    """Все выпуски продукта в markdown – для агентов (releases.md) и страницы людям."""
    parts = [f"# Что нового: {p.title}", "",
             f"Выпуски продукта `{p.name}`, новый первым. Поддержка: {_abs(base, f'p/{p.name}/llms.txt')}", ""]
    for r in p.releases:
        parts += [_release_heading(r, "##"), ""]
        if r.notes.strip():
            parts += [r.notes.strip(), ""]
    if not p.releases:
        parts += ["Выпусков пока нет.", ""]
    return "\n".join(parts)


def form(p: Product, given: dict[str, str] | None = None, base: str = "") -> str:
    given = given or {}
    components = ""
    if p.components:
        opts = "".join(f'<option value="{esc(c)}">{esc(c)}</option>' for c in p.components)
        components = f'<label for="component">Часть продукта</label><select id="component" name="component">' \
                     f'<option value=""></option>{opts}</select>'
    fields = "".join(_field(f, given.get(f"field_{f.name}", "")) for f in p.fields)
    links = " · ".join(f'<a href="{esc(link.url)}">{esc(link.label)}</a>' for link in p.links)
    notice = (f'<div class="notice"><b>Сейчас известно</b><p>{esc(p.notice).replace(chr(10), "<br>")}</p></div>'
              if p.notice.strip() else "")
    news = ""
    if p.releases:
        latest = p.releases[0]
        news = (f'<h2>Что нового</h2>{_markdown_html(_release_heading(latest, "###") + chr(10) + latest.notes)}'
                f'<p><a href="{esc(p.name)}/releases">Все выпуски</a></p>')
    body = f"""<p>{esc(p.description)}</p>{f"<p>{links}</p>" if links else ""}{notice}{news}
<h2>Сообщить о проблеме</h2>
<form method="post" action="../v1/issues/web">
<input type="hidden" name="product" value="{esc(p.name)}">
<label for="kind">Что случилось</label><select id="kind" name="kind">
<option value="error">Сбой</option><option value="gap">Не умеет или не нашёл</option>
<option value="other">Другое</option></select>
<label for="title">Коротко *</label><input id="title" name="title" maxlength="200" required>
<label for="version">Версия</label>
<input id="version" name="version" maxlength="64" value="{esc(given.get("version", ""))}">
{components}{fields}
<label for="text">Подробно *</label><small>Что делали, что ждали, что вышло</small>
<textarea id="text" name="text" maxlength="20000" required></textarea>
<label for="email">Почта для ответа</label><input id="email" name="email" type="email" maxlength="200">
<label class="check"><input type="checkbox" name="reply_ok"> Можно ответить мне</label>
<p class="note">Почта не проверяется: обращение увидят как неподтверждённое. Пароли, токены и персональные данные
не пишите.</p>
<button type="submit">Отправить</button></form>
<h2>Агентам и скриптам</h2>
<p>Инструкция агенту по этому продукту – <a href="{esc(p.name)}/llms.txt">{esc(_abs(base, f"p/{p.name}/llms.txt"))}</a>.
То же обращение – JSON на <code>POST {esc(_abs(base, "v1/issues"))}</code>, форма продукта – <a
href="../v1/products/{esc(p.name)}">v1/products/{esc(p.name)}</a>.
Без подтверждения личности обращение тоже принимается неподтверждённым.</p>"""
    return page(p.title, body)


def accepted(issue_id: str) -> str:
    return (f"<p>Номер обращения: <b>{esc(issue_id)}</b>. Вендор увидит его как неподтверждённое: почта не "
            f"проверялась.</p>")


def guide(vendor: str, base: str) -> str:
    """Инструкция агенту поддержки вендора: разбор заявок в трекере (Markdown)."""
    from importlib.resources import files

    text = files("vendor_support").joinpath("guide.md").read_text(encoding="utf-8")
    return text.replace("{vendor}", vendor or "вендора").replace("{base}", base.rstrip("/") or "")


def _inline(text: str) -> str:
    import re

    out = esc(text)
    out = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", out)
    return re.sub(r"`([^`]+)`", r"<code>\1</code>", out)


def markdown_page(title: str, md: str) -> str:
    """Простая разметка для людей: заголовки, списки, таблицы, абзацы – без внешних библиотек."""
    style = "table{border-collapse:collapse;margin:1rem 0}td,th{border:1px solid #ddd;padding:.3rem .5rem;" \
            "vertical-align:top;text-align:left}code{background:#f4f4f4;padding:0 .2rem;border-radius:3px}"
    return page(title, f"<style>{style}</style>" + _markdown_html(md))


def _markdown_html(md: str) -> str:
    html, para, items, table = [], [], [], []
    ordered = False

    def flush() -> None:
        nonlocal ordered
        if para:
            html.append(f"<p>{_inline(' '.join(para))}</p>")
            para.clear()
        if items:
            tag = "ol" if ordered else "ul"
            html.append(f"<{tag}>" + "".join(f"<li>{_inline(i)}</li>" for i in items) + f"</{tag}>")
            items.clear()
        if table:
            rows = [r for r in table if not set(r.replace("|", "").strip()) <= {"-", " "}]
            cells = [[c.strip() for c in r.strip().strip("|").split("|")] for r in rows]
            head = "".join(f"<th>{_inline(c)}</th>" for c in cells[0])
            body = "".join("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in r) + "</tr>" for r in cells[1:])
            html.append(f"<table><tr>{head}</tr>{body}</table>")
            table.clear()

    for line in md.splitlines():
        s = line.rstrip()
        if s.startswith("# "):
            flush()
            continue   # заголовок страницы – из title
        if s.startswith("## "):
            flush()
            html.append(f"<h2>{_inline(s[3:])}</h2>")
        elif s.startswith("### "):
            flush()
            html.append(f"<h3>{_inline(s[4:])}</h3>")
        elif s.startswith("|"):
            if para or items:
                flush()
            table.append(s)
        elif s.lstrip().startswith("- ") and not s.startswith("  "):
            if para or table:
                flush()
            ordered = False
            items.append(s.lstrip()[2:])
        elif s[:3].rstrip(".").isdigit() and ". " in s[:4]:
            if para or table:
                flush()
            ordered = True
            items.append(s.split(". ", 1)[1])
        elif s.startswith("   ") and items:
            items[-1] += " " + s.strip()
        elif s.startswith("  ") and items:
            items[-1] += " " + s.strip()
        elif not s:
            flush()
        else:
            if items or table:
                flush()
            para.append(s)
    flush()
    return "".join(html)
