"""Exercise the configured regulator sources with small offline responses."""

import json
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup

from src.pipeline.flows.ingest import process_source
from src.pipeline.settings import load_sources
from src.scrapers.eligibility import publication_decision
from src.scrapers.nafdac import NafDacScraper


def response(url, *, html="", payload=None):
    result = Mock()
    result.url = url
    result.status_code = 200
    result.text = html or json.dumps(payload)
    result.content = result.text.encode()
    result.headers = {"Content-Type": "text/html" if html else "application/json"}
    result.json.return_value = payload
    return result


class RegulatorNoticesTest(unittest.TestCase):
    def setUp(self):
        self.sources = {source["id"]: source for source in load_sources()}

    def test_real_regulators_enabled_in_both_configurations(self):
        expected = {
            "FDA_US",
            "HEALTH_CANADA",
            "FDA_GH",
            "NAFDAC_NG",
            "MHRA_UK",
            "EMA_EU",
            "WHO",
            "AEMPS_ES",
            "SAHPRA_ZA",
        }
        self.assertEqual(set(self.sources), expected)
        with patch.dict(
            "os.environ", {"PIPELINE_SOURCES_FILE": "src/pipeline/sources.json"}
        ):
            self.assertEqual({source["id"] for source in load_sources()}, expected)

    def test_collectors_produce_dated_linked_oncology_notices(self):
        mhra = self.sources["MHRA_UK"]
        mhra_next = "https://www.gov.uk/drug-device-alerts?page=2"
        anchor = """
        <div class="gem-c-document-list__item-title">
          <a href="/drug-device-alerts/{slug}">{name}</a>
        </div>
        <p class="gem-c-document-list__item-description">Published notice summary</p>
        <time datetime="2026-07-03"></time>
        """

        def row(slug, name):
            return (
                '<li class="gem-c-document-list__item">'
                + anchor.format(slug=slug, name=name)
                + "</li>"
            )

        listing = (
            row("bexarotene", "Medicine recall: Bexarotene")
            + """
        <div class="govuk-pagination__next"><a href="?page=2">Next</a></div>"""
        )
        safety_url = "https://www.gov.uk/drug-safety-update/fluoropyrimidines"
        safety_listing = row("fluoropyrimidines", "5-fluorouracil (intravenous), capecitabine and tegafur: DPD testing").replace(
            "/drug-device-alerts/", "/drug-safety-update/"
        )
        ema = self.sources["EMA_EU"]
        ema_notice = {
            "category": "Human",
            "name_of_medicine": "Caelyx",
            "active_substances": "doxorubicin",
            "atc_code_human": "L01DB",
            "dhpc_type": "Quality defect",
            "first_published_date": "03/07/2026",
            "dhpc_url": "https://www.ema.europa.eu/en/medicines/dhpc/caelyx",
        }
        who = self.sources["WHO"]
        who_entry = """
        <div class="list-view--item"><a href="{url}">
          <p class="heading">Falsified DARZALEX</p><span class="timestamp">3 July 2026</span>
        </a></div>"""
        who_url = "https://www.who.int/news/item/darzalex"
        who_listing = (
            '<div class="list-view vertical-list">'
            + who_entry.format(url="/news/item/darzalex")
            + who_entry.format(url=who_url)
            + "</div>"
        )
        fixtures = {
            mhra["url"]: response(mhra["url"], html=listing),
            mhra["safety_updates_url"]: response(mhra["safety_updates_url"], html=safety_listing),
            "https://www.gov.uk/drug-device-alerts/bexarotene": response(
                "https://www.gov.uk/drug-device-alerts/bexarotene",
                html="""
                <div class="gem-c-govspeak">
                  <h2>Medicine Details</h2><h3>Bexarotene 75 mg soft capsules</h3>
                  <h3>Affected Lot Batch Numbers</h3>
                  <table><thead><tr><th>Batch No.</th></tr></thead>
                  <tbody><tr><td>5GJ0551</td></tr></tbody></table>
                </div>
                """,
            ),
            "https://www.gov.uk/drug-device-alerts/metronidazole": response(
                "https://www.gov.uk/drug-device-alerts/metronidazole",
                html='<div class="govspeak"><h2>Medicine Details</h2><h3>Metronidazole</h3></div>',
            ),
            mhra_next: response(
                mhra_next, html=row("metronidazole", "Medicine recall: Metronidazole")
            ),
            ema["url"]: response(
                ema["url"],
                payload={
                    "data": [
                        ema_notice,
                        {**ema_notice, "category": "Veterinary"},
                        {
                            **ema_notice,
                            "name_of_medicine": "Unrelated medicine",
                            "active_substances": "metronidazole",
                            "dhpc_url": "https://www.ema.europa.eu/en/medicines/dhpc/unrelated",
                        },
                    ]
                },
            ),
            who["url"]: response(who["url"], html=who_listing),
        }

        with (
            TemporaryDirectory() as directory,
            patch.dict("os.environ", {"PIPELINE_DATA_DIR": directory}),
        ):
            with patch(
                "requests.get", side_effect=lambda url, **kwargs: fixtures[url]
            ) as request:
                for source, url in [
                    (mhra, "https://www.gov.uk/drug-device-alerts/bexarotene"),
                    (ema, ema_notice["dhpc_url"]),
                    (who, who_url),
                ]:
                    with self.subTest(source=source["id"]):
                        result = process_source(source)
                        eligible = [draft for draft in result if publication_decision(draft.model_dump()).status == "eligible"]
                        main = next(draft for draft in eligible if draft.source_url == url)
                        self.assertEqual(main.publish_date, "2026-07-03")
                        self.assertTrue(Path(main.raw_path).is_file())
                        if source["id"] == "MHRA_UK":
                            self.assertEqual(main.affected_product.batches, ["5GJ0551"])
                            self.assertEqual(sum(draft.source_url == url for draft in result), 1)
                            self.assertEqual({draft.product_name for draft in eligible if draft.source_url == safety_url},
                                             {"5-fluorouracil (intravenous)", "capecitabine", "tegafur"})
                            self.assertEqual(len(eligible), 4)
                        else:
                            self.assertEqual(len(eligible), 1)
                self.assertEqual(request.call_count, 7)

    def test_aemps_keeps_presentation_batches_and_query_in_official_link(self):
        source = self.sources["AEMPS_ES"]
        url = source["document_url"] + "?metodo=detalleDocumento&idDoc=test"
        data = [{
            "code": "R_1/2026", "date": 1784534400000,
            "dciDoe": "", "latestDocumentUrl": url,
            "defect": "Desviación de calidad",
            "precautionaryMeasures": "Retirada del lote afectado",
            "products": [
                {"name": "Bexarotene 75 mg", "cn": "101", "lots": [{"number": "A123"}]},
                {"name": "Bexarotene 150 mg", "cn": "102", "lots": [{"number": "B234"}]},
                {"name": "Bexarotene 75 mg", "cn": "101", "lots": [{"number": "A123"}, {"number": "A456"}]},
            ],
        }]
        html = f"<script>const normalizedData = {json.dumps(data)};</script>"
        with TemporaryDirectory() as work, patch.dict(
            "os.environ", {"PIPELINE_START_DATE": "2026-07-01", "PIPELINE_RAW_DIR": work}
        ), patch(
            "src.pipeline.collectors.regulator_notices.requests.get",
            return_value=response(source["url"], html=html),
        ):
            drafts = process_source(source)
            self.assertEqual(
                [draft.record_id for draft in drafts],
                [draft.record_id for draft in process_source(source)],
            )
        self.assertEqual(len({draft.record_id for draft in drafts}), 2)
        self.assertEqual([draft.affected_product.batches for draft in drafts], [["A123", "A456"], ["B234"]])
        self.assertTrue(all(draft.source_url == url for draft in drafts))

    def test_sahpra_uses_notice_publication_date_and_omits_ambiguous_batches(self):
        source = self.sources["SAHPRA_ZA"]
        detail_url = "https://www.sahpra.org.za/document/test-recall/"
        listing = """
        <table class="posts-data-table"><tbody><tr>
            <td><a href="/document/test-recall/">Bexarotene</a></td>
            <td data-sort="1">22/09/2026</td>
            <td><a href="/document-tag/general-ectd-human-medicines-guidelines/">Medicines</a></td>
        </tr></tbody></table>
        """
        detail = """
        <script class="yoast-schema-graph" type="application/ld+json">
        {"@graph":[{"datePublished":"2026-09-29T09:46:00+00:00"}]}</script>
        <h1>Bexarotene</h1>
        <article class="doc_categories-product-recall">
        <p><strong>Brief description of the problem (reason for recall)</strong></p>
        <p>Out of specification result.</p>
        <table><tr><th>Batch number</th><th>Expiry date</th></tr>
        <tr><td>A123</td><td>October 2027</td></tr>
        <tr><td colspan="2">Other presentations</td></tr></table>
        </article>
        """
        with TemporaryDirectory() as work, patch.dict(
            "os.environ", {"PIPELINE_START_DATE": "2026-09-28", "PIPELINE_RAW_DIR": work}
        ), patch(
            "src.pipeline.collectors.regulator_notices.requests.get",
            side_effect=[response(source["url"], html=listing), response(detail_url, html=detail)],
        ):
            (draft,) = process_source(source)
        self.assertEqual(draft.publish_date, "2026-09-29")
        self.assertEqual(draft.reason, "Out of specification result.")
        self.assertEqual(draft.affected_product.batches, [])
        self.assertEqual(draft.source_url, detail_url)

    def test_ghana_collects_public_pdf_notices_across_searches(self):
        source = self.sources["FDA_GH"]
        notice_url = (
            "https://fdaghana.gov.gh/wp-content/uploads/2026/03/PHESGO-ALERT.pdf"
        )
        notice = {
            "title": {"rendered": "ROCHE PHESGOINJECTION ALERT"},
            "date_gmt": "2026-03-25T09:04:18",
            "source_url": notice_url,
        }

        def get(url, *, params, **kwargs):
            result = response(
                url,
                payload=[notice]
                if params["page"] >= 2 or params["search"] == "recall"
                else [],
            )
            result.headers["X-WP-TotalPages"] = (
                "2" if params["search"] == "alert" else "1"
            )
            return result

        with (
            TemporaryDirectory() as directory,
            patch.dict("os.environ", {"PIPELINE_DATA_DIR": directory}),
        ):
            with patch("requests.get", side_effect=get) as request:
                result = process_source(source)
        self.assertEqual(request.call_count, 3)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].product_name, "Phesgo")
        self.assertEqual(result[0].publish_date, "2026-03-25")
        self.assertEqual(result[0].source_url, notice_url)

    def test_nafdac_accepts_multiple_product_names_from_notice_tables(self):
        listing = BeautifulSoup(
            """
            <table><tbody><tr>
              <td>25-Mar-26</td>
              <td><a class="ninja_table_permalink" href="/example-alert/">Alert</a></td>
              <td>Recall</td><td>Drug</td><td>Example Manufacturer</td>
            </tr></tbody></table>
            """,
            "html.parser",
        )
        detail = BeautifulSoup(
            """
            <h1>Public Alert – Example notice</h1>
            <table><tr><td>Product Name</td><td>Unknown product</td></tr>
            <tr><td>Product Name</td><td>Herceptin 600 mg</td></tr></table>
            """,
            "html.parser",
        )
        scraper = NafDacScraper(datetime(2026, 1, 1))
        scraper.oncology_drugs = ["herceptin"]
        with patch.object(scraper, "scrape", return_value={"html": detail}):
            rows = scraper._parse_listing_page(listing, "https://nafdac.gov.ng/")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].product_name, "Herceptin")
        self.assertEqual(rows[0].publish_date, "2026-03-25")
        self.assertEqual(rows[0].source_url, "https://nafdac.gov.ng/example-alert/")
