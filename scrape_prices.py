import asyncio
import csv
import json
import re
import sys
import time
from dataclasses import dataclass, field, asdict
from typing import Optional
from urllib.parse import urljoin, urlparse

import aiohttp
from bs4 import BeautifulSoup
from rich.console import Console
from rich.live import Live
from rich.table import Table
from rich.panel import Panel
from rich import box

# Config 
CONCURRENCY   = 30          # simultaneous requests
TIMEOUT_SEC   = 12
OUTPUT_FILE   = "output.json"
CSV_PATH      = "Companies - Sheet1.csv"

console = Console()

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/123.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

# Regex 
# Heating oil is typically $2–$9/gal
GALLON_PRICE_RE = re.compile(
    r"\$\s*([2-9]\.\d{2,4})\s*(?:/\s*(?:gal(?:lon)?))?"   # $3.499 or $3.499/gal
    r"|\b([2-9]\.\d{2,4})\s*/\s*(?:gal(?:lon)?)",           # 3.499/gallon
    re.IGNORECASE,
)

# Context words that confirm we're near a fuel/oil price (not a service fee)
OIL_CONTEXT_RE = re.compile(
    r"(?:heating\s+oil|fuel\s+oil|home\s+oil|per\s+gal(?:lon)?|"
    r"/\s*gal(?:lon)?|gal(?:lon)?\s*/|price\s+per|per\s+gallon|"
    r"cash\s+price|credit\s+price|cod\s+price|today.?s\s+price|"
    r"current\s+price|oil\s+price|#2\s+oil|no\.?\s*2\s+oil)",
    re.IGNORECASE,
)

MIN_GALLON_RE = re.compile(
    r"(?:minimum|min\.?|at\s+least)\s+(\d+)\s*(?:gal(?:lon)?s?)?|"
    r"(\d+)\s*(?:gal(?:lon)?s?)\s+(?:minimum|min\.?|or\s+more)",
    re.IGNORECASE,
)

ZIP_RE = re.compile(r"\b(\d{5})\b")

PRICE_LINK_RE = re.compile(
    r"(price|pricing|fuel.price|oil.price|rates?|today|order|buy.oil)",
    re.IGNORECASE,
)


# Data models 
@dataclass
class PriceRecord:
    price_per_gallon: float
    gallons: int = 100
    conditions: dict = field(default_factory=dict)


@dataclass
class CompanyResult:
    company: str
    url: str
    prices: list[PriceRecord] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "company": self.company,
            "url": self.url,
            "prices": [
                {
                    "price_per_gallon": r.price_per_gallon,
                    "gallons": r.gallons,
                    **({"conditions": r.conditions} if r.conditions else {}),
                }
                for r in self.prices
            ],
        }


# URL helpers 
def normalise_url(url: str) -> str:
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    return url


def same_domain(base: str, href: str) -> bool:
    return urlparse(href).netloc == urlparse(base).netloc


# Fetch
async def fetch_html(session: aiohttp.ClientSession, url: str) -> Optional[str]:
    try:
        async with session.get(url, headers=HEADERS, timeout=aiohttp.ClientTimeout(total=TIMEOUT_SEC),
                               allow_redirects=True, ssl=False) as resp:
            if resp.status >= 400:
                return None
            ct = resp.headers.get("Content-Type", "")
            if "html" not in ct and "text" not in ct:
                return None
            return await resp.text(errors="replace")
    except Exception:
        return None


# Price extraction 
def extract_price_blocks(soup: BeautifulSoup) -> list[dict]:
    """
    Return a list of dicts: {price, gallons, conditions}
    Strategy:
      1. Tables with price rows
      2. Short text blocks near OIL_CONTEXT_RE signals
    """
    found: list[dict] = []
    seen_prices: set[float] = set()

    def add(price_str: str, context: str) -> None:
        try:
            val = float(price_str.replace(",", "").replace("$", "").strip())
        except ValueError:
            return
        if val < 2.0 or val > 9.0:
            return
        if val in seen_prices:
            return
        seen_prices.add(val)

        gallons = 100
        gal_m = MIN_GALLON_RE.search(context)
        if gal_m:
            raw = gal_m.group(1) or gal_m.group(2)
            if raw:
                gallons = int(raw)

        conditions: dict = {}
        zip_m = ZIP_RE.search(context)
        if zip_m:
            conditions["zip_code"] = zip_m.group(1)
        if gal_m:
            conditions["minimum_gallons"] = gallons

        found.append({"price_per_gallon": val, "gallons": gallons, "conditions": conditions})

    # 1. Tables
    for table in soup.find_all("table"):
        full_text = table.get_text(" ", strip=True)
        if not OIL_CONTEXT_RE.search(full_text) and not GALLON_PRICE_RE.search(full_text):
            continue
        for row in table.find_all("tr"):
            cells = [td.get_text(" ", strip=True) for td in row.find_all(["td", "th"])]
            row_text = " ".join(cells)
            for m in GALLON_PRICE_RE.finditer(row_text):
                val = m.group(1) or m.group(2)
                if val:
                    add(val, row_text + " " + full_text)

    if found:
        return found

    # 2. Inline blocks
    for tag in soup.find_all(["p", "li", "div", "span", "td", "h1", "h2", "h3", "section"]):
        # Avoid deeply nested duplicates — only process leaf-ish nodes
        if tag.find(["p", "div", "section"]):
            continue
        text = tag.get_text(" ", strip=True)
        if not text or len(text) > 600:
            continue
        if not GALLON_PRICE_RE.search(text):
            continue
        # Widen context: grab parent text too
        parent_text = tag.parent.get_text(" ", strip=True) if tag.parent else text
        context = (text + " " + parent_text)[:600]
        if not OIL_CONTEXT_RE.search(context):
            continue
        for m in GALLON_PRICE_RE.finditer(text):
            val = m.group(1) or m.group(2)
            if val:
                add(val, context)

    return found


