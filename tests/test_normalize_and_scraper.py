import pytest

from bellhaven_sync.normalize import (is_po_box, map_care_offering, name_similarity, phone_key, street_key,
                                      zip5)
from bellhaven_sync.scraper import parse_detail, scrape
from conftest import SITE, FakeSession, build_site, detail_html


@pytest.mark.parametrize("a,b", [
    ("1250 Northwest Franklin St", "1250 NW Franklin Street"),
    ("199 Barks Road West", "199 Barks Rd W"),
    ("1125 Logan Boulevard", "1125 Logan Blvd."),
    ("3313 Wilmington Pk", "3313 Wilmington Pike"),
    ("4850 Northwest Sylvania Avenue", "4850 NW Sylvania Ave"),
])
def test_street_variants_normalize_equal(a, b):
    assert street_key(a) == street_key(b)


def test_street_differences_are_kept():
    assert street_key("875 Elm St") != street_key("640 Walnut Bottom Rd")
    assert street_key("2222 Gallia St") != street_key("2222 Gallia Ave")


def test_misc_normalizers():
    assert is_po_box("PO Box 517") and is_po_box("P.O. Box 9") and not is_po_box("12 Post Office Rd")
    assert zip5("45662-1234") == "45662"
    assert phone_key("(614) 555-7729") == phone_key("614.555.7729") == "6145557729"
    assert map_care_offering("Short-Term Rehabilitation & Nursing") == "Skilled Nursing"
    assert map_care_offering("Memory Support") == "Memory Care"
    assert map_care_offering("Space Tourism") is None


def test_name_similarity_handles_spelling_variants():
    assert name_similarity("Bellhaven Health Care Center of Ashland", "Bellhaven Healthcare Centre of Ashland") == 1.0
    assert name_similarity("Bellhaven Rehab and Nursing of Grove City",
                           "Bellhaven Rehabilitation & Nursing of Grove City") == 1.0
    assert name_similarity("Amberly Manor", "Rosewood Village") < 0.5


def test_parse_detail_maps_multiple_offerings():
    html = detail_html("Acme Shores", "4930 W Lake Rd", "Erie, PA 16505", ["Assisted Living", "Memory Support"],
                       "Angela Quinn", "(614) 792-9343")
    loc = parse_detail(html, "acme-shores", f"{SITE}/communities/acme-shores")
    assert (loc.street, loc.city, loc.state, loc.zip) == ("4930 W Lake Rd", "Erie", "PA", "16505")
    assert loc.care_types == ["Assisted Living", "Memory Care"]
    assert loc.administrator == "Angela Quinn"


def test_parse_detail_rejects_missing_fields():
    html = detail_html("No Address", "", "Somewhere, OH 44000", ["Assisted Living"])
    with pytest.raises(ValueError, match="missing"):
        parse_detail(html, "x", "u")


def test_crawl_finds_homepage_only_community_and_follows_pagination():
    session = FakeSession(build_site())
    result = scrape(SITE, session)
    slugs = sorted(l.slug for l in result.locations)
    assert slugs == ["alpha", "beta", "delta", "gamma-new"]
    assert result.claimed_total == 4 and result.claimed_directory == 3
    assert result.directory_slugs == {"alpha", "beta", "delta"}
    assert result.complete
    assert any("Gamma New" in w and "not in the community directory" in w for w in result.warnings)
    assert not any("/api" in u or "/crm" in u for u in session.requested)


def test_incomplete_scrape_is_detected():
    result = scrape(SITE, FakeSession(build_site(include_beta_address=False)))
    assert not result.complete
    assert any(w.startswith("INCOMPLETE") and "beta" in w for w in result.warnings)
