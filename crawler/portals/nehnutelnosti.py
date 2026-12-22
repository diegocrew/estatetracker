"""nehnutelnosti.sk - largest Slovak real estate portal.

The current frontend uses generated CSS classes, so cards are located by
structure: an ``h2`` title whose enclosing block links to exactly one
``/detail/<id>/<slug>`` page. Inside it, short ``p`` elements carry the
locality, flat type, area and price. The older ``div.advertisement-item``
markup and a bare detail-link harvest are kept as fallbacks. City and
transaction are filtered server-side through the URL path; price/area limits
are applied later by the rules engine.
"""

from __future__ import annotations

import re

from bs4 import BeautifulSoup, Tag

from ..models import (
    Listing,
    detect_balcony,
    make_listing_id,
    parse_area,
    parse_condition,
    parse_floor,
    parse_price,
    parse_rooms,
)
from .base import MAX_PAGES, BasePortal, mine_price_text, split_locality

PORTAL_NAME = "nehnutelnosti"
BASE_URL = "https://www.nehnutelnosti.sk"

# Current IDs are alphanumeric codes ("/detail/JuLPpi2RcJy/slug"); older URLs
# ended in a numeric ID.
_CODE_ID_RE = re.compile(r"/detail/(Ju[\w-]{6,})(?:[/?#]|$)")
_NUMERIC_ID_RE = re.compile(r"/detail/[^\s\"']*?(\d{5,})")
_AREA_ONLY_RE = re.compile(r"\d+(?:[.,]\d+)?\s*m²")
_MAX_TYPE_CHARS = 40  # "4 izbový byt" - keeps descriptions from matching


def _detail_id(href: str) -> str | None:
    match = _CODE_ID_RE.search(href) or _NUMERIC_ID_RE.search(href)
    return match.group(1) if match else None


def build_search_url(rules: dict, page: int) -> str:
    city = (rules.get("search") or {}).get("city", "Bratislava").lower()
    url = f"{BASE_URL}/vysledky/byty/{city}/predaj"
    if page > 1:
        url += f"?page={page}"
    return url


def _card_text(card: Tag, selector: str) -> str:
    node = card.select_one(selector)
    return node.get_text(" ", strip=True) if node else ""


def _enclosing_card(heading: Tag) -> tuple[Tag, str, str] | None:
    """(card, detail href, id) for the largest block around ``heading`` that
    links to exactly one listing, or None when the heading is not in a card."""
    found: tuple[Tag, str, str] | None = None
    for node in heading.parents:
        links = {
            raw_id: str(a["href"])
            for a in node.select('a[href*="/detail/"]')
            if (raw_id := _detail_id(str(a["href"])))
        }
        if len(links) > 1:
            break
        for raw_id, href in links.items():
            found = (node, href, raw_id)
    return found


def _parse_heading_cards(soup: BeautifulSoup) -> list[Listing]:
    """Parse the current frontend's cards (see module docstring)."""
    listings: list[Listing] = []
    seen: set[str] = set()
    for heading in soup.select("h2"):
        try:
            located = _enclosing_card(heading)
            title = heading.get_text(" ", strip=True)
            if located is None or not title:
                continue
            card, href, raw_id = located
            if raw_id in seen:
                continue
            seen.add(raw_id)
            url = (BASE_URL + href if href.startswith("/") else href).split("?")[0]
            texts = [p.get_text(" ", strip=True) for p in card.select("p")]
            locality = next((t for t in texts if ", okres " in t or t.startswith("okres ")), "")
            flat_type = next(
                (t for t in texts if len(t) <= _MAX_TYPE_CHARS and parse_rooms(t)), ""
            )
            area = next((t for t in texts if _AREA_ONLY_RE.fullmatch(t)), "")
            price = next((t for t in texts if t.endswith("€")), "")
            description = max(texts, key=len, default="")
            street, district = split_locality(locality)
            haystack = f"{title} {description}"
            listings.append(
                Listing(
                    id=make_listing_id(PORTAL_NAME, raw_id, url),
                    portal=PORTAL_NAME,
                    url=url,
                    title=title,
                    price_eur=parse_price(price),
                    area_m2=parse_area(area) or parse_area(title),
                    rooms=parse_rooms(flat_type) or parse_rooms(title),
                    street=street,
                    district=district,
                    floor=parse_floor(haystack),
                    condition=parse_condition(haystack),
                    balcony=detect_balcony(haystack),
                    description_snippet=description,
                    raw_extra={"locality": locality, "info": f"{flat_type} {area}".strip()},
                )
            )
        except Exception:
            continue
    return listings


