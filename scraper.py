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
import json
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
STORE_DETAIL = "https://chromewebstore.google.com/detail/"

# ── Regex patterns ─────────────────────────────────────────────────────────

# CWS shows user counts like "400,000+ users" or "2,000,000+ users" or "10K+ users"
_WAU_PATTERN = re.compile(
    r"([\d,]+(?:\.\d+)?)\s*([KkMm])?\+?\s*(?:weekly\s+)?(?:active\s+)?users?",
    re.I,
)
_RATING_PATTERN = re.compile(r"(\d+(?:\.\d+)?)\s*(?:out\s*of\s*5|stars?)", re.I)
# Also match standalone ratings like "4.7" that appear in structured text
_RATING_SIMPLE = re.compile(r"(?:^|\s)(\d\.\d)\s")
_REVIEW_PATTERN = re.compile(r"([\d,]+)\s*(?:ratings?|reviews?)", re.I)
_MV_PATTERN = re.compile(r"manifest[\s_]?v(?:ersion)?\s*(\d)", re.I)
_DATE_PATTERNS = [
    re.compile(r"(?:Updated|Modified|Published)\s*:?\s*(\w+ \d{1,2},\s*\d{4})", re.I),
    re.compile(r"(\w+ \d{1,2},\s*\d{4})"),
    re.compile(r"(\d{4}-\d{2}-\d{2})"),
]

# Extension IDs are 32-char lowercase strings
_EXT_ID_PATTERN = re.compile(r"/detail/[^/]*/([a-z]{32})")

# Pattern to match "Average rating X out of 5 stars" which is the CWS accessibility text
_AVG_RATING_PATTERN = re.compile(
    r"Average rating\s+([\d.]+)\s+out of\s+5\s+stars?", re.I
)

# User count patterns specific to CWS card text
_USERS_COUNT_PATTERN = re.compile(r"([\d,]+)\s*users?", re.I)


def _parse_wau(text: str) -> int:
    """Extract weekly active users count from text."""
    # Try the full pattern first
    m = _WAU_PATTERN.search(text)
    if m:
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
            pass

    # Fallback: look for "N users" or "N+ users"
    m = _USERS_COUNT_PATTERN.search(text)
    if m:
        try:
            return int(m.group(1).replace(",", ""))
        except ValueError:
            pass

    return 0


def _parse_rating(text: str) -> float | None:
    """Extract rating from CWS text."""
    # Try CWS accessibility text first: "Average rating 4.7 out of 5 stars"
    m = _AVG_RATING_PATTERN.search(text)
    if m:
        try:
            val = float(m.group(1))
            return val if 0.0 <= val <= 5.0 else None
        except ValueError:
            pass

    # Generic "X out of 5" or "X stars"
    m = _RATING_PATTERN.search(text)
    if m:
        try:
            val = float(m.group(1))
            return val if 0.0 <= val <= 5.0 else None
        except ValueError:
            pass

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
        "chrome web store", "google chrome", "learn more",
    }
    stripped = name.strip().lower()
    if stripped in noise:
        return False
    if len(name.strip()) < 3:
        return False
    # Reject if it looks like a full description (too long without being a name)
    if "Average rating" in name:
        return False
    if "out of 5 stars" in name:
        return False
    if "Learn more about" in name:
        return False
    return True


