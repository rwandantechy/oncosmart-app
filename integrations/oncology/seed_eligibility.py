"""Apply the reviewed pilot evidence to the existing catalogue.

Usage: python -m integrations.oncology.seed_eligibility path/to/seer-drugs.download
Only named crosswalks enter the catalogue. SEER coding flags are not eligibility.
"""

import argparse
import csv
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CATALOG = ROOT / "src/data/nci_oncology_drugs_catalog.json"
MIRROR = ROOT / "apps/api/data/nci_oncology_drugs_catalog.json"
NCI = "https://www.cancer.gov/about-cancer/treatment/drugs/"
EMA = "https://www.ema.europa.eu/en/medicines/human/EPAR/"
SEER = "https://seer.cancer.gov/seertools/seerrx/"
DPD = "https://www.gov.uk/drug-safety-update/5-fluorouracil-intravenous-capecitabine-tegafur-dpd-testing-recommended-before-initiation-to-identify-patients-at-increased-risk-of-severe-and-fatal-toxicity"

# Pilot products with established direct indications in the referenced monographs.
ELIGIBLE = """
abemaciclib abirateroneacetate acalabrutinib ado-trastuzumab-emtansine
alectinib anastrozole atezolizumab azacitidine bendamustinehydrochloride
bexarotene bicalutamide binimetinib bleomycin bortezomib busulfan
cabazitaxel capecitabine carboplatin cemiplimab-rwlc cetuximab chlorambucil cisplatin
cyclophosphamide cytarabine dacarbazine daratumumab
dasatinib daunorubicinhydrochloride decitabine degarelix docetaxel
doxorubicinhydrochloride doxorubicin-hydrochloride-liposome durvalumab
eflornithine-hydrochloride enasidenibmesylate enzalutamide etoposide
fedratinibhydrochloride fludarabinephosphate fulvestrant gemcitabinehydrochloride
goserelinacetate ibrutinib idarubicinhydrochloride ifosfamide imatinibmesylate
inavolisib irinotecanhydrochloride isatuximab-irfc
larotrectinibsulfate lenalidomide leuprolideacetate
lutetium-lu-177-vipivotide-tetraxetan lutetiumlu177-dotatate
mechlorethaminehydrochloride mercaptopurine mitomycin mitomycin-intravesical-solution
nelarabine nilotinib niraparibtosylatemonohydrate nivolumab nivolumab-and-relatlimab-rmbw
obinutuzumab oxaliplatin paclitaxel palbociclib panitumumab pazopanibhydrochloride
pemetrexeddisodium pembrolizumab pertuzumab ponatinibhydrochloride
radium-223-dichloride rituximab rituximabandhyaluronidasehuman romidepsin
sirolimus-protein-bound-particles sunitinibmalate tamoxifencitrate
tebentafusp-tebn temozolomide thiotepa topotecanhydrochloride trastuzumab
pertuzumabtrastuzumabandhyaluronidase-zzxf trastuzumabandhyaluronidase-oysk
trifluridine-tipiracilhydrochloride niraparib-tosylate-monohydrate-and-abiraterone-acetate
vincristinesulfate axicabtageneciloleucel
""".lower().split()

EXCLUDED = {
    **dict.fromkeys(
        (
            "aprepitant",
            "ondansetronhydrochloride",
            "palonosetronhydrochloride",
            "granisetron",
            "granisetronhydrochloride",
            "rolapitanthydrochloride",
            "netupitant-palonosetronhydrochloride",
        ),
        "Antiemetic or prevention of treatment-related nausea.",
    ),
    **dict.fromkeys(
        ("filgrastim", "pegfilgrastim", "darbepoetinalfa", "epoetinalfa", "palifermin"),
        "Supportive care for treatment complications.",
    ),
    **dict.fromkeys(
        (
            "rasburicase",
            "defibrotide-sodium",
            "dexrazoxanehydrochloride",
            "mesna",
            "glucarpidase",
            "amifostine",
            "plerixafor",
            "uridinetriacetate",
            "tocilizumab",
            "zoledronicacid",
            "pamidronatedisodium",
            "denosumab",
        ),
        "Documented use is supportive or outside the malignant direct-treatment scope.",
    ),
    "propranolol-hydrochloride": "Hemangioma is benign. No established direct cancer indication for the recalled propranolol product.",
}


