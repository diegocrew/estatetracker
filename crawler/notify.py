"""Telegram delivery of the run digest via the Bot API.

Sends one message per run listing that run's new matches, so the digest reaches
your phone without opening the repo. Disabled (a no-op) unless both
TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are set, mirroring the Reporter: the
crawler never fails a run because notification was not configured or the send
failed.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field

import requests

from .projects import STATUS_LABELS
from .report import ProjectUpdate, ReportItem, fmt_price

LOG = logging.getLogger(__name__)

REQUEST_TIMEOUT_S = 30
TELEGRAM_MAX_CHARS = 4096
MAX_LISTINGS_IN_MESSAGE = 20  # keep well under the 4096-char Telegram limit
MAX_PROJECTS_IN_MESSAGE = 20


def _truncate(message: str) -> str:
    if len(message) > TELEGRAM_MAX_CHARS:
        return message[: TELEGRAM_MAX_CHARS - 3] + "..."
    return message


def telegram_message(items: list[ReportItem], date_str: str) -> str:
    """Plain-text message: a header plus one block per flat with a raw URL.

    Raw URLs are used (no HTML/Markdown parse mode) so listing titles never need
    escaping and Telegram still auto-links them.
    """
    header = f"{len(items)} new Bratislava flat(s) - {date_str}"
    lines = [header]
    for item in items[:MAX_LISTINGS_IN_MESSAGE]:
        listing = item.listing
        area = f"{listing.area_m2:g} m2" if listing.area_m2 else "? m2"
        rooms = f"{listing.rooms} rooms" if listing.rooms else "? rooms"
        place = listing.street or listing.district or "?"
        price = fmt_price(listing.price_eur)
        if item.price_change:
            old, new = item.price_change
            price = f"{fmt_price(new)} (was {fmt_price(old)})"
        block = f"\n[{item.score}] {price} | {area} | {rooms} | {place} | {listing.portal}"
        summary = listing.raw_extra.get("summary")
        if summary:
            block += f"\n{summary}"
        block += f"\n{listing.url}"
        lines.append(block)
    overflow = len(items) - MAX_LISTINGS_IN_MESSAGE
    if overflow > 0:
        lines.append(f"\n...and {overflow} more (see the GitHub issue).")
    return _truncate("\n".join(lines))


def telegram_projects_message(updates: list[ProjectUpdate], date_str: str) -> str:
    """Plain-text message for new / re-staged development projects."""
    lines = [f"{len(updates)} development project update(s) - {date_str}"]
    for update in updates[:MAX_PROJECTS_IN_MESSAGE]:
        project = update.project
        place = project.district or "?"
        if update.is_new:
            headline = f"NEW: {project.name} | {place} | {project.status_label}"
        else:
            previous = STATUS_LABELS.get(update.previous_status or "", update.previous_status)
            headline = f"{project.name} | {place} | {previous} -> {project.status_label}"
        lines.append(f"\n{headline}\n{project.url}")
    overflow = len(updates) - MAX_PROJECTS_IN_MESSAGE
    if overflow > 0:
        lines.append(f"\n...and {overflow} more (see the GitHub issue).")
    return _truncate("\n".join(lines))


def telegram_broken_portals_message(broken: list[tuple[str, int]], date_str: str) -> str:
    """Plain-text warning that some portals have stopped returning listings."""
    lines = [f"WARNING: {len(broken)} portal(s) not returning listings - {date_str}"]
    lines += [f"{portal}: 0 listings for {streak} runs in a row" for portal, streak in broken]
    lines.append("You may be missing flats until the scraper is fixed.")
    return _truncate("\n".join(lines))


@dataclass
class TelegramNotifier:
    """Thin Telegram Bot API client; a no-op when unconfigured."""

    token: str = field(default_factory=lambda: os.environ.get("TELEGRAM_BOT_TOKEN", ""))
    chat_id: str = field(default_factory=lambda: os.environ.get("TELEGRAM_CHAT_ID", ""))
    api_root: str = "https://api.telegram.org"
    session: requests.Session = field(default_factory=requests.Session)

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.chat_id)

    def send(self, text: str) -> bool:
        """POST one message; return True on success. Never raises."""
        if not self.enabled:
            LOG.info("Telegram disabled (TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID unset) - skipping")
            return False
        url = f"{self.api_root}/bot{self.token}/sendMessage"
        try:
            response = self.session.post(
                url,
                json={
                    "chat_id": self.chat_id,
                    "text": text,
                    "disable_web_page_preview": True,
                },
                timeout=REQUEST_TIMEOUT_S,
            )
        except requests.RequestException as exc:
            LOG.warning("Telegram send failed: %s", exc)
            return False
        if response.status_code != 200:
            LOG.warning("Telegram send failed: HTTP %s %s",
                        response.status_code, response.text[:300])
            return False
        LOG.info("sent Telegram notification")
        return True

    def notify_digest(self, items: list[ReportItem], date_str: str) -> bool:
        if not items:
            return False
        return self.send(telegram_message(items, date_str))

    def notify_projects(self, updates: list[ProjectUpdate], date_str: str) -> bool:
        if not updates:
            return False
        return self.send(telegram_projects_message(updates, date_str))

    def notify_broken_portals(self, broken: list[tuple[str, int]], date_str: str) -> bool:
        if not broken:
            return False
        return self.send(telegram_broken_portals_message(broken, date_str))
