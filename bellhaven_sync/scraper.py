"""Scrape every Bellhaven community from the public website.

Why a crawl instead of just the directory: the directory lists 34 communities, but the
homepage says Bellhaven serves 35 and links a newly added community (Findlay) that is
not in the directory. So we breadth-first crawl every internal page (home, about,
directory pages), collect every /communities/<slug> link we see anywhere, then parse
each detail page. Completeness is checked against the counts the site itself claims.
"""

from __future__ import annotations

import logging
import re
from collections import deque
from dataclasses import asdict, dataclass, field
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .normalize import map_care_offering, street_key, zip5

log = logging.getLogger(__name__)

_DETAIL_PATH = re.compile(r"^/communities/[a-z0-9][a-z0-9-]*/?$")
_CITY_STATE_ZIP = re.compile(r"^(?P<city>.+?),\s*(?P<state>[A-Z]{2})\s+(?P<zip>\d{5}(?:-\d{4})?)$")
_HOME_CLAIM = re.compile(r"serve\s+(\d+)\s+communities", re.IGNORECASE)
_DIRECTORY_CLAIM = re.compile(r"(\d+)\s+communities\s+listed", re.IGNORECASE)
MAX_PAGES = 60  # hard stop for the crawl of non-detail pages


@dataclass
class Location:
    slug: str
    url: str
    name: str
    street: str
    city: str
    state: str
    zip: str
    care_offerings: list[str]
    administrator: str = ""
    phone: str = ""
    found_on: list[str] = field(default_factory=list)  # pages that linked to it

    @property
    def care_types(self) -> list[str]:
        """Care offerings mapped to CRM care_type values (unknown ones dropped)."""
        mapped = [map_care_offering(o) for o in self.care_offerings]
        return [m for m in mapped if m]

    @property
    def primary_care_type(self) -> str:
        return self.care_types[0] if self.care_types else ""

    @property
    def address_line(self) -> str:
        return f"{self.street}, {self.city}, {self.state} {self.zip}"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["care_types"] = self.care_types
        return d


@dataclass
class ScrapeResult:
    locations: list[Location]
    warnings: list[str]
    pages_crawled: int
    claimed_total: int | None  # "we serve N communities" on the homepage
    claimed_directory: int | None  # "N communities listed" on the directory
    directory_slugs: set[str] = field(default_factory=set)

    @property
    def complete(self) -> bool:
        """True when what we parsed agrees with every count the site claims."""
        n = len(self.locations)
        if n == 0:
            return False
        if self.claimed_total is not None and n < self.claimed_total:
            return False
        if self.claimed_directory is not None and len(self.directory_slugs) < self.claimed_directory:
            return False
        return not any(w.startswith("INCOMPLETE") for w in self.warnings)


def make_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(total=4, backoff_factor=0.6, status_forcelist=(429, 500, 502, 503, 504),
                  allowed_methods=frozenset({"GET"}))
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.mount("http://", HTTPAdapter(max_retries=retry))
    session.headers["User-Agent"] = "bellhaven-crm-sync/1.0 (data quality pipeline)"
    return session


def _get(session: requests.Session, url: str, timeout: int = 20) -> str:
    resp = session.get(url, timeout=timeout)
    resp.raise_for_status()
    return resp.text


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def parse_detail(html: str, slug: str, url: str) -> Location:
    """Parse one community detail page. Raises ValueError if required fields are missing."""
    soup = BeautifulSoup(html, "html.parser")
    container = soup.select_one(".wrap") or soup
    h1 = container.find("h1")
    name = _clean(h1.get_text()) if h1 else ""

    fields: dict[str, object] = {}
    for dt in container.select("dl.detail dt"):
        dd = dt.find_next_sibling("dd")
        if dd is None:
            continue
        label = _clean(dt.get_text()).lower()
        if label == "address":
            lines = [_clean(s) for s in dd.stripped_strings]
            fields["address_lines"] = [ln for ln in lines if ln]
        elif label.startswith("care"):
            badges = [_clean(b.get_text()) for b in dd.select(".badge")]
            fields["care"] = badges or [_clean(dd.get_text())]
        else:
            fields[label] = _clean(dd.get_text())

    lines = fields.get("address_lines") or []
    street, city, state, zipcode = "", "", "", ""
    if len(lines) >= 2:
        street = lines[0]
        m = _CITY_STATE_ZIP.match(lines[-1])
        if m:
            city, state, zipcode = m.group("city"), m.group("state"), zip5(m.group("zip"))

    loc = Location(
        slug=slug, url=url, name=name, street=street, city=city, state=state, zip=zipcode,
        care_offerings=list(fields.get("care") or []),
        administrator=str(fields.get("administrator", "")),
        phone=str(fields.get("phone", "")),
    )
    missing = [f for f in ("name", "street", "city", "state", "zip") if not getattr(loc, f)]
    if not loc.care_offerings:
        missing.append("care_offerings")
    if missing:
        raise ValueError(f"{slug}: missing {', '.join(missing)}")
    return loc


