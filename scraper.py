"""
scraper.py  –  ChromeFetch Service Layer
-----------------------------------------
Implements:
  • KeywordService  – expand a seed via Google Suggest
  • ExtensionScraperService – scrape Chrome Web Store per keyword
Uses Playwright for JS-rendered pages with a BS4 fallback.
"""

import asyncio
import re
import math
import logging
from typing import AsyncGenerator
from datetime import datetime

import httpx
from models import ExtensionResult, ScrapeProgress

logger = logging.getLogger("chromefetch.scraper")

# ─────────────────────────────────────────────────────────────────────────────
# 1.  KEYWORD SERVICE
# ─────────────────────────────────────────────────────────────────────────────

SUGGEST_URL = (
    "https://suggestqueries.google.com/complete/search"
    "?client=chrome-omni&q={keyword}"
)


class KeywordService:
    """Generate keyword candidates via Google Suggest."""

    async def expand(self, seed: str | None, max_keywords: int) -> list[str]:
        seeds = [seed] if seed else [c for c in "abcdefghijklmnopqrstuvwxyz"]
        keywords: list[str] = []

        async with httpx.AsyncClient(timeout=10) as client:
            for s in seeds:
                if len(keywords) >= max_keywords:
                    break
                try:
                    resp = await client.get(
                        SUGGEST_URL.format(keyword=s),
                        headers={"User-Agent": "Mozilla/5.0"},
                    )
                    data = resp.json()
                    suggestions: list[str] = data[1] if len(data) > 1 else []
                    for kw in suggestions:
                        # ── FIX: skip URL-shaped suggestions ──────────────
                        if not kw:
                            continue
                        if kw.startswith("http://") or kw.startswith("https://"):
                            continue
                        if kw not in keywords:
                            keywords.append(kw)
                            if len(keywords) >= max_keywords:
                                break
                except Exception as exc:
                    logger.warning("Suggest failed for '%s': %s", s, exc)
                    if s not in keywords and not s.startswith("http"):
                        keywords.append(s)

        if not keywords:
            keywords = [seed or "chrome extension"]

        return keywords[:max_keywords]


# ─────────────────────────────────────────────────────────────────────────────
# 2.  HELPERS
# ─────────────────────────────────────────────────────────────────────────────

STORE_SEARCH = "https://chromewebstore.google.com/search/{query}"

# ── Regex patterns ─────────────────────────────────────────────────────────
# CWS renders user counts as "400,000+ users" or "1M+ users" or "12,345 users"
_WAU_PATTERN = re.compile(
    r"([\d,]+(?:\.\d+)?)\s*([KkMm])?\+?\s*(?:weekly\s+)?(?:active\s+)?users?",
    re.I,
)
_RATING_PATTERN = re.compile(r"([\d.]+)\s*(?:out\s*of\s*5|stars?)", re.I)
_REVIEW_PATTERN = re.compile(r"([\d,]+)\s*ratings?", re.I)
_MV_PATTERN = re.compile(r"manifest[\s_]?v?(\d)", re.I)
_DATE_PATTERNS = [
    re.compile(r"(\w+ \d{1,2},\s*\d{4})"),
    re.compile(r"(\d{4}-\d{2}-\d{2})"),
]

# Extension IDs are 32-char lowercase strings
_EXT_ID_PATTERN = re.compile(r"/detail/[^/]+/([a-z]{32})")


def _parse_wau(text: str) -> int:
    m = _WAU_PATTERN.search(text)
    if not m:
        return 0
    num_str = m.group(1).replace(",", "")
    multiplier = m.group(2) or ""
    try:
        num = float(num_str)
        if multiplier.upper() == "K":
            num *= 1_000
        elif multiplier.upper() == "M":
            num *= 1_000_000
        return int(num)
    except ValueError:
        return 0


def _parse_rating(text: str) -> float | None:
    m = _RATING_PATTERN.search(text)
    if not m:
        return None
    try:
        val = float(m.group(1))
        return val if 0.0 <= val <= 5.0 else None
    except ValueError:
        return None


def _parse_reviews(text: str) -> int:
    m = _REVIEW_PATTERN.search(text)
    if not m:
        return 0
    try:
        return int(m.group(1).replace(",", ""))
    except ValueError:
        return 0


def _parse_manifest(text: str) -> int | None:
    m = _MV_PATTERN.search(text)
    return int(m.group(1)) if m else None