def _clean_extension_name(raw_name: str) -> str:
    """
    Clean up an extension name by removing trailing metadata text.
    CWS card text often looks like:
      "Extension Name domain.com Featured 4.7 Average rating..."
    We want just "Extension Name".
    """
    name = raw_name.strip()

    # Cut at known metadata markers
    for marker in ["Featured", "Average rating", " out of 5", "Learn more",
                    " stars.", " star.", " users"]:
        idx = name.find(marker)
        if idx > 0:
            name = name[:idx].strip()

    # Remove trailing rating numbers like "4.8" or "0.0" at end of name
    # Pattern: name ends with a space followed by a decimal number 0.0-5.0
    name = re.sub(r'\s+\d\.\d$', '', name)

    # Remove trailing domain-like text (e.g., "extensionsbox.com" or "mpcsaku.github.io/")
    # Match: word with dots that looks like a domain, optionally with trailing slash
    name = re.sub(r'\s+[\w-]+\.[\w.-]+(?:\.[\w]+)?/?\s*$', '', name)

    # Second pass: sometimes domain removal reveals another trailing rating
    name = re.sub(r'\s+\d\.\d$', '', name)

    # Remove trailing punctuation artifacts
    name = name.rstrip(" -–—:·|•/")

    # Truncate if still too long
    if len(name) > 100:
        name = name[:100].rsplit(" ", 1)[0] + "…"

    return name.strip()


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
            results = await self._scrape_with_playwright(keyword)
            if results and not results[0].name.startswith("[No results"):
                return results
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
                await page.goto(url, wait_until="domcontentloaded", timeout=25_000)
                # Wait for extension cards to render
                await page.wait_for_timeout(4000)

                # ── Try to extract structured data directly from DOM ──────
                results = await self._extract_from_playwright_dom(page, keyword)

                if not results:
                    # Fallback to HTML parsing
                    content = await page.content()
                    results = self._parse_html(content, keyword)
            finally:
                await browser.close()

        return results[: self.RESULTS_PER_KEYWORD]

    async def _extract_from_playwright_dom(self, page, keyword: str) -> list[ExtensionResult]:
        """
        Use Playwright's DOM API to extract extension data directly.
        This is more reliable than parsing HTML text blobs.
        """
        results: list[ExtensionResult] = []

        try:
            # The CWS renders extension items. Let's extract all detail links
            # and their surrounding context using JS evaluation.
            items = await page.evaluate("""
                () => {
                    const results = [];
                    // Find all links to extension detail pages
                    const links = document.querySelectorAll('a[href*="/detail/"]');

                    for (const link of links) {
                        const href = link.href;
                        if (!href || !href.includes('/detail/')) continue;

                        // Walk up to find the card container
                        let card = link;
                        for (let i = 0; i < 8; i++) {
                            if (!card.parentElement) break;
                            card = card.parentElement;
                            // A card usually has a reasonable height and contains rating text
                            const text = card.textContent || '';
                            if ((text.includes('users') || text.includes('rating') || text.includes('stars'))
                                && card.offsetHeight > 50 && card.offsetHeight < 500) {
                                break;
                            }
                        }

                        // Extract name: try aria-label, then first heading, then first bold/span
                        let name = link.getAttribute('aria-label') || '';

                        if (!name) {
                            const heading = link.querySelector('h2, h3, h4, [role="heading"]');
                            if (heading) name = heading.textContent.trim();
                        }

                        if (!name) {
                            // Try first meaningful text node in the link
                            const spans = link.querySelectorAll('span, div');
                            for (const sp of spans) {
                                const t = sp.textContent.trim();
                                if (t.length > 3 && t.length < 120
                                    && !t.includes('rating') && !t.includes('users')
                                    && !t.includes('stars')) {
                                    name = t;
                                    break;
                                }
                            }
                        }

                        if (!name) {
                            // Last resort: first line of link text
                            const lines = (link.textContent || '').split('\\n').map(l => l.trim()).filter(Boolean);
                            name = lines[0] || '';
                        }

                        // Get the full card text for metadata parsing
                        const cardText = card ? card.textContent : link.textContent;

                        results.push({
                            name: name.trim(),
                            href: href.split('?')[0].split('#')[0],
                            cardText: cardText || '',
                        });
                    }
                    return results;
                }
            """)

            seen_urls = set()
            for item in items:
                href = item.get("href", "")
                name = item.get("name", "")
                card_text = item.get("cardText", "")

                if not href or href in seen_urls:
                    continue
                seen_urls.add(href)

                # Clean the name
                name = _clean_extension_name(name)
                if not _is_valid_ext_name(name):
                    continue

                wau = _parse_wau(card_text)
                rating = _parse_rating(card_text)
                reviews = _parse_reviews(card_text)
                manifest = _parse_manifest(card_text)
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

                if len(results) >= self.RESULTS_PER_KEYWORD * 2:
                    break

        except Exception as exc:
            logger.warning("DOM extraction failed for '%s': %s", keyword, exc)

        return results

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

    # ── Fetch detail page for additional metadata ──────────────────────────────

    async def _enrich_from_detail(self, ext: ExtensionResult) -> ExtensionResult:
        """
        Visit the extension detail page to get WAU, manifest version, and last_updated
        if they weren't found on the search results page.
        """
        if ext.wau > 0 and ext.manifest_version and ext.last_updated:
            return ext  # Already have everything

        try:
            from playwright.async_api import async_playwright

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
                    await page.goto(ext.url, wait_until="domcontentloaded", timeout=15_000)
                    await page.wait_for_timeout(3000)

                    # Try JS extraction first for manifest version
                    detail_data = await page.evaluate("""
                        () => {
                            const text = document.body.innerText || '';
                            const result = {};

                            // Look for manifest version in the "Additional Information" section
                            // CWS shows it as "Manifest V3" or "Manifest version 3" etc.
                            const mvMatch = text.match(/[Mm]anifest\\s*[Vv](?:ersion)?\\s*(\\d)/);
                            if (mvMatch) result.manifest_version = parseInt(mvMatch[1]);

                            // Look for user count
                            const userMatch = text.match(/([\\d,]+)\\s*users?/i);
                            if (userMatch) result.user_count = userMatch[1].replace(/,/g, '');

                            // Look for last updated
                            const dateMatch = text.match(/(?:Updated|Last updated)[:\\s]*([A-Za-z]+ \\d{1,2},\\s*\\d{4})/i);
                            if (dateMatch) result.last_updated = dateMatch[1];

                            // Also check for version string which implies manifest info
                            const verMatch = text.match(/Version[:\\s]+(\\d[\\d.]*)/);
                            if (verMatch) result.version_string = verMatch[1];

                            return result;
                        }
                    """)

                    if not ext.manifest_version and detail_data.get("manifest_version"):
                        ext.manifest_version = detail_data["manifest_version"]

                    if not ext.wau and detail_data.get("user_count"):
                        try:
                            ext.wau = int(detail_data["user_count"])
                        except ValueError:
                            pass

                    if not ext.last_updated and detail_data.get("last_updated"):
                        ext.last_updated = _parse_date(detail_data["last_updated"]) or detail_data["last_updated"]

                    # Fallback: parse full page content
                    if not ext.manifest_version or not ext.wau:
                        content = await page.content()
                        if not ext.wau:
                            ext.wau = _parse_wau(content)
                        if not ext.manifest_version:
                            ext.manifest_version = _parse_manifest(content)
                        if not ext.last_updated:
                            ext.last_updated = _parse_date(content)
                        if not ext.review_count:
                            ext.review_count = _parse_reviews(content)

                finally:
                    await browser.close()

        except Exception as exc:
            logger.debug("Detail enrichment failed for '%s': %s", ext.name, exc)

        return ext

    # ── HTML parser (shared between Playwright + BS4) ─────────────────────────

    def _parse_html(self, html: str, keyword: str) -> list[ExtensionResult]:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "html.parser")
        results: list[ExtensionResult] = []
        seen_urls: set[str] = set()

        # Collect all detail anchors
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
            card_node = None
            card_text = ""
            node = anchor.parent
            for _ in range(8):  # max 8 levels up
                if node is None:
                    break
                t = node.get_text(" ", strip=True)
                if (_WAU_PATTERN.search(t) or _USERS_COUNT_PATTERN.search(t)
                        or _AVG_RATING_PATTERN.search(t) or _REVIEW_PATTERN.search(t)):
                    card_text = t
                    card_node = node
                    break
                node = node.parent

            # If no card container found, use anchor text
            if not card_text:
                card_text = anchor.get_text(" ", strip=True)

            # ── Extract name ───────────────────────────────────────────────
            name = ""

            # Method 1: aria-label
            aria = anchor.get("aria-label", "").strip()
            if aria and len(aria) < 120 and "Average rating" not in aria:
                name = aria

            # Method 2: heading inside the anchor
            if not name:
                heading = anchor.find(["h2", "h3", "h4"])
                if heading:
                    name = heading.get_text(strip=True)

            # Method 3: first span/div child with reasonable text
            if not name:
                for child in anchor.find_all(["span", "div"], recursive=True):
                    t = child.get_text(strip=True)
                    if (t and 3 < len(t) < 100
                            and "rating" not in t.lower()
                            and "users" not in t.lower()
                            and "stars" not in t.lower()
                            and "Average" not in t
                            and "Learn more" not in t):
                        name = t
                        break

            # Method 4: first line of anchor text
            if not name:
                lines = [ln.strip() for ln in card_text.splitlines() if ln.strip()]
                if lines:
                    name = lines[0]

            # Clean the name
            name = _clean_extension_name(name)

            # Reject noise
            if not _is_valid_ext_name(name):
                continue

            wau = _parse_wau(card_text)
            rating = _parse_rating(card_text)
            reviews = _parse_reviews(card_text)
            manifest = _parse_manifest(card_text)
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

            if len(results) >= self.RESULTS_PER_KEYWORD * 3:
                break

        # ── Strategy 2: JSON-LD / structured data ─────────────────────────
        if not results:
            results.extend(self._parse_json_ld(soup, keyword))

        # ── Strategy 3: meta / og tags ────────────────────────────────────
        if not results:
            results.extend(self._parse_meta(soup, keyword, html))

        # Deduplicate by URL
        seen: set[str] = set()
        deduped: list[ExtensionResult] = []
        for r in results:
            if r.url not in seen:
                seen.add(r.url)
                deduped.append(r)

        if not deduped:
            logger.warning(
                "No extensions parsed for keyword '%s' – CWS may be JS-only for this query",
                keyword,
            )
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
        results = []
        for script in soup.find_all("script", type="application/ld+json"):
            try:
                data = json.loads(script.string or "")
                items = data if isinstance(data, list) else [data]
                for item in items:
                    name = item.get("name", "")
                    url = item.get("url", "")
                    if not name or "/detail/" not in url:
                        continue
                    rating_obj = item.get("aggregateRating", {})
                    rating = float(rating_obj.get("ratingValue", 0) or 0) or None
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
        results = []
        title_tag = soup.find("meta", property="og:title") or soup.find("title")
        url_tag = soup.find("meta", property="og:url")
        if title_tag and url_tag:
            name = title_tag.get("content", "") or title_tag.get_text(strip=True)
            url = url_tag.get("content", "")
            if name and "/detail/" in url:
                results.append(ExtensionResult(
                    name=name, url=url, keyword=keyword,
                ))
        return results