def _parse_listing_cards(soup: BeautifulSoup) -> dict[str, dict]:
    """Directory cards: slug -> {name, city_state, offerings} for cross-checking detail pages."""
    cards = {}
    for card in soup.select(".card"):
        link = card.select_one("h3 a[href]")
        if not link:
            continue
        slug = urlparse(link["href"]).path.rstrip("/").split("/")[-1]
        city_el = card.select_one(".city")
        cards[slug] = {
            "name": _clean(link.get_text()),
            "city_state": _clean(city_el.get_text()) if city_el else "",
            "offerings": [_clean(b.get_text()) for b in card.select(".badge")],
        }
    return cards


def scrape(site_url: str, session: requests.Session | None = None) -> ScrapeResult:
    session = session or make_session()
    site_url = site_url.rstrip("/")
    host = urlparse(site_url).netloc
    warnings: list[str] = []

    queue = deque([site_url + "/", site_url + "/communities"])
    seen_pages: set[str] = set()
    detail_links: dict[str, set[str]] = {}  # slug -> pages linking to it
    directory_slugs: set[str] = set()
    listing_cards: dict[str, dict] = {}
    claimed_total = claimed_directory = None

    while queue and len(seen_pages) < MAX_PAGES:
        url = queue.popleft()
        if url in seen_pages:
            continue
        seen_pages.add(url)
        try:
            html = _get(session, url)
        except requests.RequestException as exc:
            warnings.append(f"INCOMPLETE: could not fetch {url}: {exc}")
            continue
        soup = BeautifulSoup(html, "html.parser")
        text = soup.get_text(" ")
        path = urlparse(url).path or "/"
        if path in ("", "/") and (m := _HOME_CLAIM.search(text)):
            claimed_total = int(m.group(1))
        is_directory = path.rstrip("/") == "/communities"
        if is_directory:
            if m := _DIRECTORY_CLAIM.search(text):
                claimed_directory = int(m.group(1))
            listing_cards.update(_parse_listing_cards(soup))

        for a in soup.find_all("a", href=True):
            target = urljoin(url, a["href"])
            parsed = urlparse(target)
            if parsed.netloc != host:
                continue
            clean = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
            if _DETAIL_PATH.match(parsed.path):
                slug = parsed.path.rstrip("/").split("/")[-1]
                detail_links.setdefault(slug, set()).add(path + (f"?{urlparse(url).query}" if urlparse(url).query else ""))
                if is_directory:
                    directory_slugs.add(slug)
                continue
            if parsed.path.startswith("/api") or parsed.path.startswith("/crm"):
                continue  # never crawl into the API or CRM
            page = clean + (f"?{parsed.query}" if parsed.query else "")
            if page not in seen_pages:
                queue.append(page)

    if any(u not in seen_pages for u in queue):
        warnings.append(f"INCOMPLETE: crawl stopped at the {MAX_PAGES}-page safety limit")

    locations: list[Location] = []
    for slug in sorted(detail_links):
        url = f"{site_url}/communities/{slug}"
        try:
            loc = parse_detail(_get(session, url), slug, url)
        except (requests.RequestException, ValueError) as exc:
            warnings.append(f"INCOMPLETE: detail page failed for {slug}: {exc}")
            continue
        loc.found_on = sorted(detail_links[slug])
        locations.append(loc)
        card = listing_cards.get(slug)
        if card and card["name"] != loc.name:
            warnings.append(f"Directory card name '{card['name']}' differs from detail page '{loc.name}' ({slug})")
        if slug not in directory_slugs:
            warnings.append(
                f"'{loc.name}' is linked from {', '.join(loc.found_on)} but is not in the community directory"
            )

    # Duplicate detection: two slugs at the same physical address.
    by_addr: dict[tuple, list[str]] = {}
    for loc in locations:
        by_addr.setdefault((street_key(loc.street), loc.zip), []).append(loc.slug)
    for key, slugs in by_addr.items():
        if len(slugs) > 1:
            warnings.append(f"Website lists the same address for several pages: {slugs}")

    result = ScrapeResult(
        locations=locations, warnings=warnings, pages_crawled=len(seen_pages),
        claimed_total=claimed_total, claimed_directory=claimed_directory,
        directory_slugs=directory_slugs,
    )
    if claimed_total is not None and len(locations) != claimed_total:
        warnings.append(f"Homepage claims {claimed_total} communities; parsed {len(locations)}")
    log.info("Scraped %d locations from %d pages (homepage claims %s, directory lists %s)",
             len(locations), len(seen_pages), claimed_total, claimed_directory)
    return result
