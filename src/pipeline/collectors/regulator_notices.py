"""Collect public oncology notices from GOV.UK, EMA, and WHO."""

from __future__ import annotations

import re
from datetime import date, datetime
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup, Tag

from apps.api.core.settings import drugs_catalog_path
from src.pipeline import settings
from src.pipeline.collectors.api import collect_api
from src.pipeline.extract.api_map import make_record_id
from src.pipeline.models import DraftAlert, RawCapture
from src.pipeline.storage.raw import save_original
from src.scrapers.eligibility import AffectedProduct, load_eligibility
from src.scrapers.oncology import OncologyMedicines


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


def _products(draft: DraftAlert, products: list[AffectedProduct], drugs: OncologyMedicines) -> list[DraftAlert]:
    if not products:
        return [draft]
    # The original notice ID stays with the first previously recognized
    # product. The other affected products get distinct deterministic IDs.
    prior = set(draft.product_name.split(" / "))
    labels = [drugs.match(item.name) for item in products]
    primary = next((i for i, item in enumerate(products)
                    if item.name in prior or (labels[i] and labels[i].label in prior)), 0)
    return [
        draft.model_copy(update={
            "record_id": draft.record_id if i == primary else make_record_id(
                draft.source_id, product.name.casefold(), draft.source_url
            ),
            "product_name": labels[i].label if labels[i] and len(products) == 1 and prior == {labels[i].label} else product.name,
            "affected_product": product,
            "more_info": "Affected batch(es): " + ", ".join(product.batches) if product.batches else draft.more_info,
        })
        for i, product in enumerate(products)
    ]


def _is_lot_heading(heading: Tag) -> bool:
    return re.search(r"\b(?:batches?|lots?)\b", heading.get_text(" ", strip=True), re.I) is not None


def _mhra_affected(detail: BeautifulSoup, url: str) -> list[AffectedProduct]:
    products = []
    for heading in detail.select(".gem-c-govspeak h3, .govspeak h3"):
        preceding = heading.find_previous("h2")
        if (not preceding or "medicine details" not in preceding.get_text(" ", strip=True).lower()
                or _is_lot_heading(heading)):
            continue
        name = heading.get_text(" ", strip=True)
        batches = []
        for sibling in heading.next_siblings:
            if not isinstance(sibling, Tag):
                continue
            if sibling.name in {"h2", "h3"} and not _is_lot_heading(sibling):
                break
            if sibling.name != "table":
                continue
            headers = sibling.select("thead th")
            index = next((i for i, cell in enumerate(headers)
                          if cell.get_text(" ", strip=True).lower().startswith(("batch", "lot"))), None)
            if index is not None:
                for row in sibling.select("tbody tr"):
                    cells = row.find_all(["td", "th"], recursive=False)
                    if index < len(cells):
                        batches.append(cells[index].get_text(" ", strip=True))
        products.append(AffectedProduct(name=name, source_url=url, batches=batches))
    return products


def _safety_products(title: str, url: str) -> list[AffectedProduct]:
    # GOV.UK safety-update headings place the affected medicine list before
    # the colon. The remainder describes the issue and may mention comparators.
    prefix, separator, _ = title.partition(":")
    if not separator:
        return []
    names = re.split(r",\s*|\s+and\s+", prefix)
    return [AffectedProduct(name=name.strip(), source_url=url) for name in names if name.strip()]


def _mhra(source: dict, start: date, drugs: OncologyMedicines) -> list[DraftAlert]:
    notices: dict[str, DraftAlert] = {}
    starting_urls = [source["url"]]
    if source.get("safety_updates_url"):
        starting_urls.append(source["safety_updates_url"])
    for starting_url in starting_urls:
        listing_path = urlsplit(starting_url).path
        safety_update = listing_path == "/drug-safety-update"
        url = starting_url
        pages_seen: set[str] = set()
        while url:
            if url in pages_seen:
                raise ValueError("Repeated MHRA listing page")
            pages_seen.add(url)
            capture, page = _html_page(source, url)
            rows = page.select(".gem-c-document-list__item")
            if not rows:
                raise ValueError("MHRA listing contains no recognisable notice records")
            latest = date.min
            for row in rows:
                published = date.fromisoformat(_required_element(row, "time[datetime]")["datetime"])
                latest = max(latest, published)
                if published < start:
                    continue
                link = _required_element(row, ".gem-c-document-list__item-title a[href]")
                title = link.get_text(" ", strip=True)
                notice_url = _notice_url(starting_url, link["href"], listing_path + "/")
                summary = row.select_one(".gem-c-document-list__item-description")
                if safety_update:
                    products = _safety_products(title, notice_url)
                else:
                    detail_capture, detail = _html_page(source, notice_url)
                    products = _mhra_affected(detail, notice_url)
                match = drugs.match(title)
                draft = _draft(
                    source, capture if safety_update else detail_capture, url=notice_url,
                    published=published, product=match.label if match else title,
                    reason=title, more_info=summary.get_text(" ", strip=True) if summary else None,
                )
                for item in _products(draft, products, drugs):
                    notices[item.record_id] = item
            next_page = page.select_one(".govuk-pagination__next a[href]")
            if next_page is None or latest < start:
                break
            url = urljoin(capture.source_url, next_page["href"])
            next_address = urlsplit(url)
            if (next_address.scheme, next_address.netloc, next_address.path) != (
                "https", urlsplit(starting_url).netloc, listing_path
            ):
                raise ValueError("Unexpected MHRA pagination link")
    return list(notices.values())