def _parse_date(text: str) -> str | None:
    for pat in _DATE_PATTERNS:
        m = pat.search(text)
        if m:
            raw = m.group(1)
            for fmt in ("%B %d, %Y", "%b %d, %Y", "%Y-%m-%d"):
                try:
                    return datetime.strptime(raw, fmt).strftime("%Y-%m-%d")
                except ValueError:
                    pass
            return raw
    return None


def _is_valid_ext_name(name: str) -> bool:
    """Reject navigation/UI text that isn't an extension name."""
    noise = {
        "extensions", "themes", "home", "featured", "top rated",
        "new & updated", "sign in", "search", "more", "all", "",
    }
    return len(name) > 3 and name.lower() not in noise


# ─────────────────────────────────────────────────────────────────────────────
# 3.  SCRAPER SERVICE
# ─────────────────────────────────────────────────────────────────────────────

class ExtensionScraperService:
    """
    Scrape the Chrome Web Store for each keyword.
    Yields ScrapeProgress objects so the API can stream updates.
    """

    RESULTS_PER_KEYWORD = 5

    async def scrape_all(
        self,
        keywords: list[str],
    ) -> AsyncGenerator[ScrapeProgress | list[ExtensionResult], None]:
        all_results: list[ExtensionResult] = []

        for idx, keyword in enumerate(keywords):
            results = await self._scrape_keyword(keyword)
            all_results.extend(results)

            progress = ScrapeProgress(
                total_keywords=len(keywords),
                completed=idx + 1,
                current_keyword=keyword,
                results_so_far=len(all_results),
            )
            yield progress

        yield all_results

    # ── per-keyword scrape ────────────────────────────────────────────────────

    async def _scrape_keyword(self, keyword: str) -> list[ExtensionResult]:
        try:
            return await self._scrape_with_playwright(keyword)
        except Exception as exc:
            logger.warning("Playwright failed for '%s': %s – trying BS4", keyword, exc)
            try:
                return await self._scrape_with_bs4(keyword)
            except Exception as exc2:
                logger.error("BS4 also failed for '%s': %s", keyword, exc2)
                return []

    # ── Playwright path ────────────────────────────────────────────────────────

    async def _scrape_with_playwright(self, keyword: str) -> list[ExtensionResult]:
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            raise RuntimeError("Playwright not installed")

        url = STORE_SEARCH.format(query=keyword.replace(" ", "+"))
        results: list[ExtensionResult] = []

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            page = await browser.new_page(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                )
            )
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=20_000)
                # Wait for extension cards to render
                await page.wait_for_timeout(3000)
                content = await page.content()
            finally:
                await browser.close()

        results = self._parse_html(content, keyword)
        return results[: self.RESULTS_PER_KEYWORD]

    # ── BeautifulSoup fallback ─────────────────────────────────────────────────

    async def _scrape_with_bs4(self, keyword: str) -> list[ExtensionResult]:
        from bs4 import BeautifulSoup

        url = STORE_SEARCH.format(query=keyword.replace(" ", "+"))
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "en-US,en;q=0.9",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
        async with httpx.AsyncClient(timeout=20, headers=headers, follow_redirects=True) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            html = resp.text

        results = self._parse_html(html, keyword)
        return results[: self.RESULTS_PER_KEYWORD]

    # ── HTML parser (shared between Playwright + BS4) ─────────────────────────

    def _parse_html(self, html: str, keyword: str) -> list[ExtensionResult]:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "html.parser")
        results: list[ExtensionResult] = []
        seen_urls: set[str] = set()

        # ── Strategy 1: card-level containers ─────────────────────────────
        # CWS wraps each result in a <div> that contains exactly one /detail/ link.
        # We walk all elements that contain exactly one detail href and treat each
        # as a card.  This captures both old and new store layouts.

        # Collect all detail anchors first
        detail_anchors = soup.find_all("a", href=re.compile(r"/detail/"))

        for anchor in detail_anchors:
            href = anchor.get("href", "")
            if not href.startswith("http"):
                href = "https://chromewebstore.google.com" + href

            # Normalise: strip query/fragment
            href = href.split("?")[0].split("#")[0]

            if href in seen_urls:
                continue
            seen_urls.add(href)

            # ── Walk UP to the card container ──────────────────────────────
            # The card element is the smallest ancestor that contains rating/WAU text.
            card_text = ""
            node = anchor.parent
            for _ in range(6):  # max 6 levels up
                if node is None:
                    break
                t = node.get_text(" ", strip=True)
                # A real card will have user count text
                if _WAU_PATTERN.search(t) or _REVIEW_PATTERN.search(t) or _RATING_PATTERN.search(t):
                    card_text = t
                    break
                node = node.parent

            # If no card container found, fall back to anchor text
            if not card_text:
                card_text = anchor.get_text(" ", strip=True)

            # ── Extract name ───────────────────────────────────────────────
            # Try: aria-label on the anchor, then h2/h3 inside anchor, then first line
            name = anchor.get("aria-label", "").strip()
            if not name:
                heading = anchor.find(["h2", "h3", "h4", "span"])
                if heading:
                    name = heading.get_text(strip=True)
            if not name:
                lines = [ln.strip() for ln in card_text.splitlines() if ln.strip()]
                name = lines[0] if lines else "Unknown"

            # Reject noise
            if not _is_valid_ext_name(name):
                continue

            # Truncate unreasonably long names (nav blobs)
            if len(name) > 120:
                name = name[:120].rsplit(" ", 1)[0] + "…"

            wau          = _parse_wau(card_text)
            rating       = _parse_rating(card_text)
            reviews      = _parse_reviews(card_text)
            manifest     = _parse_manifest(card_text)
            last_updated = _parse_date(card_text)

            ext = ExtensionResult(
                name=name,
                url=href,
                wau=wau,
                rating=rating,
                review_count=reviews,
                manifest_version=manifest,
                last_updated=last_updated,
                keyword=keyword,
            )
            results.append(ext)

            if len(results) >= self.RESULTS_PER_KEYWORD * 3:  # gather extra, trim later
                break

        # ── Strategy 2: JSON-LD / structured data embedded in <script> ────
        if not results:
            results.extend(self._parse_json_ld(soup, keyword))

        # ── Strategy 3: meta / og tags (single-item pages) ────────────────
        if not results:
            results.extend(self._parse_meta(soup, keyword, html))

        # Deduplicate by URL (keep insertion order)
        seen: set[str] = set()
        deduped: list[ExtensionResult] = []
        for r in results:
            if r.url not in seen:
                seen.add(r.url)
                deduped.append(r)

        # Fallback placeholder so UI always shows something
        if not deduped:
            logger.warning("No extensions parsed for keyword '%s' – CWS may be JS-only for this query", keyword)
            deduped.append(
                ExtensionResult(
                    name=f"[No results – try installing: playwright install chromium]",
                    url=STORE_SEARCH.format(query=keyword.replace(" ", "+")),
                    keyword=keyword,
                )
            )

        return deduped

    # ── JSON-LD parser ────────────────────────────────────────────────────────

    def _parse_json_ld(self, soup, keyword: str) -> list[ExtensionResult]:
        import json
        results = []
        for script in soup.find_all("script", type="application/ld+json"):
            try:
                data = json.loads(script.string or "")
                items = data if isinstance(data, list) else [data]
                for item in items:
                    name = item.get("name", "")
                    url  = item.get("url", "")
                    if not name or "/detail/" not in url:
                        continue
                    rating_obj = item.get("aggregateRating", {})
                    rating  = float(rating_obj.get("ratingValue", 0) or 0) or None
                    reviews = int(rating_obj.get("ratingCount", 0) or 0)
                    results.append(ExtensionResult(
                        name=name, url=url,
                        rating=rating, review_count=reviews,
                        keyword=keyword,
                    ))
            except Exception:
                pass
        return results

    # ── Meta-tag parser ───────────────────────────────────────────────────────

    def _parse_meta(self, soup, keyword: str, html: str) -> list[ExtensionResult]:
        """Last-resort: grab OG/meta title + description for single-extension pages."""
        results = []
        title_tag = soup.find("meta", property="og:title") or soup.find("title")
        url_tag   = soup.find("meta", property="og:url")
        if title_tag and url_tag:
            name = title_tag.get("content", "") or title_tag.get_text(strip=True)
            url  = url_tag.get("content", "")
            if name and "/detail/" in url:
                results.append(ExtensionResult(
                    name=name, url=url, keyword=keyword,
                ))
        return results