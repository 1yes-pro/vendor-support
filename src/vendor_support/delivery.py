"""Outbox: an issue is stored with one pending delivery per vendor channel; the worker sends them with backoff.
A channel failure never loses the issue – it stays in the store with the error on its delivery."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from vendor_support.channels import DeliveryError, Sender
from vendor_support.models import Delivery, Issue
from vendor_support.routing import Routes
from vendor_support.store import Store, now

log = logging.getLogger(__name__)


def backoff(attempts: int) -> timedelta:
    return timedelta(seconds=min(30 * 2 ** max(attempts - 1, 0), 3600))


def plan(routes: Routes, vendor: str) -> list[Delivery]:
    vendor_route = next((v for v in routes.vendors if v.id == vendor), None)
    if vendor_route is None:
        return []
    return [Delivery(channel=c, next_at=now()) for c in vendor_route.channels]


async def deliver_issue(store: Store, routes: Routes, sender: Sender, issue: Issue, max_attempts: int) -> None:
    for index, delivery in enumerate(issue.deliveries):
        if delivery.state != "pending" or delivery.next_at > now():
            continue
        route = routes.channel(delivery.channel)
        delivery = delivery.model_copy()
        delivery.attempts += 1
        if route is None:
            delivery.state, delivery.error = "failed", "channel is not configured"
        else:
            try:
                delivery.ref = await sender.send(route, issue) or None
                delivery.state, delivery.sent_at, delivery.error = "sent", now(), None
            except DeliveryError as error:
                delivery.error = str(error)
                if not error.retry or delivery.attempts >= max_attempts:
                    delivery.state = "failed"
                else:
                    delivery.next_at = now() + backoff(delivery.attempts)
                log.warning("delivery %s/%s attempt %d: %s", issue.id, delivery.channel, delivery.attempts, error)
        await store.save_delivery(issue.id, index, delivery)


async def run_once(store: Store, routes: Routes, sender: Sender, max_attempts: int, batch: int = 50) -> int:
    issues = await store.due_deliveries(batch)
    for issue in issues:
        await deliver_issue(store, routes, sender, issue, max_attempts)
    return len(issues)


async def worker(store: Store, routes: Routes, sender: Sender, interval: float, max_attempts: int) -> None:
    while True:
        try:
            await run_once(store, routes, sender, max_attempts)
        except Exception:  # keep the loop alive; each failure is logged
            log.exception("delivery loop")
        await asyncio.sleep(interval)