def _parse_detail_links(soup: BeautifulSoup) -> list[Listing]:
    """Markup-agnostic last resort when no card structure is recognized.

    Instead of selectors this harvests ``/detail/…<id>`` links and mines the nearest
    ancestor whose text contains a price. Extraction is best-effort; anything
    unusable is discarded by the phantom guard in main.py.
    """
    listings: list[Listing] = []
    seen: set[str] = set()
    for link in soup.select('a[href*="/detail/"]'):
        href = str(link.get("href") or "")
        raw_id = _detail_id(href)
        if not raw_id:
            continue
        url = (BASE_URL + href if href.startswith("/") else href).split("?")[0]
        if url in seen:
            continue
        seen.add(url)
        text = mine_price_text(link)
        title = link.get_text(" ", strip=True) or text[:100]
        if not title:
            continue
        haystack = f"{title} {text}"
        listings.append(
            Listing(
                id=make_listing_id(PORTAL_NAME, raw_id, url),
                portal=PORTAL_NAME,
                url=url,
                title=title,
                price_eur=parse_price(text) if "€" in text else None,
                area_m2=parse_area(haystack),
                rooms=parse_rooms(haystack),
                floor=parse_floor(haystack),
                condition=parse_condition(haystack),
                balcony=detect_balcony(haystack),
                description_snippet=text,
                raw_extra={"parser": "detail-link-fallback"},
            )
        )
    return listings


def parse_search_page(html: str) -> list[Listing]:
    soup = BeautifulSoup(html, "lxml")
    listings: list[Listing] = []
    for card in soup.select("div.advertisement-item"):
        try:
            link = card.select_one("h2 a[href]") or card.select_one("a[href]")
            if link is None:
                continue
            url = str(link["href"])
            if url.startswith("/"):
                url = BASE_URL + url
            title = link.get_text(" ", strip=True)
            raw_id = card.get("data-id")
            info = _card_text(card, ".advertisement-item--content__info")
            description = _card_text(card, ".advertisement-item--content__description") or info
            locality = _card_text(card, ".advertisement-item--content__locality")
            street, district = split_locality(locality)
            haystack = f"{title} {info} {description}"
            listings.append(
                Listing(
                    id=make_listing_id(PORTAL_NAME, str(raw_id) if raw_id else None, url),
                    portal=PORTAL_NAME,
                    url=url,
                    title=title,
                    price_eur=parse_price(_card_text(card, ".advertisement-item--content__price")),
                    area_m2=parse_area(info) or parse_area(title),
                    rooms=parse_rooms(haystack),
                    street=street,
                    district=district,
                    floor=parse_floor(haystack),
                    condition=parse_condition(haystack),
                    balcony=detect_balcony(haystack),
                    description_snippet=description,
                    raw_extra={"locality": locality, "info": info},
                )
            )
        except Exception:
            continue
    return listings or _parse_heading_cards(soup) or _parse_detail_links(soup)


class NehnutelnostiPortal(BasePortal):
    name = PORTAL_NAME
    base_url = BASE_URL

    def fetch(self, rules: dict) -> list[Listing]:
        listings: list[Listing] = []
        seen_ids: set[str] = set()
        for page in range(1, MAX_PAGES + 1):
            page_listings = parse_search_page(self.get(build_search_url(rules, page)))
            new = [ls for ls in page_listings if ls.id not in seen_ids]
            if not new:
                break
            seen_ids.update(ls.id for ls in new)
            listings.extend(new)
        return listings
