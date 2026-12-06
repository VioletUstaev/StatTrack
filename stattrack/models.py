from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any


PLATFORMS = ("youtube", "instagram", "facebook", "tiktok")
PLATFORM_LABELS = {
    "youtube": "YouTube",
    "instagram": "Instagram",
    "facebook": "Facebook Pages",
    "tiktok": "TikTok",
}


@dataclass(frozen=True)
class Post:
    post_id: str
    platform: str
    published_at: datetime
    title: str
    views: int | None = None
    likes: int | None = None
    comments: int | None = None
    shares: int | None = None
    saves: int | None = None
    reposts: int | None = None
    reach: int | None = None
    estimated_revenue: Decimal | None = None
    source: str = "live"
    source_payload: dict[str, Any] = field(default_factory=dict)

    @property
    def engagement_rate(self) -> float | None:
        if self.views is None or self.views <= 0:
            return None
        engagement_fields = (self.likes, self.comments, self.shares, self.saves, self.reposts)
        available = [value for value in engagement_fields if value is not None]
        if not available:
            return None
        engagements = sum(available)
        return engagements / self.views

    @property
    def engagement_formula(self) -> str:
        names = ("likes", "comments", "shares", "saves", "reposts")
        available = [name for name in names if getattr(self, name) is not None]
        return f"({' + '.join(available)}) / views" if available and self.views else "Not available"


@dataclass(frozen=True)
class Order:
    order_id: str
    ordered_at: datetime
    quantity: int
    revenue: Decimal
    product_id: str | None = None
    unit_cost: Decimal | None = None
    source: str = "csv"

    @property
    def profit(self) -> Decimal | None:
        if self.unit_cost is None:
            return None
        return self.revenue - self.unit_cost * self.quantity
