"""Collect public oncology notices from GOV.UK, EMA, and WHO."""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup, Tag

from apps.api.core.settings import drugs_list_path
from src.pipeline import settings
from src.pipeline.collectors.api import collect_api
from src.pipeline.extract.api_map import make_record_id
from src.pipeline.models import DraftAlert, RawCapture
from src.pipeline.storage.raw import save_original
from src.scrapers.utils import match_oncology_token


def _notice_url(base: str, href: str, prefix: str) -> str:
    address = urlsplit(urljoin(base, href))
    if (
        address.scheme != "https"
        or address.netloc != urlsplit(base).netloc
        or not address.path.startswith(prefix)
    ):
        raise ValueError(f"Unexpected notice link at {base}")
    return urlunsplit((address.scheme, address.netloc, address.path, "", ""))


def _html_page(source: dict, url: str) -> tuple[RawCapture, BeautifulSoup]:
    response = requests.get(
        url,
        headers={"User-Agent": settings.user_agent()},
        timeout=settings.http_timeout(),
    )
    response.raise_for_status()
    capture = save_original(
        source_id=source["id"],
        source_org=source["org"],
        source_url=response.url,
        body=response.content,
        content_type=response.headers.get("Content-Type", "text/html"),
        meta={"collector": "regulator_notices"},
    )
    return capture, BeautifulSoup(response.content, "html.parser")


def _required_element(parent: Tag, selector: str) -> Tag:
    element = parent.select_one(selector)
    if element is None:
        raise ValueError(f"Missing expected notice field {selector}")
    return element


def _draft(
    source: dict,
    capture: RawCapture,
    *,
    url: str,
    published: date,
    product: str,
    reason: str,
    more_info: str | None = None,
) -> DraftAlert:
    return DraftAlert(
        record_id=make_record_id(source["id"], "", url),
        source_id=source["id"],
        source_org=source["org"],
        source_url=url,
        source_country=source.get("country"),
        product_name=product,
        publish_date=published.isoformat(),
        reason=reason,
        more_info=more_info,
        scraped_at=capture.collected_at,
        extraction_method="regulator_notices",
        raw_path=capture.body_path,
    )


def _mhra(source: dict, start: date, drugs: set[str]) -> list[DraftAlert]:
    url = source["url"]
    pages_seen: set[str] = set()
    notices: dict[str, DraftAlert] = {}
    while url:
        if url in pages_seen:
            raise ValueError("Repeated MHRA listing page")
        pages_seen.add(url)
        capture, page = _html_page(source, url)
        rows = page.select(".gem-c-document-list__item")
        if not rows:
            raise ValueError("MHRA listing contains no recognisable notice records")

        latest: date | None = None
        for row in rows:
            published = date.fromisoformat(
                _required_element(row, "time[datetime]")["datetime"]
            )
            latest = max(latest, published) if latest else published
            if published < start:
                continue
            link = _required_element(row, ".gem-c-document-list__item-title a[href]")
            title = link.get_text(" ", strip=True)
            product = match_oncology_token(title, drugs)
            if not product:
                continue
            notice_url = _notice_url(
                source["url"], link["href"], "/drug-device-alerts/"
            )
            summary = row.select_one(".gem-c-document-list__item-description")
            notices[notice_url] = _draft(
                source,
                capture,
                url=notice_url,
                published=published,
                product=product,
                reason=title,
                more_info=summary.get_text(" ", strip=True) if summary else None,
            )

        next_page = page.select_one(".govuk-pagination__next a[href]")
        if next_page is None or latest < start:
            break
        url = urljoin(capture.source_url, next_page["href"])
        next_address = urlsplit(url)
        if (
            next_address.scheme != "https"
            or next_address.netloc != urlsplit(source["url"]).netloc
            or next_address.path != "/drug-device-alerts"
        ):
            raise ValueError("Unexpected MHRA pagination link")
    return list(notices.values())


