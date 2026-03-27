from pydantic import BaseModel, Field
from typing import Optional
from datetime import date
import math


class ExtensionResult(BaseModel):
    name: str
    url: str
    wau: int = 0                        # Weekly Active Users
    rating: Optional[float] = None
    review_count: int = 0
    manifest_version: Optional[int] = None
    last_updated: Optional[str] = None
    keyword: str = ""

    def estimate_monthly_traffic(self) -> dict:
        return {
            "worst_case": int(self.wau * 0.10),
            "probable":   int(self.wau * 0.25),
            "best_case":  int(self.wau * 0.50),
        }

    def goldmine_score(self) -> int:
        score = 0

        # ── WAU base (0-40 pts) ────────────────────────────────────────────
        if self.wau > 0:
            wau_score = min(40, int(math.log10(self.wau + 1) * 10))
            score += wau_score

        # ── Low Rating bonus (0-25 pts) ────────────────────────────────────
        if self.rating is not None and self.wau > 1000:
            if self.rating < 3.0:
                score += 25
            elif self.rating < 3.5:
                score += 18
            elif self.rating < 4.0:
                score += 10
            elif self.rating < 4.5:
                score += 4

        # ── Manifest V2 jackpot (+20 pts) ──────────────────────────────────
        if self.manifest_version == 2:
            score += 20

        # ── Stale / Old update bonus (0-15 pts) ────────────────────────────
        if self.last_updated:
            try:
                from datetime import datetime
                # Parse formats like "2022-03-15" or "March 15, 2022"
                for fmt in ("%Y-%m-%d", "%B %d, %Y", "%b %d, %Y"):
                    try:
                        updated_dt = datetime.strptime(self.last_updated, fmt).date()
                        break
                    except ValueError:
                        updated_dt = None
                if updated_dt:
                    days_old = (date.today() - updated_dt).days
                    if days_old > 730:    # 2+ years
                        score += 15
                    elif days_old > 365:
                        score += 8
                    elif days_old > 180:
                        score += 3
            except Exception:
                pass

        return min(100, score)


class ScrapeRequest(BaseModel):
    seed: Optional[str] = Field(default=None, description="Seed keyword; defaults to A-Z sweep")
    max_keywords: int = Field(default=10, ge=1, le=50)


class ScrapeProgress(BaseModel):
    total_keywords: int
    completed: int
    current_keyword: str
    results_so_far: int


class ScrapeResponse(BaseModel):
    keywords_processed: int
    total_results: int
    results: list[ExtensionResult]
