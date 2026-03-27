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

_WAU_PATTERN = re.compile(
    r"([\d,]+(?:\.\d+)?)\s*([KkMm])?\+?\s*(?:weekly\s+)?(?:active\s+)?users?",
    re.I,
)
_USERS_COUNT_PATTERN = re.compile(r"([\d,]+)\s*users?", re.I)
_AVG_RATING_PATTERN = re.compile(
    r"Average rating\s+([\d.]+)\s+out of\s+5\s+stars?", re.I
)
_RATING_PATTERN = re.compile(r"(\d+(?:\.\d+)?)\s*(?:out\s*of\s*5|stars?)", re.I)
_REVIEW_PATTERN = re.compile(r"([\d,]+)\s*(?:ratings?|reviews?)", re.I)
_MV_PATTERN = re.compile(r"manifest[\s_]?v(?:ersion)?\s*(\d)", re.I)
_DATE_PATTERNS = [
    re.compile(r"(?:Updated|Modified|Published)\s*:?\s*(\w+ \d{1,2},\s*\d{4})", re.I),
    re.compile(r"(\w+ \d{1,2},\s*\d{4})"),
    re.compile(r"(\d{4}-\d{2}-\d{2})"),
]

_EXT_ID_PATTERN = re.compile(r"/detail/[^/]*/([a-z]{32})")


def _extract_extension_id(url: str) -> str | None:
    """Extract the 32-char extension ID from a CWS URL."""
    m = _EXT_ID_PATTERN.search(url)
    return m.group(1) if m else None


def _parse_wau(text: str) -> int:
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

    m = _USERS_COUNT_PATTERN.search(text)
    if m:
        try:
            return int(m.group(1).replace(",", ""))
        except ValueError:
            pass

    return 0


def _parse_rating(text: str) -> float | None:
    m = _AVG_RATING_PATTERN.search(text)
    if m:
        try:
            val = float(m.group(1))
            return val if 0.0 <= val <= 5.0 else None
        except ValueError:
            pass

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
    if "Average rating" in name:
        return False
    if "out of 5 stars" in name:
        return False
    if "Learn more about" in name:
        return False
    return True