def _ema(source: dict, start: date, drugs: set[str]) -> list[DraftAlert]:
    capture, payload = collect_api(
        source_id=source["id"], source_org=source["org"], url=source["url"]
    )
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError("EMA DHPC response contains no notice records")

    notices: dict[str, DraftAlert] = {}
    for row in rows:
        if row["category"] != "Human":
            continue
        product = row["name_of_medicine"].strip()
        active = row.get("active_substances") or ""
        atc = (row.get("atc_code_human") or "").split(";")
        if not (
            any(code.strip().startswith("L01") for code in atc)
            or match_oncology_token(f"{product} {active}", drugs)
        ):
            continue
        published = datetime.strptime(row["first_published_date"], "%d/%m/%Y").date()
        if published < start:
            continue
        notice_url = _notice_url(source["url"], row["dhpc_url"], "/en/medicines/dhpc/")
        notice_type = row.get("dhpc_type") or "Medicine safety communication"
        notices[notice_url] = _draft(
            source,
            capture,
            url=notice_url,
            published=published,
            product=product,
            reason=notice_type,
            more_info=row.get("regulatory_outcome") or None,
        )
    return list(notices.values())


def _who(source: dict, start: date, drugs: set[str]) -> list[DraftAlert]:
    capture, page = _html_page(source, source["url"])
    rows = page.select(".list-view.vertical-list .list-view--item a[href]")
    if not rows:
        raise ValueError("WHO listing contains no recognisable notice records")

    notices: dict[str, DraftAlert] = {}
    for row in rows:
        title = _required_element(row, ".heading").get_text(" ", strip=True)
        product = match_oncology_token(title, drugs)
        if not product:
            continue
        published_text = _required_element(row, ".timestamp").get_text(" ", strip=True)
        published = datetime.strptime(published_text, "%d %B %Y").date()
        if published < start:
            continue
        notice_url = _notice_url(source["url"], row["href"], "/news/item/")
        notices[notice_url] = _draft(
            source,
            capture,
            url=notice_url,
            published=published,
            product=product,
            reason=title,
        )
    return list(notices.values())


def _ghana(source: dict, start: date, drugs: set[str]) -> list[DraftAlert]:
    notices: dict[str, DraftAlert] = {}
    for term in ("alert", "recall"):
        page_number = 1
        while True:
            capture, rows = collect_api(
                source_id=source["id"],
                source_org=source["org"],
                url=source["url"],
                params={
                    "search": term,
                    "mime_type": "application/pdf",
                    "per_page": 100,
                    "page": page_number,
                    "after": f"{start}T00:00:00",
                    "_fields": "date_gmt,title,source_url",
                },
            )
            if not isinstance(rows, list):
                raise ValueError("Ghana FDA document feed did not return a list")
            for row in rows:
                title = BeautifulSoup(row["title"]["rendered"], "html.parser").get_text(
                    " ", strip=True
                )
                # Attachment titles sometimes join the medicine name and its dosage form.
                searchable = re.sub(
                    r"(?<=\w)(injection|tablets?|capsules?)\b",
                    r" \1",
                    title,
                    flags=re.I,
                )
                product = match_oncology_token(searchable, drugs)
                if not product:
                    continue
                published = datetime.fromisoformat(row["date_gmt"]).date()
                if published < start:
                    continue
                notice_url = _notice_url(
                    source["url"], row["source_url"], "/wp-content/uploads/"
                )
                notices[notice_url] = _draft(
                    source,
                    capture,
                    url=notice_url,
                    published=published,
                    product=product,
                    reason=title,
                )

            if page_number >= capture.meta.get("total_pages", 1):
                break
            page_number += 1
    return list(notices.values())


def collect_regulator_notices(source: dict) -> list[DraftAlert]:
    catalog = json.loads(drugs_list_path().read_text(encoding="utf-8"))
    if (
        not isinstance(catalog, list)
        or not catalog
        or not all(isinstance(name, str) for name in catalog)
    ):
        raise ValueError(
            "The oncology drug-name catalog must be a non-empty list of names"
        )
    start = date.fromisoformat(settings.start_date())
    collector = {"mhra": _mhra, "ema_dhpc": _ema, "who": _who, "ghana": _ghana}[
        source["feed"]
    ]
    return collector(source, start, set(catalog))