def annotate(entries, seer):
    records = {row["id"]: row for row in entries}

    def add(id, name, url, ingredient=None):
        if id not in records:
            records[id] = {"id": id, "name": name, "info_url": url, "match_token": id}
        if ingredient:
            records[id]["eligibility_ingredients"] = ingredient

    add("tegafur", "Tegafur", DPD)
    add("teysuno", "Teysuno (Tegafur, Gimeracil, and Oteracil)", EMA + "teysuno")
    add("basiliximab", "Simulect (Basiliximab)", EMA + "simulect")
    add("anagrelide", "Xagrid (Anagrelide)", EMA + "xagrid")
    add(
        "dexamethasone-moxifloxacin-ketorolac-intraocular",
        "Dexamethasone Moxifloxacin Ketorolac",
        "https://api.fda.gov/drug/enforcement.json?search=recall_number%3A%22D-0250-2026%22",
    )
    add(
        "tretinoin-topical",
        "Tretinoin Cream",
        "https://www.accessdata.fda.gov/drugsatfda_docs/label/2017/016921s025lbl.pdf",
    )
    records["fluorouracil"]["eligibility_ingredients"] = ["fluorouracil"]
    records["abirateroneacetate"]["eligibility_ingredients"] = ["abiraterone"]
    records["lutetium-lu-177-vipivotide-tetraxetan"]["eligibility_ingredients"] = [
        "lutetium lu 177 vipivotide tetraxetan"
    ]

    def set_rule(id, status, reason, **fields):
        record = records[id]
        record["oncology_eligibility"] = {
            "status": status,
            "reason": reason,
            "evidence": [record["info_url"]],
            **fields,
        }

    for id in (*ELIGIBLE, "tegafur", "teysuno"):
        set_rule(
            id,
            "eligible",
            "Referenced medicine has an established direct cancer treatment indication.",
        )
    for id, reason in EXCLUDED.items():
        set_rule(id, "excluded", reason)
    set_rule("basiliximab", "excluded", "Prevention of transplant rejection.")
    set_rule(
        "dexamethasone-moxifloxacin-ketorolac-intraocular",
        "excluded",
        "The affected combination is a non-oncology intraocular preparation.",
    )
    set_rule(
        "tretinoin-topical",
        "excluded",
        "Topical acne presentation is distinct from oral leukemia therapy.",
    )
    for id in (
        "leucovorincalcium",
        "dexamethasone",
        "prednisone",
        "anagrelide",
        "talc",
        "hydroxyurea",
        "everolimus",
        "cladribine",
        "alemtuzumab",
        "megestrolacetate",
        "ofatumumab",
        "recombinant-interferon-alfa-2b",
    ):
        set_rule(
            id,
            "conditional",
            "This product or use needs formulation-specific or clinical evidence.",
        )
    set_rule(
        "bevacizumab",
        "eligible",
        "Systemic oncology presentation has established direct use.",
        deny_routes=["intravitreal", "ophthalmic"],
        deny_names=["lytenava"],
        evidence=["https://www.accessdata.fda.gov/drugsatfda_docs/label/2022/125085s340lbl.pdf"],
    )
    set_rule(
        "methotrexate-sodium",
        "eligible",
        "Methotrexate has established direct cancer use and non-cancer uses.",
        deny_routes=["intravitreal", "ophthalmic"],
    )
    set_rule(
        "lanreotideacetate",
        "eligible",
        "The specified injectable presentation has established direct GEP-NET use.",
        require_routes=["systemic"],
        evidence=["https://www.accessdata.fda.gov/drugsatfda_docs/label/2024/215395s007lbl.pdf"],
    )
    set_rule(
        "fluorouracil",
        "eligible",
        "Systemic fluorouracil has established direct cancer use.",
        require_routes=["systemic"],
        deny_routes=["topical"],
        evidence=[DPD],
    )
    set_rule(
        "ruxolitinibphosphate",
        "eligible",
        "Oral ruxolitinib has established direct cancer use.",
        require_routes=["oral"],
        allow_names=["jakafi", "jakavi"],
        deny_routes=["topical"],
        deny_names=["opzelura"],
        evidence=[EMA + "jakavi"],
    )
    set_rule(
        "fluorouracil-topical",
        "conditional",
        "Topical oncology eligibility depends on the specific labelled product.",
        deny_names=["carac"],
        evidence=[NCI + "fluorouracil-topical"],
    )
    set_rule(
        "cladribine",
        "conditional",
        "Mavenclad is for multiple sclerosis. Other presentations need indication evidence.",
        deny_names=["mavenclad"],
        evidence=[EMA + "mavenclad", NCI + "cladribine"],
    )

    # These alias pointers are matched back to the actual SEER export and
    # corroborated with a regulator or NCI product reference before inclusion.
    for id, name, alias, evidence in [
        ("rituximab", "Rituximab", "MabThera", EMA + "mabthera"),
        ("ruxolitinibphosphate", "Ruxolitinib", "Jakavi", EMA + "jakavi"),
        ("goserelinacetate", "Zoladex", "Zoladex", NCI + "goserelinacetate"),
    ]:
        row = seer[name]
        assert alias in [row["Name"], *row["Alternate Name"].split(";")]
        record = records[id]
        record["verified_aliases"] = list(
            dict.fromkeys([*record.get("verified_aliases", []), alias])
        )
        rule = record["oncology_eligibility"]
        rule["evidence"] = list(dict.fromkeys([*rule["evidence"], evidence, SEER]))
    extra_aliases = {
        "pertuzumabtrastuzumabandhyaluronidase-zzxf": ["Phesgo", "Pertuzumab and Trastuzumab"],
        "methotrexate-sodium": ["JAMP Methotrexate"],
        "abirateroneacetate": ["Abirtega"],
        "mitomycin": ["Mitomycin-C"],
        "mitomycin-intravesical-solution": ["Mitomycin medac", "Mito-Medac"],
        "fluorouracil": ["5-Fluorouracil"],
        "lutetium-lu-177-vipivotide-tetraxetan": ["Pluvicto"],
        "denosumab": ["Ponlimsi"],
        "doxorubicin-hydrochloride-liposome": ["Caelyx", "Caelyx pegylated liposomal"],
    }
    refs = {
        "pertuzumabtrastuzumabandhyaluronidase-zzxf": EMA + "phesgo",
        "methotrexate-sodium": "https://recalls-rappels.canada.ca/en/alert-recall/jamp-methotrexate-10-mg-tablets-affected-lots-may-contain-oversized-tablets",
        "abirateroneacetate": "https://api.fda.gov/drug/enforcement.json?search=recall_number%3A%22D-0076-2027%22",
        "mitomycin-intravesical-solution": "https://assets.hpra.ie/products/Human/19351/5c329661-5585-4448-8376-194ab70a995c.pdf",
        "denosumab": EMA + "ponlimsi",
        "doxorubicin-hydrochloride-liposome": EMA + "caelyx-pegylated-liposomal",
    }
    assert "Mito-Medac" in seer["Mitomycin"]["Alternate Name"].split(";")
    for id, aliases in extra_aliases.items():
        record = records[id]
        record["verified_aliases"] = list(
            dict.fromkeys([*record.get("verified_aliases", []), *aliases])
        )
        if id in refs:
            evidence = record["oncology_eligibility"]["evidence"]
            record["oncology_eligibility"]["evidence"] = list(dict.fromkeys([*evidence, refs[id]]))
    return list(records.values())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("seer", type=Path)
    args = parser.parse_args()
    with args.seer.open(encoding="utf-8-sig", newline="") as handle:
        seer = {row["Name"]: row for row in csv.DictReader(handle)}
    entries = annotate(json.loads(CATALOG.read_text()), seer)
    contents = json.dumps(entries, indent=2) + "\n"
    for path in (CATALOG, MIRROR):
        path.write_text(contents, encoding="utf-8")


if __name__ == "__main__":
    main()
