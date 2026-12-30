#!/usr/bin/env python3
"""
Single-run monitor for:
1) IMAP email inbox
2) Google Sheets rows

If configured city keywords are matched, sends alerts via Telegram
(or Twilio if Telegram is disabled).
Designed to be run on a cadence (e.g., every 10 minutes) via Task Scheduler/cron.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import csv
import io
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from email.header import decode_header, make_header
from email.message import Message
from email.utils import parseaddr, parsedate_to_datetime
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

import imaplib
import yaml
from bs4 import BeautifulSoup
from pypdf.errors import PdfReadError

from cloud_cma import (
    CLOUD_CMA_PARSER_VERSION,
    CloudCmaReportTooLarge,
    download_cloud_cma_pdf,
    parse_cloud_cma_pdf,
    request_quick_cma,
)
from cloud_cma_callback import callback_delivery_url, delete_result, fetch_result
from deal_screening import (
    extract_deal_facts,
    format_screening_result,
    normalize_address_key,
    screen_deal,
)
from valuation import (
    ValuationResult,
    calculate_comp_valuation,
    pending_valuation,
    unavailable_valuation,
)


UTC = timezone.utc
PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)


@dataclass
class AlertItem:
    source: str
    item_id: str
    title: str
    body: str
    city: str
    notify: bool = True
    metrics_source: str = "other"


@dataclass
class PropertyDeal:
    city: str
    address: str
    price: str
    details_url: str
    image_url: str
    summary: str
    mls_number: str = ""


ADDRESS_RE = re.compile(
    r"(?<![$,\d])\b\d{1,6}\s+[^,\n]+,\s*[A-Za-z .#'-]+,\s*[A-Z]{2}(?:\s+\d{5}(?:-\d{4})?)?\b"
)
ADDRESS_FLEX_RE = re.compile(
    r"(?<![$,\d])\b\d{1,6}\s+[A-Za-z0-9 .#'/-]{2,100}?(?:,\s*|\s+)[A-Za-z .'-]{2,40}(?:,\s*|\s+)[A-Z]{2}(?:\s+\d{5}(?:-\d{4})?)?\b"
)
ASK_PRICE_LABELS = (
    "all-in price",
    "wholesale price",
    "asking price",
    "ask price",
    "purchase price",
    "contract price",
    "cash price",
    "sale price",
    "price",
)
ASK_MONEY_RE = r"\$\s*[0-9][0-9,]*(?:\.[0-9]{1,2})?\s*[kKmM]?"
PLAIN_PRICE_RE = re.compile(
    rf"\b(?:{'|'.join(re.escape(label) for label in ASK_PRICE_LABELS)})"
    rf"\s*:\s*(?P<amount>{ASK_MONEY_RE})",
    flags=re.IGNORECASE,
)
URL_RE = re.compile(r"https?://[^\s\])>]+", flags=re.IGNORECASE)

FLEXMLS_SENDER = "listingupdates@flexmail.flexmls.com"
FLEXMLS_STREET_PATTERN = r"[0-9]{1,6}[ \t]+\S[^\r\n]*"
FLEXMLS_LOCALITY_PATTERN = (
    r"(?P<locality>(?P<city>[A-Za-z][A-Za-z .'-]*),[ \t]*[A-Z]{2}"
    r"[ \t]+[0-9]{5}(?:-[0-9]{4})?)"
)
FLEXMLS_HTML_LOCATION_RE = re.compile(
    rf"{FLEXMLS_LOCALITY_PATTERN}\s*\u2022\s*(?:MLS\s*)?#\s*(?P<mls_number>[0-9]+)",
    flags=re.IGNORECASE,
)
FLEXMLS_TEXT_CARD_RE = re.compile(
    rf"^[ \t]*(?P<price>{ASK_MONEY_RE})[ \t]*\r?\n"
    rf"[ \t]*(?P<street>{FLEXMLS_STREET_PATTERN}),[ \t]*{FLEXMLS_LOCALITY_PATTERN}[ \t]*\r?\n"
    r"[ \t]*[^\r\n]+?[ \t]+-[ \t]+MLS[ \t]*#[ \t]*(?P<mls_number>[0-9]+)[ \t]*(?=\r?$)"
    r"(?:\s+Follow this link to view the listing in flexmls:[ \t]*(?P<link>https?://[^\s<>]+))?",
    flags=re.MULTILINE | re.IGNORECASE,
)


def load_yaml(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"seen": []}
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    data.setdefault("seen", [])
    return data


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def _ask_amount_in_dollars(value: str) -> int | None:
    match = re.fullmatch(
        r"\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)\s*([kKmM]?)",
        normalize_text(value),
    )
    if not match:
        return None
    amount = float(match.group(1).replace(",", ""))
    suffix = match.group(2).lower()
    if suffix == "k":
        amount *= 1_000
    elif suffix == "m":
        amount *= 1_000_000
    return round(amount)


def _is_plausible_ask_amount(value: str, trailing: str = "") -> bool:
    if re.match(
        r"\s*(?:/|per\s+)(?:sf|sq\.?\s*ft\.?|sqft|month|mo)\b",
        trailing,
        flags=re.IGNORECASE,
    ):
        return False
    amount_in_dollars = _ask_amount_in_dollars(value)
    return amount_in_dollars is not None and amount_in_dollars >= 10_000


def extract_ask_price(text: str) -> str:
    """Extract a plausible whole-property ask, never a unit price or small fee."""
    normalized = normalize_text(text)
    for label in ASK_PRICE_LABELS:
        pattern = re.compile(
            rf"\b{re.escape(label)}\s*:\s*(?P<amount>{ASK_MONEY_RE})",
            flags=re.IGNORECASE,
        )
        for match in pattern.finditer(normalized):
            trailing = normalized[match.end() : match.end() + 30]
            amount = normalize_text(match.group("amount"))
            if _is_plausible_ask_amount(amount, trailing):
                return amount
    return ""


def is_bad_local_proxy(value: str) -> bool:
    proxy = normalize_text(value).lower()
    return proxy in {
        "http://127.0.0.1:9",
        "https://127.0.0.1:9",
        "http://localhost:9",
        "https://localhost:9",
    }


@contextmanager
def bypass_invalid_local_proxies():
    removed: dict[str, str] = {}
    try:
        for key in PROXY_ENV_KEYS:
            value = os.environ.get(key)
            if value and is_bad_local_proxy(value):
                removed[key] = value
                del os.environ[key]
        yield
    finally:
        os.environ.update(removed)


def contains_city(text: str, cities: list[str]) -> str | None:
    lower = text.lower()
    for city in cities:
        if city.lower() in lower:
            return city
    return None


def configured_city_from_address(address: str, cities: list[str]) -> str | None:
    """Return an allowed city only when it is the city component of the address."""
    normalized_address = normalize_text(address)
    for city in sorted(cities, key=len, reverse=True):
        normalized_city = normalize_text(city)
        if not normalized_city:
            continue
        city_pattern = re.escape(normalized_city).replace(r"\ ", r"\s+")
        if re.search(
            rf"(?:,\s*|\s+){city_pattern}(?:,\s*|\s+)[A-Z]{{2}}"
            rf"(?:\s+\d{{5}}(?:-\d{{4}})?)?\b",
            normalized_address,
            flags=re.IGNORECASE,
        ):
            return city
    return None


def matches_any_filter(text: str, filters: list[str]) -> bool:
    if not filters:
        return True

    lower_text = text.lower()
    return any(filter_text in lower_text for filter_text in filters if filter_text)


FOOTER_CITY_SENDER_ALIASES = {
    "deals@carterbuyaz.com",
    "deals@carterbuysaz.com",
    "dispo@sellwholesalehouses.com",
}


def detect_email_city(msg: Message, from_header: str, subject: str, body: str, cities: list[str]) -> tuple[str | None, list["PropertyDeal"]]:
    parsed_deals = extract_property_deals_from_email(msg, cities)
    sender = from_header.lower()

    if parseaddr(msg.get("From", ""))[1].casefold() == FLEXMLS_SENDER:
        return (parsed_deals[0].city if parsed_deals else None), parsed_deals

    # Some marketing emails include city names in footers or physical mailing
    # addresses; restrict those senders to subject and extracted deal data.
    if any(alias in sender for alias in FOOTER_CITY_SENDER_ALIASES):
        city = contains_city(subject, cities)
        if city:
            return city, parsed_deals
        if parsed_deals:
            return parsed_deals[0].city, parsed_deals
        return None, parsed_deals

    full_text = f"{subject}\n{body}"
    return contains_city(full_text, cities), parsed_deals


def parse_email_subject(msg: Message) -> str:
    raw = msg.get("Subject", "")
    try:
        return str(make_header(decode_header(raw)))
    except Exception:
        return raw


def parse_email_timestamp(msg: Message) -> str:
    raw_date = normalize_text(msg.get("Date", ""))
    if not raw_date:
        return ""
    try:
        dt = parsedate_to_datetime(raw_date)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    except Exception:
        return raw_date


def parse_email_datetime(msg: Message) -> datetime | None:
    raw_date = normalize_text(msg.get("Date", ""))
    if not raw_date:
        return None
    try:
        dt = parsedate_to_datetime(raw_date)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except Exception:
        return None


def parse_email_body(msg: Message) -> str:
    texts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            content_type = part.get_content_type()
            disp = part.get("Content-Disposition", "")
            if "attachment" in disp.lower():
                continue
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            charset = part.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
            if content_type == "text/plain":
                texts.append(decoded)
            elif content_type == "text/html":
                texts.append(BeautifulSoup(decoded, "html.parser").get_text(" "))
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
            if msg.get_content_type() == "text/html":
                texts.append(BeautifulSoup(decoded, "html.parser").get_text(" "))
            else:
                texts.append(decoded)

    return normalize_text("\n".join(texts))


def extract_fetch_bytes(data: list[Any]) -> bytes | None:
    for part in data:
        if isinstance(part, tuple) and len(part) > 1 and isinstance(part[1], (bytes, bytearray)):
            return bytes(part[1])
    return None


def decode_email_part(msg: Message, content_type: str) -> str:
    if msg.is_multipart():
        parts: list[str] = []
        for part in msg.walk():
            if part.get_content_type() != content_type:
                continue
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            charset = part.get_content_charset() or "utf-8"
            parts.append(payload.decode(charset, errors="replace"))
        if parts:
            return max(parts, key=len)
        return ""

    if msg.get_content_type() != content_type:
        return ""
    payload = msg.get_payload(decode=True)
    if payload is None:
        return ""
    charset = msg.get_content_charset() or "utf-8"
    return payload.decode(charset, errors="replace")


def extract_property_deals_from_plain_text(msg: Message, cities: list[str]) -> list[PropertyDeal]:
    plain_text = decode_email_part(msg, "text/plain")
    if not plain_text:
        return []

    deals: list[PropertyDeal] = []
    seen_addresses: set[str] = set()

    # Treat each address as the start of its own card. Some multi-property
    # emails put the price at the end of the card, immediately before the next
    # address. Searching around a price can therefore attach it to the next
    # property. Address-bounded blocks prevent values crossing card borders.
    address_matches = list(ADDRESS_FLEX_RE.finditer(plain_text))
    for index, address_match in enumerate(address_matches):
        address = normalize_text(address_match.group(0))

        city = configured_city_from_address(address, cities)
        if not city:
            continue

        block_end = (
            address_matches[index + 1].start()
            if index + 1 < len(address_matches)
            else len(plain_text)
        )
        block = plain_text[address_match.start() : block_end]
        price = ""
        price_match = None
        for candidate in PLAIN_PRICE_RE.finditer(block):
            amount = normalize_text(candidate.group("amount"))
            trailing = block[candidate.end() : candidate.end() + 30]
            if _is_plausible_ask_amount(amount, trailing):
                price = amount
                price_match = candidate
                break
        if not price or price_match is None:
            continue

        key = address.lower()
        if key in seen_addresses:
            continue
        seen_addresses.add(key)

        after_price = block[price_match.end() :]
        detail_link_match = URL_RE.search(after_price)
        details_url = normalize_text(detail_link_match.group(0)) if detail_link_match else ""

        summary = normalize_text(block.replace(address_match.group(0), "", 1))[:260]
        deals.append(
            PropertyDeal(
                city=city,
                address=address,
                price=price,
                details_url=details_url,
                image_url="",
                summary=summary,
            )
        )

    return deals


def _deal_container_for_link(link: Any, cities: list[str]) -> tuple[Any, str, str] | None:
    """Return the smallest HTML ancestor containing one complete deal card."""
    for parent in link.parents:
        if getattr(parent, "name", None) in {"html", "body"}:
            break
        card_text = normalize_text(parent.get_text(" ", strip=True))
        if not card_text:
            continue
        matches = list(ADDRESS_RE.finditer(card_text)) or list(ADDRESS_FLEX_RE.finditer(card_text))
        approved = [
            (match, configured_city_from_address(normalize_text(match.group(0)), cities))
            for match in matches
        ]
        approved = [(match, city) for match, city in approved if city]
        if len(approved) != 1:
            continue
        price = extract_ask_price(card_text)
        if not price:
            continue
        address_match, city = approved[0]
        return parent, normalize_text(address_match.group(0)), str(city)
    return None


def extract_flexmls_deals(msg: Message, cities: list[str]) -> list[PropertyDeal]:
    allowed_cities = {normalize_text(city).casefold(): city for city in cities}
    deals: dict[str, PropertyDeal] = {}

    def add_card(price: str, street: str, location: re.Match[str], link: str) -> None:
        city = allowed_cities.get(normalize_text(location["city"]).casefold())
        if not city or not _is_plausible_ask_amount(price):
            return
        mls_number = location["mls_number"]
        deals.setdefault(
            mls_number,
            PropertyDeal(
                city=city,
                address=f'{street}, {location["locality"]}',
                price=price,
                details_url=link if URL_RE.fullmatch(link) else "",
                image_url="",
                summary="",
                mls_number=mls_number,
            ),
        )

    html = decode_email_part(msg, "text/html")
    if html:
        soup = BeautifulSoup(html, "html.parser")
        # Each listing's price, street link and city/MLS number share one cell.
        for cell in soup.select("tr > td"):
            fields = cell.find_all("div", recursive=False)
            for price_field, street_field, location_field in zip(fields, fields[1:], fields[2:]):
                location = FLEXMLS_HTML_LOCATION_RE.fullmatch(
                    normalize_text(location_field.get_text(" ", strip=True))
                )
                if not location:
                    continue
                price = normalize_text(price_field.get_text(" ", strip=True))
                street = normalize_text(street_field.get_text(" ", strip=True))
                if not re.fullmatch(FLEXMLS_STREET_PATTERN, street):
                    continue
                street_link = street_field.find("a", href=True)
                link = street_link["href"].strip() if street_link else ""
                add_card(price, street, location, link)

    # Prefer HTML's listing-specific links and recover cards from the text part.
    for card in FLEXMLS_TEXT_CARD_RE.finditer(decode_email_part(msg, "text/plain")):
        add_card(normalize_text(card["price"]), normalize_text(card["street"]), card, card["link"] or "")

    return list(deals.values())


def extract_property_deals_from_email(msg: Message, cities: list[str]) -> list[PropertyDeal]:
    if parseaddr(msg.get("From", ""))[1].casefold() == FLEXMLS_SENDER:
        return extract_flexmls_deals(msg, cities)

    html_text = decode_email_part(msg, "text/html")

    if not html_text:
        return extract_property_deals_from_plain_text(msg, cities)

    soup = BeautifulSoup(html_text, "html.parser")
    deals: list[PropertyDeal] = []
    seen_addresses: set[str] = set()

    for link in soup.find_all("a", href=True):
        link_text = normalize_text(link.get_text(" ", strip=True)).lower()
        is_deal_link = (
            ("photos" in link_text and "detail" in link_text)
            or ("pictures" in link_text and "video" in link_text)
            or "click here to view" in link_text
            or "click here for photos" in link_text
        )
        if not is_deal_link:
            continue

        container_result = _deal_container_for_link(link, cities)
        if container_result is None:
            continue
        card_container, address, city = container_result
        card_text = normalize_text(card_container.get_text(" ", strip=True))

        key = address.lower()
        if key in seen_addresses:
            continue
        seen_addresses.add(key)

        price = extract_ask_price(card_text)
        details_url = normalize_text(str(link.get("href", "")))

        image_url = ""
        img = card_container.find("img", src=True)
        if img is not None:
            image_url = normalize_text(str(img.get("src", "")))

        summary = normalize_text(card_text.replace(address, "", 1).replace("Photos / Details", ""))
        deals.append(
            PropertyDeal(
                city=city,
                address=address,
                price=price,
                details_url=details_url,
                image_url=image_url,
                summary=summary,
            )
        )

    if deals:
        return deals
    return extract_property_deals_from_plain_text(msg, cities)


def stable_id(parts: list[str]) -> str:
    joined = "|".join(parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def cma_address_hash(address: str, *, parser_version: int | None = None) -> str:
    """Hash addresses and parser generation before persisting request state."""
    version = CLOUD_CMA_PARSER_VERSION if parser_version is None else int(parser_version)
    return stable_id(
        [
            "cloud-cma",
            f"parser-v{version}",
            normalize_address_key(address),
        ]
    )


def _retained_cma_callback(
    address: str,
    requests: dict[str, Any],
    unavailable_reports: dict[str, Any],
) -> tuple[str, str] | None:
    """Find a retained report from an older parser without storing an address."""
    for version in range(CLOUD_CMA_PARSER_VERSION - 1, 0, -1):
        tracking_key = cma_address_hash(address, parser_version=version)
        record = unavailable_reports.get(tracking_key)
        if (
            tracking_key not in requests
            or not isinstance(record, dict)
            or int(record.get("parser_version", 0)) != version
        ):
            continue
        callback_key = str(record.get("callback_request_key") or tracking_key)
        if re.fullmatch(r"[0-9a-f]{64}", callback_key):
            return tracking_key, callback_key
    return None


def _parse_state_timestamp(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except (TypeError, ValueError):
        return None


def prune_cma_state(state: dict[str, Any], valuation_cfg: dict[str, Any]) -> None:
    """Keep only opaque hashes/timestamps and expire old request markers."""
    now = datetime.now(UTC)
    ttl_days = max(1, int(valuation_cfg.get("request_ttl_days", 30)))
    cutoff = now - timedelta(days=ttl_days)
    requests = state.setdefault("cma_requests", {})
    state["cma_requests"] = {
        key: timestamp
        for key, timestamp in requests.items()
        if (_parse_state_timestamp(str(timestamp)) or datetime.min.replace(tzinfo=UTC)) >= cutoff
    }

    report_cutoff = now - timedelta(days=7)
    reports = state.setdefault("cma_reports_processed", {})
    state["cma_reports_processed"] = {
        key: timestamp
        for key, timestamp in reports.items()
        if (_parse_state_timestamp(str(timestamp)) or datetime.min.replace(tzinfo=UTC)) >= report_cutoff
    }

    rejected = state.setdefault("cma_reports_rejected", {})
    state["cma_reports_rejected"] = {
        key: timestamp
        for key, timestamp in rejected.items()
        if (_parse_state_timestamp(str(timestamp)) or datetime.min.replace(tzinfo=UTC)) >= cutoff
    }

    unavailable = state.setdefault("cma_reports_unavailable", {})
    state["cma_reports_unavailable"] = {
        key: record
        for key, record in unavailable.items()
        if (
            _parse_state_timestamp(
                str(record.get("timestamp", "")) if isinstance(record, dict) else str(record)
            )
            or datetime.min.replace(tzinfo=UTC)
        )
        >= cutoff
    }


def _cloud_cma_request_count_today(state: dict[str, Any]) -> int:
    today = datetime.now(UTC).date()
    # Charge uncertain attempts against the same daily limit as accepted work.
    attempts = {**state.get("cma_requests", {}), **state.get("cma_uncertain", {})}
    return sum(
        1
        for value in attempts.values()
        if (parsed := _parse_state_timestamp(str(value))) is not None and parsed.date() == today
    )


def _held_cma_key(address: str, state: dict[str, Any]) -> str | None:
    held = state.get("cma_uncertain")
    if held:
        # A parser upgrade must not bypass a pending request for this address.
        for version in range(CLOUD_CMA_PARSER_VERSION, 0, -1):
            key = cma_address_hash(address, parser_version=version)
            if key in held:
                return key
    return None


def _cma_warning(state: dict[str, Any], key: str, event: str, reason: str) -> None:
    # Never include request URLs, response bodies, addresses or exception text.
    summary = state.get("last_run")
    if isinstance(summary, dict):
        count_metric(summary, event)
    print(json.dumps({"severity": "WARNING", "event": event,
                      "request": key[:12], "reason": reason}), file=sys.stderr)


def request_cloud_cma_for_deal(
    deal: PropertyDeal,
    valuation_cfg: dict[str, Any],
    state: dict[str, Any],
    request_budget: list[int],
) -> ValuationResult:
    """Request at most one report per address within the configured TTL."""
    shadow = valuation_cfg.get("execution_mode") == "shadow"
    request_key = cma_address_hash(deal.address)
    requests = state.setdefault("cma_requests", {})
    unavailable_reports = state.setdefault("cma_reports_unavailable", {})
    unavailable_record = unavailable_reports.get(request_key)
    if (
        isinstance(unavailable_record, dict)
        and int(unavailable_record.get("parser_version", 0)) == CLOUD_CMA_PARSER_VERSION
    ):
        return unavailable_valuation(
            str(unavailable_record.get("reason") or "Cloud CMA valuation unavailable")
        )
    if request_key in state.setdefault("cma_reports_rejected", {}):
        return unavailable_valuation("Cloud CMA report exceeded the safe download limit")
    callback_tracking_key = request_key
    callback_request_key = request_key
    held_key = _held_cma_key(deal.address, state)
    if held_key:
        callback_request_key = held_key
    elif request_key not in requests:
        retained = _retained_cma_callback(deal.address, requests, unavailable_reports)
        if retained:
            callback_tracking_key, callback_request_key = retained
    if held_key or callback_tracking_key in requests:
        try:
            pdf_url = fetch_result(
                str(valuation_cfg.get("callback_base_url") or ""),
                callback_request_key,
                str(valuation_cfg.get("callback_secret") or ""),
            )
        except (OSError, HTTPException, ValueError) as exc:
            if not held_key:
                raise
            _cma_warning(state, held_key, "cma_callback_deferred", type(exc).__name__)
            return pending_valuation("Held CMA callback unavailable")
        if not pdf_url:
            return pending_valuation("Cloud CMA report already requested")

        def adopt_retained_report() -> None:
            if held_key:
                requests[request_key] = state["cma_uncertain"].pop(held_key)
                return
            if callback_tracking_key == request_key:
                return
            requests[request_key] = requests[callback_tracking_key]
            requests.pop(callback_tracking_key, None)
            unavailable_reports.pop(callback_tracking_key, None)

        max_report_mb = max(1, int(valuation_cfg.get("max_report_mb", 200)))
        max_bytes = max_report_mb * 1024 * 1024
        try:
            pdf_bytes = download_cloud_cma_pdf(pdf_url, max_bytes=max_bytes)
        except CloudCmaReportTooLarge:
            if not shadow and not valuation_cfg.get("retain_callback_results", False):
                delete_result(
                    str(valuation_cfg.get("callback_base_url") or ""),
                    callback_request_key,
                    str(valuation_cfg.get("callback_secret") or ""),
                )
            adopt_retained_report()
            state.setdefault("cma_reports_rejected", {})[request_key] = datetime.now(UTC).isoformat()
            return unavailable_valuation(
                f"Cloud CMA report exceeded the {max_report_mb} MB safe download limit"
            )
        except (OSError, HTTPException, ValueError) as exc:
            if not held_key:
                raise
            _cma_warning(state, held_key, "cma_report_deferred", type(exc).__name__)
            return pending_valuation("Held CMA download unavailable")
        try:
            payload = parse_cloud_cma_pdf(pdf_bytes, requested_address=deal.address)
        except (PdfReadError, ValueError) as exc:
            if not held_key:
                raise
            _cma_warning(state, held_key, "cma_report_deferred", type(exc).__name__)
            return pending_valuation("Held CMA report unreadable")
        facts = extract_deal_facts(
            address=deal.address,
            city=deal.city,
            price=deal.price,
            summary=deal.summary,
        )
        subject = dict(payload.get("subjectProperty") or {})
        subject.update(
            {
                key: value
                for key, value in {
                    "squareFootage": facts.sqft,
                    "beds": facts.beds,
                    "baths": facts.baths,
                    "yearBuilt": facts.year_built,
                }.items()
                if value is not None
            }
        )
        payload["subjectProperty"] = subject
        valuation = calculate_comp_valuation(payload, valuation_cfg)
        diagnostics = dict(payload.get("parseDiagnostics") or {})
        if valuation.status == "complete":
            if not shadow and not valuation_cfg.get("retain_callback_results", False):
                delete_result(
                    str(valuation_cfg.get("callback_base_url") or ""),
                    callback_request_key,
                    str(valuation_cfg.get("callback_secret") or ""),
                )
            adopt_retained_report()
            state.setdefault("cma_reports_processed", {})[request_key] = datetime.now(UTC).isoformat()
            unavailable_reports.pop(request_key, None)
        else:
            adopt_retained_report()
            unavailable_reports[request_key] = {
                "timestamp": datetime.now(UTC).isoformat(),
                "parser_version": CLOUD_CMA_PARSER_VERSION,
                "reason": valuation.reason or "valuation unavailable",
                "subject_sqft_available": valuation.subject_square_footage is not None,
                "page_count": int(diagnostics.get("pageCount", 0)),
                "closed_page_count": int(diagnostics.get("closedPageCount", 0)),
                "parsed_closed_comps": int(diagnostics.get("parsedClosedComparables", 0)),
                "eligible_closed_comps": len(valuation.comparables),
            }
            if callback_request_key != request_key:
                unavailable_reports[request_key]["callback_request_key"] = callback_request_key
            print(
                "[WARN] Cloud CMA valuation unavailable "
                f"(request={request_key[:12]}, reason={valuation.reason or 'unknown'}, "
                f"pages={int(diagnostics.get('pageCount', 0))}, "
                f"closed_pages={int(diagnostics.get('closedPageCount', 0))}, "
                f"parsed_closed={int(diagnostics.get('parsedClosedComparables', 0))}, "
                f"eligible_closed={len(valuation.comparables)}). "
                "The callback report was retained for parser recovery.",
                file=sys.stderr,
            )
        return valuation
    if shadow:
        return pending_valuation("Shadow mode: new CMA requests disabled")
    if request_budget[0] <= 0:
        return pending_valuation("Cloud CMA request queue is rate limited")

    facts = extract_deal_facts(
        address=deal.address,
        city=deal.city,
        price=deal.price,
        summary=deal.summary,
    )
    parameters = dict(
        api_key=str(valuation_cfg.get("api_key") or ""),
        address=deal.address,
        callback_url=callback_delivery_url(
            str(valuation_cfg.get("callback_base_url") or ""),
            str(valuation_cfg.get("callback_secret") or ""),
        ),
        job_id=request_key,
        sqft=facts.sqft,
        beds=facts.beds,
        baths=facts.baths,
        min_listings=int(valuation_cfg.get("min_listings", 25)),
        months_back=max(1, int(round(int(valuation_cfg.get("days_old", 180)) / 30))),
        template=str(valuation_cfg.get("template") or "Web Leads"),
    )
    effect_guard = valuation_cfg.get("_effect_guard")
    if effect_guard is not None:
        effect_guard.begin("cma_request", request_key, state)
    attempted_at = datetime.now(UTC).isoformat()
    try:
        submission = request_quick_cma(**parameters)
    except (OSError, HTTPException) as exc:
        if effect_guard is None:
            raise
        reason = f"HTTP {exc.code}" if isinstance(exc, HTTPError) else type(exc).__name__
    else:
        if submission.accepted:
            requests[request_key] = attempted_at
            request_budget[0] -= 1
            if effect_guard is not None:
                effect_guard.complete(state)
            return pending_valuation("Cloud CMA report requested")
        if effect_guard is None:
            return unavailable_valuation(f"Cloud CMA request returned HTTP {submission.status_code}")
        reason = f"HTTP {submission.status_code}"

    # A timeout or negative response cannot prove that no work was queued.
    # Write the per-key hold in the very same transaction that closes the
    # journal. A failed checkpoint remains a fatal error, never a retry.
    state.setdefault("cma_uncertain", {})[request_key] = attempted_at
    request_budget[0] -= 1
    _cma_warning(state, request_key, "cma_submission_uncertain", reason)
    effect_guard.complete(state)
    return pending_valuation("Cloud CMA submission held for confirmation")


def normalize_list(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, (list, tuple)):
        return [normalize_text(str(item)) for item in value if normalize_text(str(item))]
    text = normalize_text(str(value))
    return [text] if text else []


def normalize_sender_subject_filters(value: Any) -> dict[str, list[str]]:
    if not isinstance(value, dict):
        return {}

    result: dict[str, list[str]] = {}
    for sender, filters in value.items():
        sender_key = normalize_text(str(sender))
        normalized_filters = normalize_list(filters)
        if sender_key and normalized_filters:
            result[sender_key] = normalized_filters
    return result


def matches_sender_subject_filters(
    from_header: str,
    subject: str,
    sender_subject_filters: dict[str, list[str]],
) -> bool:
    if not sender_subject_filters:
        return True

    lower_from = from_header.lower()
    lower_subject = subject.lower()
    for sender_filter, subject_filters in sender_subject_filters.items():
        if sender_filter.lower() not in lower_from:
            continue
        return matches_any_filter(
            lower_subject,
            [subject_filter.lower() for subject_filter in subject_filters],
        )
    return True


def normalize_email_account(
    raw_cfg: dict[str, Any],
    defaults: dict[str, Any],
    *,
    fallback_label: str,
) -> dict[str, Any] | None:
    if not raw_cfg or not raw_cfg.get("enabled", True):
        return None

    merged: dict[str, Any] = dict(defaults)
    merged.update(raw_cfg)

    username = normalize_text(str(merged.get("username", "")))
    password = normalize_text(str(merged.get("password", "")))
    imap_host = normalize_text(str(merged.get("imap_host", "")))
    if not username or not password or not imap_host:
        return None

    label = normalize_text(str(merged.get("label", ""))) or username or fallback_label
    folder = normalize_text(str(merged.get("folder", ""))) or "INBOX"
    sender_filters = normalize_list(merged.get("sender_filters"))
    subject_filters = normalize_list(merged.get("subject_filters"))
    sender_subject_filters = normalize_sender_subject_filters(merged.get("sender_subject_filters"))
    cities = normalize_list(merged.get("cities"))

    lookback_hours = merged.get("lookback_hours")
    lookback_minutes = merged.get("lookback_minutes")
    if lookback_hours is not None:
        lookback_minutes = int(lookback_hours) * 60
    elif lookback_minutes is not None:
        lookback_minutes = int(lookback_minutes)
    else:
        lookback_minutes = 30

    return {
        "label": label,
        "imap_host": imap_host,
        "username": username,
        "password": password,
        "folder": folder,
        "lookback_minutes": lookback_minutes,
        "sender_filters": sender_filters,
        "subject_filters": subject_filters,
        "sender_subject_filters": sender_subject_filters,
        "cities": cities,
    }


def collect_email_accounts(config: dict[str, Any]) -> list[dict[str, Any]]:
    email_cfg = config.get("email", {})
    defaults = {k: v for k, v in email_cfg.items() if k != "accounts"}
    accounts: list[dict[str, Any]] = []

    top_level = normalize_email_account(defaults, defaults, fallback_label="email")
    if top_level:
        accounts.append(top_level)

    for index, raw_account in enumerate(email_cfg.get("accounts") or [], start=1):
        account = normalize_email_account(
            raw_account,
            defaults,
            fallback_label=f"email-{index}",
        )
        if account:
            accounts.append(account)

    return accounts


def build_public_csv_url(sheet_cfg: dict[str, Any]) -> str | None:
    public_csv_url = normalize_text(str(sheet_cfg.get("public_csv_url", "")))
    if public_csv_url:
        return public_csv_url

    public_url = normalize_text(str(sheet_cfg.get("public_url", "")))
    if not public_url:
        return None

    parsed = urlparse(public_url)
    match = re.search(r"/spreadsheets/d/([a-zA-Z0-9-_]+)", parsed.path)
    if not match:
        raise ValueError("gsheet.public_url is not a valid Google Sheets URL.")

    spreadsheet_id = match.group(1)
    query = parse_qs(parsed.query)

    cfg_gid = normalize_text(str(sheet_cfg.get("public_gid", "")))
    gid = cfg_gid or query.get("gid", ["0"])[0]

    return f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/export?format=csv&gid={gid}"


def load_public_sheet_rows(sheet_cfg: dict[str, Any]) -> tuple[list[dict[str, Any]], str] | None:
    csv_url = build_public_csv_url(sheet_cfg)
    if not csv_url:
        return None

    with bypass_invalid_local_proxies():
        with urlopen(csv_url, timeout=30) as response:
            raw = response.read()

    decoded = raw.decode("utf-8-sig", errors="replace")
    rows = csv_text_to_dict_rows(decoded)
    return rows, csv_url


def csv_text_to_dict_rows(decoded: str) -> list[dict[str, Any]]:
    raw_rows = list(csv.reader(io.StringIO(decoded)))
    if not raw_rows:
        return []

    header_index = detect_csv_header_row(raw_rows)
    headers = make_unique_headers(raw_rows[header_index])
    rows: list[dict[str, Any]] = []
    for raw_row in raw_rows[header_index + 1 :]:
        if not any(normalize_text(cell) for cell in raw_row):
            continue
        padded = raw_row + [""] * max(0, len(headers) - len(raw_row))
        row = {headers[index]: padded[index] for index in range(len(headers))}
        if any(normalize_text(str(value)) for value in row.values()):
            rows.append(row)
    return rows


def detect_csv_header_row(raw_rows: list[list[str]]) -> int:
    best_index = 0
    best_score = -1
    header_terms = {
        "address",
        "property address",
        "city",
        "status",
        "price",
        "bed",
        "beds",
        "bath",
        "baths",
        "sqft",
        "notes",
        "link",
    }
    for index, row in enumerate(raw_rows[:30]):
        normalized = {normalize_text(cell).lower() for cell in row if normalize_text(cell)}
        score = sum(1 for term in header_terms if term in normalized)
        if "property address" in normalized:
            score += 3
        if "address" in normalized:
            score += 2
        if score > best_score:
            best_index = index
            best_score = score
    return best_index if best_score > 0 else 0


def make_unique_headers(headers: list[str]) -> list[str]:
    seen: dict[str, int] = {}
    result: list[str] = []
    for index, header in enumerate(headers):
        base = normalize_text(header) or f"column_{index + 1}"
        count = seen.get(base.lower(), 0)
        seen[base.lower()] = count + 1
        result.append(base if count == 0 else f"{base}_{count + 1}")
    return result


def get_row_value(row: dict[str, Any], column_name: str) -> str:
    target = normalize_text(column_name).lower()
    if not target:
        return ""
    for key, value in row.items():
        if normalize_text(str(key)).lower() == target:
            return normalize_text(str(value))
    return ""


def get_first_column_value(row: dict[str, Any]) -> str:
    for value in row.values():
        text = normalize_text(str(value))
        if text:
            return text
    return ""


def detect_row_city(row: dict[str, Any], cities: list[str], city_column: str) -> str | None:
    location_columns = [
        city_column,
        "city",
        "property address",
        "address",
        "location",
    ]
    checked_columns: set[str] = set()
    for column in location_columns:
        column_key = normalize_text(column).lower()
        if not column_key or column_key in checked_columns:
            continue
        checked_columns.add(column_key)
        value = get_row_value(row, column)
        if not value:
            continue
        city_match = contains_city(value, cities)
        if city_match:
            return city_match

    first_column_val = get_first_column_value(row)
    return contains_city(first_column_val, cities)


def row_snippets(row: dict[str, Any], content_columns: list[str]) -> list[str]:
    snippets: list[str] = []

    if content_columns:
        for col in content_columns:
            val = get_row_value(row, col)
            if val:
                snippets.append(f"{col}: {val}")
        if snippets:
            return snippets

    for key, value in row.items():
        key_text = normalize_text(str(key))
        value_text = normalize_text(str(value))
        if not key_text and not value_text:
            continue
        if "disclaimer! please read" in key_text.lower():
            if value_text:
                snippets.append(value_text)
            continue
        if key_text and value_text:
            snippets.append(f"{key_text}: {value_text}")
        elif value_text:
            snippets.append(value_text)
        else:
            snippets.append(key_text)

    return snippets


def build_deal_alert(
    *,
    deal: PropertyDeal,
    label: str,
    from_header: str,
    subject: str,
    received_at: str,
    screening_cfg: dict[str, Any],
    valuation: ValuationResult | None = None,
) -> AlertItem:
    facts = extract_deal_facts(
        address=deal.address,
        city=deal.city,
        price=deal.price,
        summary=deal.summary,
    )
    screening = screen_deal(facts, valuation, screening_cfg)
    lines = [f"Mailbox: {label}", f"From: {from_header}", f"Subject: {subject}"]
    if received_at:
        lines.append(f"Received: {received_at}")
    lines.append(f"Address: {deal.address}")
    if deal.price:
        lines.append(f"Ask: {deal.price}")
    if deal.mls_number:
        lines.append(f"MLS #: {deal.mls_number}")
    lines.append(format_screening_result(screening))
    if deal.details_url:
        lines.append(f"Details: {deal.details_url}")
    if deal.image_url:
        lines.append(f"Image: {deal.image_url}")
    if deal.summary:
        lines.append(f"Info: {deal.summary[:260]}")

    # Property + ask dedupes the same lead across different wholesalers while
    # allowing a materially changed asking price to generate a new alert.
    item_id = deal_item_id(deal)
    return AlertItem(
        source=f"email:{label}",
        item_id=item_id,
        title=f"{screening.label}: {deal.city}",
        body="\n".join(lines),
        city=deal.city,
        notify=screening.status in {
            "candidate",
            "high_risk_review",
            "price_dependent",
        },
    )


def deal_item_id(deal: PropertyDeal) -> str:
    facts = extract_deal_facts(
        address=deal.address,
        city=deal.city,
        price=deal.price,
        summary=deal.summary,
    )
    normalized_ask = str(facts.ask or deal.price).strip().lower()
    return stable_id(["deal", normalize_address_key(deal.address), normalized_ask])


def mark_email_seen(mail: Any, msg_id: bytes, *, strict: bool) -> None:
    """Mark a successfully parsed message read; make live failures visible."""
    status, _ = mail.store(msg_id, "+FLAGS", "\\Seen")
    if status == "OK":
        return
    if strict:
        raise RuntimeError("IMAP read flag update failed")
    print("[WARN] IMAP read flag update failed.", file=sys.stderr)


def scan_email_account(
    account_cfg: dict[str, Any],
    screening_cfg: dict[str, Any] | None = None,
    valuation_cfg: dict[str, Any] | None = None,
    seen: set[str] | None = None,
    state: dict[str, Any] | None = None,
    request_budget: list[int] | None = None,
    *,
    execution_mode: str = "live",
    strict_errors: bool = False,
    read_only_mailbox: bool = False,
) -> list[AlertItem]:
    if execution_mode not in {"live", "shadow"}:
        raise ValueError("Invalid execution_mode")
    shadow = execution_mode == "shadow"
    strict = shadow or strict_errors
    host = account_cfg["imap_host"]
    username = account_cfg["username"]
    password = account_cfg["password"]
    folder = account_cfg.get("folder", "INBOX")
    lookback_minutes = int(account_cfg.get("lookback_minutes", 30))
    sender_filters = [s.lower() for s in account_cfg.get("sender_filters", [])]
    subject_filters = [s.lower() for s in account_cfg.get("subject_filters", [])]
    sender_subject_filters = account_cfg.get("sender_subject_filters", {})
    cities = account_cfg.get("cities", [])
    label = account_cfg.get("label") or username or host
    screening_cfg = screening_cfg or {}
    valuation_cfg = dict(valuation_cfg or {})
    if shadow:
        valuation_cfg["execution_mode"] = "shadow"
    seen = seen or set()
    state = state if state is not None else {"cma_requests": {}}
    request_budget = request_budget if request_budget is not None else [0]
    valuation_enabled = bool(valuation_cfg.get("enabled", False))
    screening_enabled = bool(screening_cfg.get("enabled", valuation_enabled))
    cutoff_dt = datetime.now(UTC) - timedelta(minutes=lookback_minutes)

    results: list[AlertItem] = []
    scanned = 0
    matched = 0
    mail = None
    sources = state.get("last_run", {}).get("sources", {})
    mailbox_source = {
        "imap.gmail.com": "gmail", "imap.zoho.com": "zoho", "imappro.zoho.com": "zoho",
    }.get(host.casefold(), "other_imap")
    mailbox_metrics = sources.setdefault(mailbox_source, {})
    started = time.monotonic()
    stage = "imap_connect"

    try:
        mail = imaplib.IMAP4_SSL(host)
        stage = "imap_login"
        mail.login(username, password)
        stage = "imap_select"
        status, _ = mail.select(folder, readonly=True) if shadow or read_only_mailbox else mail.select(folder)
        if status != "OK":
            raise RuntimeError(f"Could not select folder '{folder}' for {label}")

        since_date = cutoff_dt.strftime("%d-%b-%Y")
        stage = "imap_search"
        status, msg_ids = mail.search(None, f'(SINCE "{since_date}")')
        if status != "OK":
            if strict:
                raise RuntimeError("IMAP search failed")
            return []

        for msg_id in msg_ids[0].split():
            scanned += 1
            stage = "imap_fetch_header"
            status, header_data = mail.fetch(msg_id, "(BODY.PEEK[HEADER])")
            if status != "OK" or not header_data:
                if strict:
                    raise RuntimeError("IMAP header fetch failed")
                continue
            header_raw = extract_fetch_bytes(header_data)
            if not header_raw:
                if strict:
                    raise RuntimeError("IMAP header payload missing")
                continue
            header_msg = message_from_bytes(header_raw)
            msg_dt = parse_email_datetime(header_msg)
            if msg_dt is not None and msg_dt < cutoff_dt:
                continue

            from_header = normalize_text(header_msg.get("From", ""))
            if not matches_any_filter(from_header, sender_filters):
                continue

            subject = normalize_text(parse_email_subject(header_msg))
            if not matches_any_filter(subject, subject_filters):
                continue
            if not matches_sender_subject_filters(from_header, subject, sender_subject_filters):
                continue

            stage = "imap_fetch_body"
            status, data = mail.fetch(msg_id, "(BODY.PEEK[])")
            if status != "OK" or not data:
                if strict:
                    raise RuntimeError("IMAP message fetch failed")
                continue
            raw = extract_fetch_bytes(data)
            if not raw:
                if strict:
                    raise RuntimeError("IMAP message payload missing")
                continue
            msg = message_from_bytes(raw)

            stage = "email_parse"
            source = "flexmls" if parseaddr(from_header)[1].casefold() == FLEXMLS_SENDER else mailbox_source
            source_metrics = sources.setdefault(source, {})
            parse_started = time.monotonic()
            received_at = parse_email_timestamp(msg)
            body = parse_email_body(msg)
            city, parsed_deals = detect_email_city(msg, from_header, subject, body, cities)
            if source == "flexmls":
                count_metric(source_metrics, "messages_parsed")
                count_metric(source_metrics, "parse_duration_ms", elapsed_ms(parse_started))
            count_metric(source_metrics, "listings_parsed", len(parsed_deals))
            if not city:
                if not shadow and not read_only_mailbox:
                    stage = "imap_mark_read"
                    mark_email_seen(mail, msg_id, strict=strict)
                continue

            matched += 1

            if screening_enabled and valuation_enabled and parsed_deals:
                for deal in parsed_deals:
                    # Defense in depth: never spend a CMA request or emit a
                    # screening alert unless the address itself proves the city.
                    approved_city = configured_city_from_address(deal.address, cities)
                    if not approved_city or approved_city.casefold() != deal.city.casefold():
                        continue
                    item_id = deal_item_id(deal)
                    if item_id in seen:
                        continue
                    if shadow:
                        metrics = state.setdefault("last_run", {})
                        metrics["eligible_deals"] = metrics.get("eligible_deals", 0) + 1
                    stage = "cma_lookup"
                    previous_budget = request_budget[0]
                    try:
                        valuation = request_cloud_cma_for_deal(
                            deal,
                            valuation_cfg,
                            state,
                            request_budget,
                        )
                    except Exception as exc:
                        if strict:
                            # Propagate safe diagnostics so Cloud Run cannot
                            # report success when valuation infrastructure failed.
                            raise RuntimeError(
                                f"CMA lookup failed ({type(exc).__name__})"
                            ) from None
                        print(
                            "[WARN] Cloud CMA request failed "
                            f"(request={cma_address_hash(deal.address)[:12]}, "
                            f"{exc.__class__.__name__}: {exc}).",
                            file=sys.stderr,
                        )
                        valuation = unavailable_valuation(str(exc))

                    attempted = previous_budget - request_budget[0]
                    held = attempted and _held_cma_key(deal.address, state) is not None
                    count_metric(source_metrics, "cma_requested", 0 if held else attempted)
                    if held:
                        count_metric(source_metrics, "cma_submission_uncertain")
                    if valuation.status in {"pending", "unavailable", "complete"}:
                        count_metric(source_metrics, f"valuation_{valuation.status}")
                    # Pending requests are intentionally silent. The original
                    # deal remains unseen and will be combined with the report
                    # on the next scheduled run.
                    if valuation.status != "complete":
                        if shadow:
                            metric = f"valuations_{valuation.status}"
                            metrics[metric] = metrics.get(metric, 0) + 1
                        continue
                    if shadow:
                        metrics["valuations_complete"] = metrics.get("valuations_complete", 0) + 1
                    stage = "deal_screening"
                    alert = build_deal_alert(
                        deal=deal,
                        label=label,
                        from_header=from_header,
                        subject=subject,
                        received_at=received_at,
                        screening_cfg=screening_cfg,
                        valuation=valuation,
                    )
                    alert.metrics_source = source
                    results.append(alert)
                if not shadow and not read_only_mailbox:
                    stage = "imap_mark_read"
                    mark_email_seen(mail, msg_id, strict=strict)
                continue

            city_deals = [deal for deal in parsed_deals if deal.city.lower() == city.lower()]

            msg_key = msg.get("Message-ID", "") or str(msg_id, errors="ignore")
            item_id = stable_id(["email", label, msg_key, subject, city])

            title = f"Email match: {city}"
            if city_deals:
                lines = [f"Mailbox: {label}", f"From: {from_header}", f"Subject: {subject}"]
                if received_at:
                    lines.append(f"Received: {received_at}")
                lines.append("Deals:")
                for deal in city_deals[:3]:
                    headline = deal.address
                    if deal.price:
                        headline = f"{headline} | {deal.price}"
                    lines.append(headline)
                    if deal.mls_number:
                        lines.append(f"MLS #: {deal.mls_number}")
                    if deal.details_url:
                        lines.append(f"Details: {deal.details_url}")
                    if deal.image_url:
                        lines.append(f"Image: {deal.image_url}")
                    if deal.summary:
                        lines.append(f"Info: {deal.summary[:180]}")
                content = "\n".join(lines)
            else:
                preview = normalize_text(body)[:500]
                timestamp_line = f"\nReceived: {received_at}" if received_at else ""
                content = f"Mailbox: {label}\nFrom: {from_header}\nSubject: {subject}{timestamp_line}\n{preview}"

            results.append(
                AlertItem(
                    source=f"email:{label}",
                    item_id=item_id,
                    title=title,
                    body=content,
                    city=city,
                    # Once pre-screening is enabled, a city-only match is not
                    # enough evidence to interrupt the user.
                    notify=not screening_enabled,
                    metrics_source=source,
                )
            )
            if not shadow and not read_only_mailbox:
                stage = "imap_mark_read"
                mark_email_seen(mail, msg_id, strict=strict)
        return results
    except Exception:
        mailbox_metrics["error_code"] = stage
        raise
    finally:
        count_metric(mailbox_metrics, "messages_scanned", scanned)
        count_metric(mailbox_metrics, "messages_matched", matched)
        if shadow:
            metrics = state.setdefault("last_run", {})
            metrics["scanned_messages"] = metrics.get("scanned_messages", 0) + scanned
            metrics["matched_messages"] = metrics.get("matched_messages", 0) + matched
        if mail is not None:
            try:
                mail.close()
            except Exception:
                pass
            try:
                mail.logout()
            except Exception:
                pass
        count_metric(mailbox_metrics, "duration_ms", elapsed_ms(started))
        log_label = "shadow-mailbox" if shadow else "live-mailbox" if strict else label
        print(
            f"[INFO] Email account {log_label} ({host}): scanned {scanned} messages, "
            f"matched {matched}.",
            file=sys.stderr,
        )


def scan_emails(
    config: dict[str, Any],
    seen: set[str] | None = None,
    state: dict[str, Any] | None = None,
) -> list[AlertItem]:
    email_cfg = config.get("email", {})
    results: list[AlertItem] = []
    accounts = collect_email_accounts(config)
    if not accounts:
        return []

    screening_cfg = config.get("screening", {})
    valuation_cfg = config.get("valuation", {})
    state = state if state is not None else {}
    prune_cma_state(state, valuation_cfg)

    max_per_run = max(0, int(valuation_cfg.get("max_requests_per_run", 3)))
    max_per_day = max(0, int(valuation_cfg.get("max_requests_per_day", 10)))
    remaining_today = max(0, max_per_day - _cloud_cma_request_count_today(state))
    request_budget = [min(max_per_run, remaining_today)]
    for account_cfg in accounts:
        results.extend(
            scan_email_account(
                account_cfg,
                screening_cfg,
                valuation_cfg,
                seen,
                state,
                request_budget,
                execution_mode=config.get("execution_mode", "live"),
                strict_errors=bool(config.get("strict_errors", False)),
                read_only_mailbox=bool(config.get("read_only_mailbox", False)),
            )
        )
    return results


def scan_sheet(config: dict[str, Any], *, metrics: dict[str, Any] | None = None) -> list[AlertItem]:
    sheet_cfg = config.get("gsheet", {})
    if not sheet_cfg.get("enabled", False):
        return []
    shadow = config.get("execution_mode") == "shadow"
    strict = shadow or bool(config.get("strict_errors", False))
    screening_enabled = bool(config.get("screening", {}).get("enabled", False))
    content_columns = sheet_cfg.get("content_columns", [])
    city_column = sheet_cfg.get("city_column", "city")
    row_id_column = sheet_cfg.get("row_id_column", "id")
    cities = sheet_cfg.get("cities", [])
    source_key = ""

    public_data: tuple[list[dict[str, Any]], str] | None = None
    try:
        public_data = load_public_sheet_rows(sheet_cfg)
    except Exception as exc:
        if strict:
            raise RuntimeError(f"Sheet fetch failed ({type(exc).__name__})") from None
        print(
            f"[WARN] Google Sheet public fetch failed ({exc.__class__.__name__}: {exc}). "
            "Will try service-account access if configured.",
            file=sys.stderr,
        )

    if public_data is not None:
        rows, source_key = public_data
    else:
        credentials_file = normalize_text(str(sheet_cfg.get("credentials_json", "")))
        spreadsheet_id = normalize_text(str(sheet_cfg.get("spreadsheet_id", "")))
        worksheet_name = sheet_cfg.get("worksheet", "Sheet1")

        if not credentials_file or not spreadsheet_id:
            if strict:
                raise RuntimeError("Sheet access is not configured")
            print(
                "[WARN] Google Sheet not accessible: no public URL and missing "
                "service-account settings. Continuing without sheet matches.",
                file=sys.stderr,
            )
            return []

        try:
            import gspread
            import json as json_module
            from google.oauth2.service_account import Credentials

            scopes = [
                "https://www.googleapis.com/auth/spreadsheets.readonly",
                "https://www.googleapis.com/auth/drive.readonly",
            ]

            # Some exported JSON key files include a UTF-8 BOM; load with
            # utf-8-sig so service-account auth remains robust.
            with Path(credentials_file).open("r", encoding="utf-8-sig") as f:
                service_account_info = json_module.load(f)

            with bypass_invalid_local_proxies():
                creds = Credentials.from_service_account_info(service_account_info, scopes=scopes)
                gc = gspread.authorize(creds)

                sh = gc.open_by_key(spreadsheet_id)
                ws = sh.worksheet(worksheet_name)
                rows = ws.get_all_records()
            source_key = f"{spreadsheet_id}:{worksheet_name}"
        except Exception as exc:
            if strict:
                raise RuntimeError(f"Sheet access failed ({type(exc).__name__})") from None
            hint = ""
            if exc.__class__.__name__ == "SpreadsheetNotFound":
                hint = (
                    " Check GSHEET_SPREADSHEET_ID and share the sheet with the "
                    "service-account client_email from GSHEET_SERVICE_ACCOUNT_JSON."
                )
            print(
                f"[WARN] Google Sheet service-account access failed "
                f"({exc.__class__.__name__}: {exc}).{hint} Continuing without sheet matches.",
                file=sys.stderr,
            )
            return []

    results: list[AlertItem] = []
    if metrics is not None:
        metrics["rows_scanned"] = len(rows)

    for row in rows:
        city_match = detect_row_city(row, cities, city_column)
        if not city_match:
            continue

        row_id_val = get_row_value(row, row_id_column)
        if not row_id_val:
            row_id_val = stable_id([json.dumps(row, sort_keys=True, ensure_ascii=True)])

        snippets = row_snippets(row, content_columns)
        if not snippets:
            snippets.append(normalize_text(json.dumps(row, ensure_ascii=True)))

        body = "\n".join(snippets)
        item_id = stable_id(["gsheet", source_key, row_id_val, city_match])

        results.append(
            AlertItem(
                source="gsheet",
                item_id=item_id,
                title=f"Sheet match: {city_match}",
                body=body[:900],
                city=city_match,
                # Sheet rows are ingestion/audit records, not independent
                # completed underwriting results.
                notify=not screening_enabled,
                metrics_source="gsheet",
            )
        )

    return results


def send_sms_alert(twilio_cfg: dict[str, Any], item: AlertItem) -> None:
    from twilio.rest import Client

    client = Client(twilio_cfg["account_sid"], twilio_cfg["auth_token"])

    msg = (
        f"{item.title}\n"
        f"City: {item.city}\n"
        f"Source: {item.source}\n"
        f"{item.body}"
    )
    if len(msg) > 1500:
        msg = msg[:1490] + "..."

    create_kwargs: dict[str, Any] = {
        "to": twilio_cfg["to_number"],
        "body": msg,
    }
    messaging_service_sid = normalize_text(str(twilio_cfg.get("messaging_service_sid", "")))
    if messaging_service_sid:
        create_kwargs["messaging_service_sid"] = messaging_service_sid
    else:
        create_kwargs["from_"] = twilio_cfg["from_number"]

    client.messages.create(**create_kwargs)


def send_telegram_alert(
    telegram_cfg: dict[str, Any], item: AlertItem, *, require_confirmation: bool = False,
) -> None:
    bot_token = normalize_text(str(telegram_cfg["bot_token"]))
    chat_id = normalize_text(str(telegram_cfg["chat_id"]))

    msg = (
        f"{item.title}\n"
        f"City: {item.city}\n"
        f"Source: {item.source}\n"
        f"{item.body}"
    )
    if len(msg) > 3900:
        msg = msg[:3890] + "..."

    payload = json.dumps(
        {
            "chat_id": chat_id,
            "text": msg,
            "disable_web_page_preview": True,
        }
    ).encode("utf-8")
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    req = Request(url=url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    with urlopen(req, timeout=30) as response:
        if require_confirmation:
            # Do not include provider payloads/errors in logs: they can echo
            # the bot token, mailbox content, and other private data.
            payload = response.read(1024 * 1024 + 1)
            if len(payload) > 1024 * 1024:
                raise RuntimeError("Telegram confirmation exceeded the size limit")
            result = json.loads(payload)
            message = result.get("result") if isinstance(result, dict) else None
            if not (
                isinstance(result, dict) and result.get("ok") is True
                and isinstance(message, dict)
                and type(message.get("message_id")) is int
                and message["message_id"] > 0
            ):
                raise RuntimeError("Telegram delivery was not confirmed")


def send_alert(config: dict[str, Any], item: AlertItem) -> bool:
    telegram_cfg = config.get("telegram", {})
    if telegram_cfg.get("enabled", False):
        send_telegram_alert(
            telegram_cfg, item,
            require_confirmation=bool(config.get("strict_errors", False)),
        )
        return True

    twilio_cfg = config.get("twilio", {})
    if twilio_cfg.get("enabled", False):
        send_sms_alert(twilio_cfg, item)
        return True

    return False


def elapsed_ms(started: float) -> int:
    return round((time.monotonic() - started) * 1000)


def count_metric(metrics: dict[str, Any], name: str, count: int = 1) -> None:
    metrics[name] = metrics.get(name, 0) + count


@contextmanager
def report_step_failure(summary: dict[str, Any], code: str):
    try:
        yield
    except Exception:
        summary["error_code"] = code
        raise


def run_monitor(config: dict[str, Any], state: dict[str, Any]) -> int:
    """Run with caller-owned state; shadow mode has no production side effects."""
    mode = config.get("execution_mode", "live")
    if mode not in {"live", "shadow"}:
        raise ValueError("Invalid execution_mode")
    started = time.monotonic()
    summary = {"mode": mode, "started_at": datetime.now(UTC).isoformat(), "sources": {}, "errors": 0}
    state["last_run"] = summary
    try:
        return _run_monitor(config, state, summary)
    except Exception:
        count_metric(summary, "errors")
        summary.setdefault("error_code", "monitor_setup")
        raise
    finally:
        if state.get("cma_uncertain"):
            summary["cma_held"] = len(state["cma_uncertain"])
        summary.update(finished_at=datetime.now(UTC).isoformat(), duration_ms=elapsed_ms(started))
        print(json.dumps({
            "event": "flip_auto_run_summary",
            "severity": "ERROR" if summary["errors"] else "WARNING" if summary.get("cma_held") else "INFO",
            **summary,
        }, separators=(",", ":")))


def _run_monitor(config: dict[str, Any], state: dict[str, Any], summary: dict[str, Any]) -> int:
    mode = summary["mode"]
    shadow = mode == "shadow"
    strict = bool(config.get("strict_errors", False))
    effect_guard = None if shadow else config.get("_effect_guard")
    if effect_guard is not None and not strict:
        raise ValueError("A live effect guard requires strict_errors")
    seen_order = list(dict.fromkeys(state.get("seen", [])))
    seen = set(seen_order)
    max_seen = max(100, int(config.get("state_max_seen", 2000)))

    telegram_cfg = config.get("telegram", {})
    twilio_cfg = config.get("twilio", {})
    if shadow:
        print("[SHADOW] No notifications, email flag writes, new CMAs, or callback deletion.")
    elif not telegram_cfg.get("enabled", False) and not twilio_cfg.get("enabled", False):
        if strict:
            raise ValueError("Live production requires an enabled notifier")
        print("No notifier enabled; running in dry-run mode.")
    if effect_guard is not None and not telegram_cfg.get("enabled", False):
        raise ValueError("Guarded live production requires Telegram")

    matches: list[AlertItem] = []
    try:
        matches.extend(scan_emails(config, seen, state))
    except Exception as exc:
        count_metric(summary, "errors")
        summary["error_code"] = "email_scan"
        error_detail = exc.__class__.__name__ if shadow or strict else f"{exc.__class__.__name__}: {exc}"
        print(
            f"[WARN] Email scan failed ({error_detail}). {'Stopping.' if strict else 'Continuing.'}",
            file=sys.stderr,
        )
        if strict:
            return 1
    sources = summary["sources"]
    if config.get("gsheet", {}).get("enabled"):
        sheet_metrics = sources.setdefault("gsheet", {})
        sheet_started = time.monotonic()
        try:
            sheet_matches = scan_sheet(config, metrics=sheet_metrics)
            sheet_metrics["rows_matched"] = len(sheet_matches)
            matches.extend(sheet_matches)
        except Exception as exc:
            count_metric(summary, "errors")
            summary["error_code"] = "sheet_scan"
            sheet_metrics["error_code"] = "sheet_scan"
            error_detail = exc.__class__.__name__ if shadow or strict else f"{exc.__class__.__name__}: {exc}"
            print(
                f"[WARN] Sheet scan failed ({error_detail}). {'Stopping.' if strict else 'Continuing.'}",
                file=sys.stderr,
            )
            if strict:
                return 1
        finally:
            sheet_metrics["duration_ms"] = elapsed_ms(sheet_started)

    sent = 0
    suppressed = 0
    would_alert = 0
    summary["matches"] = len(matches)
    for item in matches:
        item_metrics = sources.setdefault(item.metrics_source, {})
        if item.item_id in seen:
            count_metric(item_metrics, "duplicates")
            continue

        if item.notify:
            if shadow:
                would_alert += 1
                count_metric(item_metrics, "would_alert")
                print(f"[SHADOW] Would alert: {item.title}")
            else:
                if effect_guard is not None:
                    with report_step_failure(summary, "effect_begin"):
                        effect_guard.begin("telegram_alert", item.item_id, state)
                delivery_started = time.monotonic()
                try:
                    delivered = send_alert(config, item)
                    if strict and not delivered:
                        raise RuntimeError("Alert delivery was not confirmed")
                except Exception as exc:
                    summary["error_code"] = "alert_delivery"
                    if strict:
                        raise RuntimeError(f"Alert delivery failed ({type(exc).__name__})") from None
                    raise
                finally:
                    count_metric(item_metrics, "alert_duration_ms", elapsed_ms(delivery_started))
                if delivered:
                    count_metric(item_metrics, "alerts_sent")
                if not delivered:
                    print(f"[DRY RUN] {item.title}\n{item.body}\n")
            if not shadow:
                sent += 1
        else:
            print(f"[SUPPRESSED] {item.title}")
            suppressed += 1
            count_metric(item_metrics, "suppressed")

        seen.add(item.item_id)
        seen_order.append(item.item_id)
        state["seen"] = seen_order[-max_seen:]
        if effect_guard is not None:
            with report_step_failure(summary, "effect_checkpoint"):
                if item.notify:
                    effect_guard.complete(state)
                else:
                    effect_guard.checkpoint(state)

    # Keep state bounded.
    state["seen"] = seen_order[-max_seen:]
    summary.update(sent=sent, suppressed=suppressed, would_alert=would_alert)

    print(
        f"Processed {len(matches)} matches, sent {sent} new alerts, "
        f"suppressed {suppressed}."
    )
    if shadow:
        print(f"[SHADOW] Would alert {would_alert}; scan errors {summary['errors']}.")
    return 1 if (shadow or strict) and summary["errors"] else 0


def main() -> int:
    config_path = Path("config.yaml")
    if not config_path.exists():
        print("Missing config.yaml. Copy config.example.yaml to config.yaml and edit values.")
        return 1
    config = load_yaml(config_path)
    if config.get("execution_mode") == "shadow":
        print("Use gcp_runtime.py for shadow execution with isolated state.", file=sys.stderr)
        return 1
    state_path = Path(config.get("state_file", "state/monitor_state.json"))
    state = load_state(state_path)
    result = run_monitor(config, state)
    save_state(state_path, state)
    return result


if __name__ == "__main__":
    sys.exit(main())