def _ema(source: dict, start: date, drugs: OncologyMedicines) -> list[DraftAlert]:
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
        published = datetime.strptime(row["first_published_date"], "%d/%m/%Y").date()
        if published < start:
            continue
        notice_url = _notice_url(source["url"], row["dhpc_url"], "/en/medicines/dhpc/")
        notice_type = row.get("dhpc_type") or "Medicine safety communication"
        names = [value.strip() for value in product.split(" / ") if value.strip()]
        products = [AffectedProduct(
            name=name, source_url=notice_url,
            generic_names=[value.strip() for value in active.split(";") if value.strip()] if len(names) == 1 else [],
        ) for name in names]
        draft = _draft(source, capture, url=notice_url, published=published, product=product,
                       reason=notice_type, more_info=row.get("regulatory_outcome") or None)
        for item in _products(draft, products, drugs):
            notices[item.record_id] = item
    return list(notices.values())


def _who(source: dict, start: date, drugs: OncologyMedicines) -> list[DraftAlert]:
    capture, page = _html_page(source, source["url"])
    rows = page.select(".list-view.vertical-list .list-view--item a[href]")
    if not rows:
        raise ValueError("WHO listing contains no recognisable notice records")

    notices: dict[str, DraftAlert] = {}
    for row in rows:
        title = _required_element(row, ".heading").get_text(" ", strip=True)
        match = drugs.match(title)
        published_text = _required_element(row, ".timestamp").get_text(" ", strip=True)
        published = datetime.strptime(published_text, "%d %B %Y").date()
        if published < start:
            continue
        notice_url = _notice_url(source["url"], row["href"], "/news/item/")
        affected = re.search(r"\b(?:falsified(?: and contaminated)?|substandard)\s+(.+)$", title, re.I)
        names = re.split(r"\s+and\s+", affected[1]) if affected else []
        products = [
            AffectedProduct(name=re.sub(r"\s*\([^()]*\)\s*$", "", name).strip(), source_url=notice_url)
            for name in names if name.strip()
        ]
        draft = _draft(source, capture, url=notice_url, published=published,
                       product=match.label if match else title, reason=title)
        for item in _products(draft, products, drugs):
            notices[item.record_id] = item
    return list(notices.values())


def _ghana(source: dict, start: date, drugs: OncologyMedicines) -> list[DraftAlert]:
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
                match = drugs.match(searchable)
                published = datetime.fromisoformat(row["date_gmt"]).date()
                if published < start:
                    continue
                notice_url = _notice_url(
                    source["url"], row["source_url"], "/wp-content/uploads/"
                )
                declaration = re.sub(r"^ROCHE\s+|\s+ALERT(?:[_ -]Q\d+)?$", "", searchable.strip(), flags=re.I)
                product = (AffectedProduct(name=declaration, source_url=notice_url)
                           if load_eligibility().identify(declaration) else None)
                draft = _draft(source, capture, url=notice_url, published=published,
                               product=match.label if match else title, reason=title)
                for item in _products(draft, [product] if product else [], drugs):
                    notices[item.record_id] = item

            if page_number >= capture.meta.get("total_pages", 1):
                break
            page_number += 1
    return list(notices.values())


def collect_regulator_notices(source: dict) -> list[DraftAlert]:
    drugs = OncologyMedicines.load(drugs_catalog_path())
    start = date.fromisoformat(settings.start_date())
    collector = {"mhra": _mhra, "ema_dhpc": _ema, "who": _who, "ghana": _ghana}[
        source["feed"]
    ]
    return collector(source, start, drugs)
