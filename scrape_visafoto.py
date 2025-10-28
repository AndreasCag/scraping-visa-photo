#!/usr/bin/env python3
"""
Scrape visafoto.com document pages listed in a local list.html.

Steps:
1) Read list.html
2) Find <table class="table table-striped">, extract all <a href> URLs and countries
3) For each URL (prefixed with https://visafoto.com), fetch page
4) Extract table.table-bordered.docTable into a dict
5) Find h1 with style containing both 'font-size: 32px' and 'text-align: center'
   and extract document type (text after country, before size tail)
6) Save combined results to JSON

CLI:
    python scrape_visafoto.py --input list.html --output visafoto_docs.json \
        [--limit 10] [--delay 0.5]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import dataclass, asdict
import logging
from logging import Logger
from typing import Dict, List, Optional, Tuple

from bs4 import BeautifulSoup
import requests


BASE_URL = "https://visafoto.com"


@dataclass
class LinkItem:
    country: str
    title: str
    path: str  # relative href from list.html like "/af-passport-..."

    @property
    def url(self) -> str:
        return BASE_URL.rstrip("/") + self.path


@dataclass
class PageRecord:
    url: str
    country: str
    h1_text: Optional[str]
    document_type: Optional[str]
    doc_table: Dict[str, str]


def read_local_html(path: str) -> BeautifulSoup:
    with open(path, "r", encoding="utf-8") as f:
        html = f.read()
    return BeautifulSoup(html, "html.parser")


def parse_list_links(list_html_path: str) -> List[LinkItem]:
    soup = read_local_html(list_html_path)
    table = soup.select_one("table.table.table-striped")
    if not table:
        raise RuntimeError("Could not find <table class='table table-striped'> in list.html")

    links: List[LinkItem] = []
    for tr in table.select("tr"):
        tds = tr.find_all("td")
        if len(tds) < 2:
            continue
        country = tds[0].get_text(strip=True)
        a = tds[1].find("a", href=True)
        if not a:
            continue
        href = a["href"].strip()
        title = a.get_text(strip=True)
        # Enforce relative paths start with '/', otherwise normalize
        if not href.startswith("/"):
            href = "/" + href
        links.append(LinkItem(country=country, title=title, path=href))

    logging.info("Parsed %d links from %s", len(links), list_html_path)
    return links


def fetch(url: str, session: Optional[requests.Session] = None) -> requests.Response:
    sess = session or requests.Session()
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        )
    }
    logging.debug("GET %s", url)
    resp = sess.get(url, headers=headers, timeout=30)
    resp.raise_for_status()
    return resp


def parse_doc_table(soup: BeautifulSoup) -> Dict[str, str]:
    """Parse the doc requirements table into a dict.

    Expects a <table class="table table-bordered docTable"> with rows of key/value.
    """
    table = soup.select_one("table.table.table-bordered.docTable")
    data: Dict[str, str] = {}
    if not table:
        return data

    def extract_bg_color_from_tds(tds: List) -> Optional[str]:
        """Try to extract a hex color from inline styles within the td(s).
        Looks for 'background' or 'background-color' style with a hex color.
        Returns lowercase hex like '#eeeeee' if found, else None.
        """
        # Prefer 6-digit hex if present, else 3-digit
        HEX_RE = re.compile(r"#([0-9a-fA-F]{6}|[0-9a-fA-F]{3})")
        STYLE_PROP_RE = re.compile(r"background(?:-color)?\s*:\s*([^;]+)", re.IGNORECASE)

        def scan_styles(el) -> Optional[str]:
            style = el.get("style")
            if isinstance(style, str):
                # find background or background-color property
                m = STYLE_PROP_RE.search(style)
                if m:
                    val = m.group(1)
                    mhex = HEX_RE.search(val)
                    if mhex:
                        return "#" + mhex.group(1).lower()
            return None

        # Check each td and its descendants
        for td in tds:
            # direct style on td
            c = scan_styles(td)
            if c:
                return c
            # styles on descendants (e.g., <span style="background: #eeeeee;">)
            for desc in td.find_all(True):
                c = scan_styles(desc)
                if c:
                    return c
        return None

    for tr in table.select("tr"):
        # Try th/td pattern first
        th = tr.find("th")
        tds = tr.find_all("td")
        if th and tds:
            key = normalize_space(th.get_text(" ", strip=True))
            # Special handling for background color swatch rendered via inline CSS
            if key.lower() == "background color":
                color = extract_bg_color_from_tds(tds)
                val = color if color else normalize_space(" ".join(td.get_text(" ", strip=True) for td in tds))
            else:
                val = normalize_space(" ".join(td.get_text(" ", strip=True) for td in tds))
            if key:
                data[key] = val
            continue
        # Fallback: first td = key, rest joined as value
        if len(tds) >= 2:
            key = normalize_space(tds[0].get_text(" ", strip=True))
            if key.lower() == "background color":
                color = extract_bg_color_from_tds(tds[1:])
                val = color if color else normalize_space(" ".join(td.get_text(" ", strip=True) for td in tds[1:]))
            else:
                val = normalize_space(" ".join(td.get_text(" ", strip=True) for td in tds[1:]))
            if key:
                data[key] = val
    return data


def extract_h1_and_doc_type(soup: BeautifulSoup, country_hint: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
    # Find h1 by style containing both substrings
    h1_candidates = soup.find_all(
        "h1",
        style=lambda s: isinstance(s, str) and ("font-size: 32px" in s and "text-align: center" in s),
    )
    h1_text = None
    if h1_candidates:
        h1_text = normalize_space(h1_candidates[0].get_text(" ", strip=True))

    doc_type = None
    if h1_text:
        # remove prefix/suffix if present
        text = h1_text
        text = re.sub(r"^Get photo for\s+", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s+in\s+\d+\s+seconds?$", "", text, flags=re.IGNORECASE)

        # If we have a known country, remove the leading country name
        if country_hint:
            prefix = country_hint.strip()
            # Some h1 variants may include the same country multiple times, ensure only leading one is removed
            if text.startswith(prefix + " "):
                text_after_country = text[len(prefix) + 1 :]
            else:
                text_after_country = text
        else:
            # Heuristic: country is the first word(s) until we reach a capitalized document keyword? Hard to generalize.
            # As a fallback, we won't strip country when we don't know; caller usually provides country from list.html.
            text_after_country = text

        # Strip trailing size/units patterns like "3x4 cm", "35x45 mm", "2x2 inch", "354x472 pixel(s)"
        text_after_country = re.sub(
            r"\s*(\(?\d+(?:\.\d+)?\s*[x×]\s*\d+(?:\.\d+)?\s*(?:mm|cm|inch(?:es)?|px|pixels|pixel)\)?)(.*)$",
            "",
            text_after_country,
            flags=re.IGNORECASE,
        ).strip()

        # Also remove trailing parentheses that might be left, and redundant spaces
        text_after_country = text_after_country.strip("-–,; ")
        doc_type = text_after_country if text_after_country else None

    return h1_text, doc_type


def normalize_space(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def scrape(list_html_path: str, limit: Optional[int] = None, delay: float = 0.0) -> List[PageRecord]:
    items = parse_list_links(list_html_path)
    if limit is not None:
        logging.info("Limiting to first %d links", limit)
        items = items[:limit]

    session = requests.Session()
    results: List[PageRecord] = []
    for idx, item in enumerate(items, start=1):
        url = item.url
        try:
            logging.info("[%d/%d] Fetching %s", idx, len(items), url)
            resp = fetch(url, session=session)
            soup = BeautifulSoup(resp.text, "html.parser")
            doc_table = parse_doc_table(soup)
            h1_text, doc_type = extract_h1_and_doc_type(soup, country_hint=item.country)
            rec = PageRecord(
                url=url,
                country=item.country,
                h1_text=h1_text,
                document_type=doc_type,
                doc_table=doc_table,
            )
            results.append(rec)
            logging.info(
                "[%d/%d] OK: %s | type='%s' | table_keys=%d",
                idx,
                len(items),
                url,
                (doc_type or ""),
                len(doc_table),
            )
        except Exception as e:
            logging.exception("[%d/%d] ERROR: %s -> %s", idx, len(items), url, e)
        if delay > 0 and idx < len(items):
            time.sleep(delay)

    return results


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Scrape Visafoto requirements pages from list.html")
    parser.add_argument("--input", default="list.html", help="Path to local list.html")
    parser.add_argument("--output", default="visafoto_docs.json", help="Path to output JSON file")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of links to scrape")
    parser.add_argument("--delay", type=float, default=0.25, help="Delay in seconds between requests")
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Logging level",
    )
    parser.add_argument(
        "--log-file",
        default=None,
        help="Optional path to write logs; logs always go to console as well",
    )
    args = parser.parse_args(argv)

    setup_logging(args.log_level, args.log_file)
    logging.info("Starting scrape: input=%s output=%s delay=%.2fs limit=%s", args.input, args.output, args.delay, args.limit)

    records = scrape(args.input, limit=args.limit, delay=args.delay)
    out = [asdict(r) for r in records]
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    logging.info("Saved %d records to %s", len(records), args.output)
    return 0


def setup_logging(level_str: str, log_file: Optional[str]) -> None:
    """Configure logging with console and optional file handlers."""
    level = getattr(logging, level_str.upper(), logging.INFO)
    fmt = "%(asctime)s %(levelname)s %(message)s"
    datefmt = "%Y-%m-%d %H:%M:%S"

    handlers = [logging.StreamHandler(stream=sys.stdout)]
    if log_file:
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))

    logging.basicConfig(level=level, format=fmt, datefmt=datefmt, handlers=handlers)
    # Reduce verbosity of noisy libraries
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("requests").setLevel(logging.WARNING)


if __name__ == "__main__":
    raise SystemExit(main())
