"""Обезличивание на приёме: секреты и персональные данные вырезаются из обращения до записи.

Что вырезано – отмечается в обращении (`redacted`), само значение не сохраняется нигде."""

from __future__ import annotations

import re
from collections.abc import Callable

Rule = tuple[str, re.Pattern[str], Callable[[re.Match[str]], str]]


def _cut(kind: str) -> Callable[[re.Match[str]], str]:
    return lambda m: f"[вырезано: {kind}]"


def _keep(kind: str) -> Callable[[re.Match[str]], str]:
    return lambda m: f"{m.group(1)}[вырезано: {kind}]"


RULES: list[Rule] = [
    ("ключ", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.S),
     _cut("ключ")),
    ("токен", re.compile(r"\beyJ[\w-]{8,}\.eyJ[\w-]{8,}\.[\w-]{8,}"), _cut("токен")),
    ("токен", re.compile(r"\bbbid1\.[\w-]{8,}\.[\w-]{8,}"), _cut("токен")),
    ("токен", re.compile(r"\b(?:glpat-|glptt-|ghp_|gho_|ghs_|ghu_|github_pat_|xox[abpr]-|sk-ant-|sk-proj-|sk-|"
                         r"AKIA|ASIA|y0_|t1\.|AQVN|ya29\.|ycl_)[A-Za-z0-9_\-.]{12,}"), _cut("токен")),
    ("токен", re.compile(r"(?i)\b((?:bearer|basic|oauth)\s+)[A-Za-z0-9_\-.=+/]{16,}"), _keep("токен")),
    ("пароль", re.compile(r"(://[^/\s:@]{1,100}:)[^@\s/]{1,200}(?=@)"), _keep("пароль")),
    ("пароль", re.compile(r"(?i)\b((?:password|passwd|pwd|пароль|secret|client_secret|api[_-]?key|access[_-]?key|"
                          r"private[_-]?key|token|токен)\b[\"']?\s*[:=]\s*[\"']?)[^\s\"',;]{4,}"), _keep("пароль")),
    ("почта", re.compile(r"\b[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63})*\.[A-Za-zА-Яа-я]{2,24}\b"), _cut("почта")),
    ("телефон", re.compile(r"(?<![\w.+])(?:\+7|8)[\s(-]{0,2}\d{3}[\s)-]{0,2}\d{3}[\s-]?\d{2}[\s-]?\d{2}(?![\w.])"),
     _cut("телефон")),
    ("телефон", re.compile(r"(?<![\w.+])\+\d(?:[\s()-]{0,2}\d){9,14}(?![\w.])"), _cut("телефон")),
]


def redact(value: str, found: set[str]) -> str:
    for kind, pattern, replace in RULES:
        value, n = pattern.subn(replace, value)
        if n:
            found.add(kind)
    return value