def _clean_extension_name(raw_name: str) -> str:
    name = raw_name.strip()

    for marker in ["Featured", "Average rating", " out of 5", "Learn more",
                    " stars.", " star.", " users"]:
        idx = name.find(marker)
        if idx > 0:
            name = name[:idx].strip()

    # Remove trailing rating numbers like "4.8" or "0.0"
    name = re.sub(r'\s+\d\.\d$', '', name)

    # Remove trailing domain-like text
    name = re.sub(r'\s+[\w-]+\.[\w.-]+(?:\.[\w]+)?/?\s*$', '', name)

    # Second pass for rating after domain removal
    name = re.sub(r'\s+\d\.\d$', '', name)

    name = name.rstrip(" -–—:·|•/")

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
    Global deduplication by extension ID across all keywords.
    """

    RESULTS_PER_KEYWORD = 5

    async def scrape_all(
        self,
        keywords: list[str],
    ) -> AsyncGenerator[ScrapeProgress | list[ExtensionResult], None]:
        all_results: list[ExtensionResult] = []
        # ── Global dedup set: track extension IDs across ALL keywords ─────
        seen_ids: set[str] = set()
        seen_urls: set[str] = set()

        for idx, keyword in enumerate(keywords):
            raw_results = await self._scrape_keyword(keyword)

            # Deduplicate against everything we've already collected
            new_results: list[ExtensionResult] = []
            for ext in raw_results:
                ext_id = _extract_extension_id(ext.url)
                norm_url = ext.url.split("?")[0].split("#")[0]

                # Skip if we've seen this extension ID or URL before
                if ext_id and ext_id in seen_ids:
                    continue
                if norm_url in seen_urls:
                    continue

                if ext_id:
                    seen_ids.add(ext_id)
                seen_urls.add(norm_url)
                new_results.append(ext)

            all_results.extend(new_results)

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
                await page.wait_for_timeout(4000)

                results = await self._extract_from_playwright_dom(page, keyword)

                if not results:
                    content = await page.content()
                    results = self._parse_html(content, keyword)
            finally:
                await browser.close()

        return results[: self.RESULTS_PER_KEYWORD]

    async def _extract_from_playwright_dom(self, page, keyword: str) -> list[ExtensionResult]:
        results: list[ExtensionResult] = []

        try:
            items = await page.evaluate("""
                () => {
                    const results = [];
                    const links = document.querySelectorAll('a[href*="/detail/"]');
                    const seenHrefs = new Set();

                    for (const link of links) {
                        const href = link.href;
                        if (!href || !href.includes('/detail/')) continue;

                        const cleanHref = href.split('?')[0].split('#')[0];
                        if (seenHrefs.has(cleanHref)) continue;
                        seenHrefs.add(cleanHref);

                        // Walk up to find the card container
                        let card = link;
                        for (let i = 0; i < 8; i++) {
                            if (!card.parentElement) break;
                            card = card.parentElement;
                            const text = card.textContent || '';
                            if ((text.includes('users') || text.includes('rating') || text.includes('stars'))
                                && card.offsetHeight > 50 && card.offsetHeight < 500) {
                                break;
                            }
                        }

                        let name = link.getAttribute('aria-label') || '';

                        if (!name) {
                            const heading = link.querySelector('h2, h3, h4, [role="heading"]');
                            if (heading) name = heading.textContent.trim();
                        }

                        if (!name) {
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
                            const lines = (link.textContent || '').split('\\n').map(l => l.trim()).filter(Boolean);
                            name = lines[0] || '';
                        }

                        const cardText = card ? card.textContent : link.textContent;

                        results.push({
                            name: name.trim(),
                            href: cleanHref,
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

    # ── Enrich from detail page ────────────────────────────────────────────────

    async def enrich_from_detail(self, ext: ExtensionResult) -> ExtensionResult:
        """
        Visit the extension's detail page to get manifest version, WAU,
        review count, and last_updated when the search page didn't have them.
        Reuses a single browser context for speed.
        """
        if ext.wau > 0 and ext.manifest_version and ext.last_updated and ext.review_count:
            return ext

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

                    detail_data = await page.evaluate("""
                        () => {
                            const text = document.body.innerText || '';
                            const result = {};

                            // Manifest version — CWS detail pages show "Manifest V3" or "Manifest version 2"
                            // in the "Additional information" sidebar
                            const mvMatch = text.match(/[Mm]anifest\\s*[Vv](?:ersion)?\\s*(\\d)/);
                            if (mvMatch) result.manifest_version = parseInt(mvMatch[1]);

                            // User count — detail pages show "X,XXX users" or "X users"
                            const userMatches = [...text.matchAll(/([\d,]+(?:\\.\\d+)?)\s*([KkMm])?\+?\s*users?/gi)];
                            if (userMatches.length > 0) {
                                // Take the largest user count found
                                let maxUsers = 0;
                                for (const um of userMatches) {
                                    let n = parseFloat(um[1].replace(/,/g, ''));
                                    const mult = (um[2] || '').toUpperCase();
                                    if (mult === 'K') n *= 1000;
                                    if (mult === 'M') n *= 1000000;
                                    if (n > maxUsers) maxUsers = n;
                                }
                                if (maxUsers > 0) result.user_count = Math.floor(maxUsers);
                            }

                            // Last updated — look for date patterns near "Updated"
                            const dateMatch = text.match(/(?:Updated|Last updated|Date)[:\\s]*([A-Za-z]+ \\d{1,2},\\s*\\d{4})/i);
                            if (dateMatch) result.last_updated = dateMatch[1];
                            if (!result.last_updated) {
                                // Also try "Month Day, Year" pattern anywhere
                                const anyDate = text.match(/(January|February|March|April|May|June|July|August|September|October|November|December)\\s+\\d{1,2},\\s*\\d{4}/);
                                if (anyDate) result.last_updated = anyDate[0];
                            }

                            // Review/rating count
                            const reviewMatch = text.match(/([\d,]+)\\s*(?:ratings?|reviews?)/i);
                            if (reviewMatch) result.review_count = parseInt(reviewMatch[1].replace(/,/g, ''));

                            // Rating value
                            const ratingMatch = text.match(/(\\d+\\.?\\d*)\\s*out\\s*of\\s*5/i);
                            if (ratingMatch) result.rating = parseFloat(ratingMatch[1]);

                            return result;
                        }
                    """)

                    if not ext.manifest_version and detail_data.get("manifest_version"):
                        ext.manifest_version = detail_data["manifest_version"]

                    if not ext.wau and detail_data.get("user_count"):
                        ext.wau = detail_data["user_count"]

                    if not ext.last_updated and detail_data.get("last_updated"):
                        ext.last_updated = _parse_date(detail_data["last_updated"]) or detail_data["last_updated"]

                    if not ext.review_count and detail_data.get("review_count"):
                        ext.review_count = detail_data["review_count"]

                    if ext.rating is None and detail_data.get("rating"):
                        ext.rating = detail_data["rating"]

                finally:
                    await browser.close()

        except Exception as exc:
            logger.debug("Detail enrichment failed for '%s': %s", ext.name, exc)

        return ext

    # ── Batch enrich with shared browser ───────────────────────────────────────

    async def enrich_batch(self, extensions: list[ExtensionResult], max_concurrent: int = 3) -> list[ExtensionResult]:
        """
        Enrich multiple extensions using a single browser instance with
        multiple pages for speed. Only enriches those missing data.
        """
        needs_enrichment = [
            (i, ext) for i, ext in enumerate(extensions)
            if not ext.manifest_version or not ext.review_count
            and not ext.name.startswith("[No results")
        ]

        if not needs_enrichment:
            return extensions

        logger.info("Enriching %d extensions from detail pages...", len(needs_enrichment))

        try:
            from playwright.async_api import async_playwright

            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)

                semaphore = asyncio.Semaphore(max_concurrent)

                async def enrich_one(idx: int, ext: ExtensionResult) -> tuple[int, ExtensionResult]:
                    async with semaphore:
                        page = await browser.new_page(
                            user_agent=(
                                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                "AppleWebKit/537.36 (KHTML, like Gecko) "
                                "Chrome/124.0.0.0 Safari/537.36"
                            )
                        )
                        try:
                            await page.goto(ext.url, wait_until="domcontentloaded", timeout=12_000)
                            await page.wait_for_timeout(2500)

                            detail_data = await page.evaluate("""
                                () => {
                                    const text = document.body.innerText || '';
                                    const result = {};

                                    const mvMatch = text.match(/[Mm]anifest\\s*[Vv](?:ersion)?\\s*(\\d)/);
                                    if (mvMatch) result.manifest_version = parseInt(mvMatch[1]);

                                    const userMatches = [...text.matchAll(/([\d,]+(?:\\.\\d+)?)\s*([KkMm])?\+?\s*users?/gi)];
                                    if (userMatches.length > 0) {
                                        let maxUsers = 0;
                                        for (const um of userMatches) {
                                            let n = parseFloat(um[1].replace(/,/g, ''));
                                            const mult = (um[2] || '').toUpperCase();
                                            if (mult === 'K') n *= 1000;
                                            if (mult === 'M') n *= 1000000;
                                            if (n > maxUsers) maxUsers = n;
                                        }
                                        if (maxUsers > 0) result.user_count = Math.floor(maxUsers);
                                    }

                                    const dateMatch = text.match(/(?:Updated|Last updated|Date)[:\\s]*([A-Za-z]+ \\d{1,2},\\s*\\d{4})/i);
                                    if (dateMatch) result.last_updated = dateMatch[1];

                                    const reviewMatch = text.match(/([\d,]+)\\s*(?:ratings?|reviews?)/i);
                                    if (reviewMatch) result.review_count = parseInt(reviewMatch[1].replace(/,/g, ''));

                                    const ratingMatch = text.match(/(\\d+\\.?\\d*)\\s*out\\s*of\\s*5/i);
                                    if (ratingMatch) result.rating = parseFloat(ratingMatch[1]);

                                    return result;
                                }
                            """)

                            if not ext.manifest_version and detail_data.get("manifest_version"):
                                ext.manifest_version = detail_data["manifest_version"]
                            if not ext.wau and detail_data.get("user_count"):
                                ext.wau = detail_data["user_count"]
                            if not ext.last_updated and detail_data.get("last_updated"):
                                ext.last_updated = _parse_date(detail_data["last_updated"]) or detail_data["last_updated"]
                            if not ext.review_count and detail_data.get("review_count"):
                                ext.review_count = detail_data["review_count"]
                            if ext.rating is None and detail_data.get("rating"):
                                ext.rating = detail_data["rating"]

                        except Exception as exc:
                            logger.debug("Detail page failed for '%s': %s", ext.name, exc)
                        finally:
                            await page.close()

                        return (idx, ext)

                tasks = [enrich_one(idx, ext) for idx, ext in needs_enrichment]
                results = await asyncio.gather(*tasks, return_exceptions=True)

                for result in results:
                    if isinstance(result, tuple):
                        idx, enriched_ext = result
                        extensions[idx] = enriched_ext

                await browser.close()

        except Exception as exc:
            logger.warning("Batch enrichment failed: %s", exc)

        return extensions

    # ── HTML parser (shared between Playwright + BS4) ─────────────────────────

    def _parse_html(self, html: str, keyword: str) -> list[ExtensionResult]:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "html.parser")
        results: list[ExtensionResult] = []
        seen_urls: set[str] = set()

        detail_anchors = soup.find_all("a", href=re.compile(r"/detail/"))

        for anchor in detail_anchors:
            href = anchor.get("href", "")
            if not href.startswith("http"):
                href = "https://chromewebstore.google.com" + href

            href = href.split("?")[0].split("#")[0]

            if href in seen_urls:
                continue
            seen_urls.add(href)

            card_text = ""
            node = anchor.parent
            for _ in range(8):
                if node is None:
                    break
                t = node.get_text(" ", strip=True)
                if (_WAU_PATTERN.search(t) or _USERS_COUNT_PATTERN.search(t)
                        or _AVG_RATING_PATTERN.search(t) or _REVIEW_PATTERN.search(t)):
                    card_text = t
                    break
                node = node.parent

            if not card_text:
                card_text = anchor.get_text(" ", strip=True)

            name = ""
            aria = anchor.get("aria-label", "").strip()
            if aria and len(aria) < 120 and "Average rating" not in aria:
                name = aria

            if not name:
                heading = anchor.find(["h2", "h3", "h4"])
                if heading:
                    name = heading.get_text(strip=True)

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

            if not name:
                lines = [ln.strip() for ln in card_text.splitlines() if ln.strip()]
                if lines:
                    name = lines[0]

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

            if len(results) >= self.RESULTS_PER_KEYWORD * 3:
                break

        if not results:
            results.extend(self._parse_json_ld(soup, keyword))

        if not results:
            results.extend(self._parse_meta(soup, keyword, html))

        # Deduplicate by extension ID within this keyword's results
        seen: dict[str, ExtensionResult] = {}
        for r in results:
            ext_id = _extract_extension_id(r.url) or r.url
            if ext_id not in seen:
                seen[ext_id] = r

        deduped = list(seen.values())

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