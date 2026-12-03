"""Shared fixtures: a tiny synthetic website + CRM (no real data, no network)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bellhaven_sync.config import Settings  # noqa: E402
from bellhaven_sync.scraper import Location  # noqa: E402

SITE = "https://example.test"
TARGET, OLDCO, NEWCO = "001TARGET", "001OLDCO", "001NEWCO"


# ----------------------------------------------------------------------------- website
def detail_html(name, street, city_line, offerings, admin="", phone=""):
    badges = "".join(f'<span class="badge">{o}</span>' for o in offerings)
    return f"""<html><body><div class="wrap"><h1>{name}</h1><dl class="detail">
    <dt>Address</dt><dd>{street}<br>{city_line}</dd>
    <dt>Care Offerings</dt><dd>{badges}</dd>
    <dt>Administrator</dt><dd>{admin}</dd><dt>Phone</dt><dd>{phone}</dd></dl></div></body></html>"""


def card(slug, name, city):
    return f'<div class="card"><h3><a href="/communities/{slug}">{name}</a></h3><div class="city">{city}</div></div>'


def build_site(include_beta_address=True):
    pages = {
        f"{SITE}/": f"""<html><body><nav><a href="/">Home</a><a href="/communities">Our Communities</a>
            <a href="/about">About</a></nav><p>Today we proudly serve 4 communities.</p>
            <p>New: welcome <a href="/communities/gamma-new">Gamma New</a>!</p></body></html>""",
        f"{SITE}/about": "<html><body><a href='/'>Home</a> About us</body></html>",
        f"{SITE}/communities": f"""<html><body><p>Page 1 of 2 · 3 communities listed</p>
            {card('alpha', 'Acme of Alpha', 'Alpha, OH')}{card('beta', 'Acme of Beta', 'Beta, MI')}
            <a href="/communities?page=2">Next →</a></body></html>""",
        f"{SITE}/communities?page=2": f"""<html><body><p>Page 2 of 2 · 3 communities listed</p>
            {card('delta', 'Acme of Delta', 'Delta, PA')}<a href="/communities?page=1">← Previous</a></body></html>""",
        f"{SITE}/communities?page=1": f"""<html><body><p>Page 1 of 2 · 3 communities listed</p>
            {card('alpha', 'Acme of Alpha', 'Alpha, OH')}{card('beta', 'Acme of Beta', 'Beta, MI')}
            <a href="/communities?page=2">Next →</a></body></html>""",
        f"{SITE}/communities/alpha": detail_html("Acme of Alpha", "100 Main Street", "Alpha, OH 44001",
                                                 ["Assisted Living"], "Ann Admin", "(111) 111-1111"),
        f"{SITE}/communities/beta": detail_html("Acme of Beta", "200 Oak Ave" if include_beta_address else "",
                                                "Beta, MI 48001", ["Short-Term Rehabilitation & Nursing", "Memory Support"]),
        f"{SITE}/communities/delta": detail_html("Acme of Delta", "300 Pine Rd W", "Delta, PA 16001", ["Memory Support"]),
        f"{SITE}/communities/gamma-new": detail_html("Gamma New", "400 Elm Dr", "Gamma, OH 45001", ["Assisted Living"]),
    }
    return pages


class FakeResponse:
    def __init__(self, url, text, status=200):
        self.url, self.text, self.status_code = url, text, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} for {self.url}")


class FakeSession:
    def __init__(self, pages):
        self.pages = pages
        self.requested = []

    def get(self, url, timeout=None):
        self.requested.append(url)
        if url in self.pages:
            return FakeResponse(url, self.pages[url])
        return FakeResponse(url, "not found", 404)


# ----------------------------------------------------------------------------- CRM
def acct(account_id, name, street="", city="", state="", zip_="", parent=TARGET, care="Assisted Living",
         status="Active", phone="", rev=0, ar=0, **extra):
    a = {"account_id": account_id, "name": name, "parent_id": parent, "billing_street": street,
         "billing_city": city, "billing_state": state, "billing_zip": zip_, "care_type": care,
         "status": status, "phone": phone, "lifetime_revenue": rev, "outstanding_ar": ar,
         "chow_current_account": "", "duplicate_of_account": "", "note": "", "created_by_candidate": False}
    a.update(extra)
    return a


def parents():
    return [acct(TARGET, "Acme Senior Living (Parent Account)", parent=""),
            acct(OLDCO, "OldCo Care Group (Parent Account)", parent=""),
            acct(NEWCO, "NewOwner Health (Parent Account)", parent="")]


def loc(slug, name, street, city, state, zip_, offerings=("Assisted Living",), admin="", phone=""):
    return Location(slug=slug, url=f"{SITE}/communities/{slug}", name=name, street=street, city=city,
                    state=state, zip=zip_, care_offerings=list(offerings), administrator=admin, phone=phone)


@pytest.fixture
def settings(tmp_path):
    return Settings(api_token="test-token", site_url=SITE, api_base=f"{SITE}/api/v1", data_dir=tmp_path,
                    parent_account_name="Acme Senior Living")
