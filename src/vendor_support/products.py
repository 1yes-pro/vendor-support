"""Проверка обращения по текущей форме продукта: какие поля обязательны, какие значения допустимы."""

from __future__ import annotations

from vendor_support.models import IssueIn, Product


def check_issue(product: Product, issue: IssueIn) -> list[str]:
    """Что не так с обращением по форме продукта; пусто – годится."""
    problems: list[str] = []
    ref = issue.product
    if ref and ref.component and product.components and ref.component not in product.components:
        problems.append(f"component: {ref.component} – нет у {product.name}; есть: {', '.join(product.components)}")
    known = {f.name: f for f in product.fields}
    for name in issue.fields:
        if name not in known:
            problems.append(f"fields.{name}: такого поля нет в форме {product.name}")
    for f in product.fields:
        value = issue.fields.get(f.name, "").strip()
        if not value:
            if f.required:
                problems.append(f"fields.{f.name}: обязательно – {f.label}")
            continue
        if len(value) > f.max_length:
            problems.append(f"fields.{f.name}: длиннее {f.max_length}")
        if f.type == "enum" and value not in f.options:
            problems.append(f"fields.{f.name}: одно из {', '.join(f.options)}")
        if f.type == "bool" and value not in ("true", "false"):
            problems.append(f"fields.{f.name}: true или false")
        if f.type == "number":
            try:
                float(value)
            except ValueError:
                problems.append(f"fields.{f.name}: число")
    return problems
