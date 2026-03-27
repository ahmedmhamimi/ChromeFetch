"""
main.py  –  ChromeFetch FastAPI Backend
-----------------------------------------
Endpoints:
  GET  /               → serves index.html
  POST /api/scrape     → SSE stream of progress + final results
  GET  /api/keywords   → quick keyword preview
"""

import json
import logging
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware

from models import ScrapeRequest, ScrapeProgress, ExtensionResult
from scraper import KeywordService, ExtensionScraperService

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("chromefetch")

app = FastAPI(title="ChromeFetch", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

keyword_svc = KeywordService()
scraper_svc = ExtensionScraperService()

# ─────────────────────────────────────────────────────────────────────────────
# Static  – serve frontend
# ─────────────────────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def index():
    html_path = Path(__file__).parent / "index.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))


# ─────────────────────────────────────────────────────────────────────────────
# POST /api/scrape  – SSE stream
# ─────────────────────────────────────────────────────────────────────────────

@app.post("/api/scrape")
async def scrape(request: ScrapeRequest):
    """
    Server-Sent Events stream.
    Each event is a JSON object with a `type` field:
      • type="keywords"  – list of keywords
      • type="progress"  – ScrapeProgress payload
      • type="result"    – single ExtensionResult (enriched)
      • type="done"      – summary {"total": N}
      • type="error"     – {"message": "..."}
    """

    async def event_stream():
        try:
            # 1. Expand keywords
            keywords = await keyword_svc.expand(
                seed=request.seed,
                max_keywords=request.max_keywords,
            )
            logger.info("Keywords: %s", keywords)

            yield _sse({"type": "keywords", "data": keywords})

            final_results: list[ExtensionResult] = []

            # 2. Stream scrape progress
            async for item in scraper_svc.scrape_all(keywords):
                if isinstance(item, ScrapeProgress):
                    yield _sse({
                        "type": "progress",
                        "data": item.model_dump(),
                    })
                elif isinstance(item, list):
                    final_results = item

            # 3. Emit enriched results one by one
            for ext in final_results:
                # Skip placeholder results
                if ext.name.startswith("[No results"):
                    continue

                # Try to enrich from detail page if missing key data
                if not ext.wau or not ext.manifest_version:
                    try:
                        ext = await scraper_svc._enrich_from_detail(ext)
                    except Exception as exc:
                        logger.debug("Enrichment skipped for '%s': %s", ext.name, exc)

                payload = ext.model_dump()
                payload["goldmine_score"] = ext.goldmine_score()
                payload["monthly_traffic"] = ext.estimate_monthly_traffic()
                yield _sse({"type": "result", "data": payload})

            yield _sse({"type": "done", "data": {"total": len(final_results)}})

        except Exception as exc:
            logger.exception("Scrape error")
            yield _sse({"type": "error", "data": {"message": str(exc)}})

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload)}\n\n"


# ─────────────────────────────────────────────────────────────────────────────
# GET /api/keywords  – preview only
# ─────────────────────────────────────────────────────────────────────────────

@app.get("/api/keywords")
async def preview_keywords(seed: str | None = None, max_keywords: int = 10):
    keywords = await keyword_svc.expand(seed=seed, max_keywords=max_keywords)
    return {"keywords": keywords}


# ─────────────────────────────────────────────────────────────────────────────
# Dev runner
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)