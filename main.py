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


@app.get("/", response_class=HTMLResponse)
async def index():
    html_path = Path(__file__).parent / "index.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))


@app.post("/api/scrape")
async def scrape(request: ScrapeRequest):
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

            # 3. Filter out placeholders
            final_results = [
                ext for ext in final_results
                if not ext.name.startswith("[No results")
            ]

            # 4. Batch-enrich from detail pages (concurrent, shared browser)
            if final_results:
                yield _sse({
                    "type": "progress",
                    "data": {
                        "total_keywords": len(keywords),
                        "completed": len(keywords),
                        "current_keyword": "enriching details…",
                        "results_so_far": len(final_results),
                    },
                })

                final_results = await scraper_svc.enrich_batch(
                    final_results, max_concurrent=3
                )

            # 5. Emit enriched results
            for ext in final_results:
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


@app.get("/api/keywords")
async def preview_keywords(seed: str | None = None, max_keywords: int = 10):
    keywords = await keyword_svc.expand(seed=seed, max_keywords=max_keywords)
    return {"keywords": keywords}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)