# ChromeFetch 🔍
**Chrome Extension Intelligence Tool** — Find Goldmine opportunities in the Chrome Web Store.


## Live: https://chrome-fetch.vercel.app/



## Stack
- **Backend**: FastAPI + Pydantic (MVVM service layer)
- **Scraping**: Playwright (primary) → BeautifulSoup + httpx (fallback)
- **Frontend**: Single-page dashboard — Tailwind CSS + vanilla JS (MVVM pattern)
- **Streaming**: Server-Sent Events (SSE) for live progress

---

## Quick Start

### 1. Install dependencies
```bash
pip install -r requirements.txt
```

### 2. Install Playwright browsers (one-time)
```bash
playwright install chromium
```

### 3. Run the server
```bash
python main.py
# or
uvicorn main:app --reload --port 8000
```

### 4. Open the dashboard
```
http://localhost:8000
```

---

## Project Structure
```
chromefetch/
├── main.py          # FastAPI app + SSE endpoint
├── scraper.py       # KeywordService + ExtensionScraperService
├── models.py        # Pydantic models + scoring logic
├── index.html       # Single-page frontend dashboard
└── requirements.txt
```

---

## API

### POST `/api/scrape`
**Stream** of SSE events for a full scan.

**Request body:**
```json
{
  "seed": "productivity",   // optional — omit for A-Z sweep
  "max_keywords": 10        // 1–50
}
```

**SSE Event types:**
| type | payload |
|------|---------|
| `keywords` | `["kw1", "kw2", ...]` |
| `progress` | `{total_keywords, completed, current_keyword, results_so_far}` |
| `result` | Enriched `ExtensionResult` + `goldmine_score` + `monthly_traffic` |
| `done` | `{total: N}` |
| `error` | `{message: "..."}` |

### GET `/api/keywords?seed=X&max_keywords=N`
Preview keyword expansion without scraping.

---

## Scoring Logic

### Goldmine Score (0–100)
| Factor | Points |
|--------|--------|
| High WAU (log scale) | 0–40 |
| Low rating (<3.0) | +25 |
| Low rating (3.0–3.5) | +18 |
| **Manifest V2** | **+20 (Jackpot)** |
| Stale (2+ years old) | +15 |
| Stale (1–2 years) | +8 |

### Monthly Traffic Estimate
```
worst_case  = WAU × 0.10
probable    = WAU × 0.25
best_case   = WAU × 0.50
```

---

## Notes
- The scraper respects rate limits via `asyncio`. For large sweeps (`max_keywords > 20`), consider adding delays.
- Playwright requires a headless Chromium binary (`playwright install chromium`).
- The Chrome Web Store uses heavy JS rendering; Playwright is strongly preferred over the BS4 fallback.