def has_price_signal(html: str) -> bool:
    """Fast pre-filter on raw HTML before parsing."""
    low = html.lower()
    return bool(
        OIL_CONTEXT_RE.search(html) and GALLON_PRICE_RE.search(html)
    )


# Sub-page discovery
def find_price_links(base_url: str, soup: BeautifulSoup) -> list[str]:
    links = []
    seen = set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        text = a.get_text(strip=True)
        if PRICE_LINK_RE.search(href) or PRICE_LINK_RE.search(text):
            full = urljoin(base_url, href)
            if same_domain(base_url, full) and full not in seen and full != base_url:
                seen.add(full)
                links.append(full)
    return links[:6]   # cap sub-page crawl


# Per-company scraper
async def scrape_company(
    session: aiohttp.ClientSession,
    company_id: str,
    name: str,
    raw_url: str,
) -> Optional[CompanyResult]:
    url = normalise_url(raw_url)

    html = await fetch_html(session, url)
    if not html:
        return None

    # Quick signal check before full parse
    pages_to_parse = [(url, html)]

    if not has_price_signal(html):
        # Try sub-pages
        soup0 = BeautifulSoup(html, "html.parser")
        sub_links = find_price_links(url, soup0)
        sub_htmls = await asyncio.gather(*[fetch_html(session, lnk) for lnk in sub_links])
        pages_to_parse = [
            (lnk, h) for lnk, h in zip(sub_links, sub_htmls)
            if h and has_price_signal(h)
        ]
        if not pages_to_parse:
            return None

    all_prices: list[PriceRecord] = []
    for page_url, page_html in pages_to_parse:
        soup = BeautifulSoup(page_html, "html.parser")
        blocks = extract_price_blocks(soup)
        for b in blocks:
            all_prices.append(PriceRecord(
                price_per_gallon=b["price_per_gallon"],
                gallons=b["gallons"],
                conditions=b["conditions"],
            ))
        if all_prices:
            break

    if not all_prices:
        return None

    return CompanyResult(company=name, url=url, prices=all_prices)


# Main
async def main(csv_path: str) -> None:
    with open(csv_path, newline="", encoding="utf-8") as f:
        companies = list(csv.DictReader(f))

    console.print(Panel(
        f"[bold cyan]Scanning [white]{len(companies)}[/white] companies for heating oil prices[/bold cyan]\n"
        f"Concurrency: {CONCURRENCY}  |  Timeout: {TIMEOUT_SEC}s  |  Output: {OUTPUT_FILE}",
        border_style="cyan",
    ))

    semaphore = asyncio.Semaphore(CONCURRENCY)
    results: list[CompanyResult] = []
    counters = {"done": 0, "found": 0, "total": len(companies)}

    connector = aiohttp.TCPConnector(limit=CONCURRENCY, ttl_dns_cache=300)
    async with aiohttp.ClientSession(connector=connector) as session:

        async def bounded(row: dict) -> None:
            async with semaphore:
                cid  = row.get("Id", "").strip()
                name = row.get("Name", "").strip()
                url  = row.get("CompanyWebsite", "").strip()
                if not url:
                    counters["done"] += 1
                    return
                result = await scrape_company(session, cid, name, url)
                counters["done"] += 1
                if result:
                    results.append(result)
                    counters["found"] += 1
                    console.print(
                        f"  [bold green]✓[/bold green] [white]{name[:50]}[/white]  "
                        f"[cyan]{result.url[:55]}[/cyan]  "
                        f"[bold yellow]{len(result.prices)} price(s)[/bold yellow]"
                    )

        tasks = [bounded(row) for row in companies]

        # Progress ticker
        async def progress() -> None:
            while counters["done"] < counters["total"]:
                pct = counters["done"] / counters["total"] * 100
                console.print(
                    f"[dim]  … {counters['done']}/{counters['total']} ({pct:.0f}%)  "
                    f"found so far: {counters['found']}[/dim]",
                    end="\r",
                )
                await asyncio.sleep(2)

        await asyncio.gather(asyncio.create_task(progress()), *tasks)

    console.print()

    # ── Write output.json ──────────────────────────────────────────────────
    output = [r.to_dict() for r in results]
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2)

    # ── Summary table ──────────────────────────────────────────────────────
    console.print()
    tbl = Table(
        title=f"Results  —  {len(results)} companies with prices",
        box=box.ROUNDED, border_style="green",
        header_style="bold magenta", show_lines=True,
    )
    tbl.add_column("Company",     min_width=30, style="bold white")
    tbl.add_column("URL",         min_width=35, style="cyan")
    tbl.add_column("Price(s) $/gal", min_width=18, style="bold green", justify="right")
    tbl.add_column("Gallons",     style="dim", justify="right")

    for r in results:
        prices_str = "\n".join(f"${p.price_per_gallon:.3f}" for p in r.prices)
        gallons_str = "\n".join(str(p.gallons) for p in r.prices)
        tbl.add_row(r.company[:45], r.url[:50], prices_str, gallons_str)

    console.print(tbl)
    console.print(f"\n[bold]Saved [green]{len(results)}[/green] results → [cyan]{OUTPUT_FILE}[/cyan][/bold]\n")


if __name__ == "__main__":
    path = sys.argv[1] if len(sys.argv) > 1 else CSV_PATH
    asyncio.run(main(path))
