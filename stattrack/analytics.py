from __future__ import annotations

import csv
import io
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Iterable

from .models import Order, Post


CSV_REQUIRED_COLUMNS = {"order_id", "ordered_at", "quantity", "revenue"}
CSV_OPTIONAL_COLUMNS = {"product_id", "unit_cost"}
MAX_CSV_BYTES = 1_000_000


class CSVValidationError(ValueError):
    """Raised when an Etsy CSV does not have the required safe schema."""


@dataclass(frozen=True)
class CSVImportResult:
    orders: tuple[Order, ...]
    rejected_rows: int


def build_demo_posts(now: datetime | None = None) -> list[Post]:
    """Create clearly synthetic records with platform-specific missing metrics."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    examples = [
        ("youtube", "Studio tour: making a linocut print", 18300, 1040, 76, None, None, None, None),
        ("instagram", "A close look at the carving process", 8200, 612, 38, 91, 104, None, 6900),
        ("facebook", "New print series is in the shop", 3600, 144, 22, 31, None, 4, 2800),
        ("tiktok", "Three quick printing tips", 24100, 2700, 64, 190, None, None, None),
        ("youtube", "Packing an art print order", 12600, 780, 51, None, None, None, None),
        ("instagram", "Color test for the next edition", 7100, 530, 29, 66, 82, None, 5900),
        ("facebook", "Behind the scenes at my desk", 2900, 118, 17, 20, None, 2, 2200),
        ("tiktok", "From sketch to finished print", 31500, 3500, 88, 245, None, None, None),
        ("youtube", "How I choose paper for prints", 9600, 590, 43, None, None, None, None),
        ("instagram", "A new detail in the final print", 5400, 407, 25, 58, 61, None, 4500),
        ("facebook", "Thank you for the kind notes", 2100, 94, 13, 14, None, 1, 1600),
        ("tiktok", "Watch the ink transfer", 19800, 2200, 57, 162, None, None, None),
        ("youtube", "Studio Q&A: tools I use", 7800, 480, 39, None, None, None, None),
        ("instagram", "A small batch, printed by hand", 6300, 468, 31, 72, 75, None, 5100),
        ("facebook", "This week's work in progress", 1800, 76, 11, 12, None, 1, 1300),
        ("tiktok", "The satisfying final press", 27800, 3100, 79, 205, None, None, None),
    ]
    posts: list[Post] = []
    for index, row in enumerate(examples):
        platform, title, views, likes, comments, shares, saves, reposts, reach = row
        published = now - timedelta(days=(index % 7), hours=(index * 3) % 20)
        posts.append(
            Post(
                post_id=f"demo-{platform}-{index + 1}",
                platform=platform,
                published_at=published,
                title=title,
                views=views,
                likes=likes,
                comments=comments,
                shares=shares,
                saves=saves,
                reposts=reposts,
                reach=reach,
                source="demo",
                source_payload={
                    "demo": True,
                    "views": views,
                    "likes": likes,
                    "comments": comments,
                    "shares": shares,
                    "saves": saves,
                    "reposts": reposts,
                    "reach": reach,
                },
            )
        )
    return posts


def build_demo_orders(now: datetime | None = None) -> list[Order]:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    orders: list[Order] = []
    for index in range(18):
        ordered_at = now - timedelta(days=index % 9, hours=(index * 2) % 21)
        revenue = Decimal("18.00") + Decimal(index % 5) * Decimal("4.50")
        orders.append(
            Order(
                order_id=f"demo-order-{index + 1}",
                ordered_at=ordered_at,
                quantity=1 + (index % 2),
                revenue=revenue,
                product_id=f"print-{index % 4 + 1}",
                unit_cost=Decimal("6.00"),
                source="demo",
            )
        )
    return orders


def filter_posts(
    posts: Iterable[Post],
    start_date: str | None = None,
    end_date: str | None = None,
    platform: str = "all",
    today: date | None = None,
) -> list[Post]:
    today = today or datetime.now(timezone.utc).date()
    try:
        start = date.fromisoformat(start_date) if start_date else today - timedelta(days=6)
        end = date.fromisoformat(end_date) if end_date else today
    except ValueError as exc:
        raise ValueError("Choose valid start and end dates.") from exc
    if start > end:
        raise ValueError("The start date must be on or before the end date.")
    if platform != "all" and platform not in {"youtube", "instagram", "facebook", "tiktok"}:
        raise ValueError("Choose a supported platform.")

    start_at = datetime.combine(start, time.min, tzinfo=timezone.utc)
    end_at = datetime.combine(end + timedelta(days=1), time.min, tzinfo=timezone.utc)
    return sorted(
        (
            post
            for post in posts
            if (platform == "all" or post.platform == platform)
            and start_at <= _as_utc(post.published_at) < end_at
        ),
        key=lambda post: post.published_at,
        reverse=True,
    )


def summarize(posts: Iterable[Post], orders: Iterable[Order]) -> dict[str, int | Decimal | None]:
    posts = list(posts)
    orders = list(orders)
    def metric_total(name: str) -> int | None:
        values = [getattr(post, name) for post in posts]
        available = [value for value in values if value is not None]
        return sum(available) if available else None

    profits = [order.profit for order in orders]
    return {
        "posts": len(posts),
        "views": metric_total("views"),
        "likes": metric_total("likes"),
        "shares": metric_total("shares"),
        "saves": metric_total("saves"),
        "reposts": metric_total("reposts"),
        "reach": metric_total("reach"),
        "orders": len(orders) if orders else None,
        "revenue": sum((order.revenue for order in orders), Decimal("0")) if orders else None,
        "profit": (
            sum((profit for profit in profits if profit is not None), Decimal("0"))
            if profits and all(profit is not None for profit in profits)
            else None
        ),
    }


def attribute_orders(
    posts: Iterable[Post], orders: Iterable[Order], window_hours: int = 48
) -> dict[str, tuple[int, Decimal, Decimal | None]]:
    if window_hours not in {24, 48, 72}:
        raise ValueError("Attribution window must be 24, 48, or 72 hours.")
    result: dict[str, tuple[int, Decimal, Decimal | None]] = {}
    orders = list(orders)
    for post in posts:
        publish_time = _as_utc(post.published_at)
        matched = [
            order
            for order in orders
            if publish_time <= _as_utc(order.ordered_at)
            <= publish_time + timedelta(hours=window_hours)
        ]
        profit_values = [order.profit for order in matched]
        profit = (
            sum((value for value in profit_values if value is not None), Decimal("0"))
            if matched and all(value is not None for value in profit_values)
            else None
        )
        result[post.post_id] = (
            len(matched),
            sum((order.revenue for order in matched), Decimal("0")),
            profit,
        )
    return result


def parse_orders_csv(text: str) -> CSVImportResult:
    if len(text.encode("utf-8")) > MAX_CSV_BYTES:
        raise CSVValidationError("CSV file exceeds the 1 MB upload limit.")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise CSVValidationError("The CSV is empty or has no header row.")
    headers = {header.strip().lower() for header in reader.fieldnames if header}
    missing = sorted(CSV_REQUIRED_COLUMNS - headers)
    if missing:
        raise CSVValidationError("Missing required columns: " + ", ".join(missing))

    orders: list[Order] = []
    rejected = 0
    seen_ids: set[str] = set()
    for row in reader:
        try:
            # Only explicitly allowed fields are read; buyer names, emails, addresses,
            # and any other export columns are discarded before they reach storage.
            safe_row = {
                (key or "").strip().lower(): value
                for key, value in row.items()
                if (key or "").strip().lower() in CSV_REQUIRED_COLUMNS | CSV_OPTIONAL_COLUMNS
            }
            order_id = (safe_row.get("order_id") or "").strip()
            ordered_at = _parse_timestamp(safe_row.get("ordered_at") or "")
            quantity = int((safe_row.get("quantity") or "").strip())
            revenue = _parse_money(safe_row.get("revenue") or "")
            product_id = (safe_row.get("product_id") or "").strip() or None
            cost_text = (safe_row.get("unit_cost") or "").strip()
            unit_cost = _parse_money(cost_text) if cost_text else None
            if not order_id or quantity < 1:
                raise ValueError
            if order_id in seen_ids:
                raise ValueError
            seen_ids.add(order_id)
        except (ValueError, InvalidOperation):
            rejected += 1
            continue
        orders.append(
            Order(
                order_id=order_id,
                ordered_at=ordered_at,
                quantity=quantity,
                revenue=revenue,
                product_id=product_id,
                unit_cost=unit_cost,
                source="csv",
            )
        )
    if not orders and rejected:
        raise CSVValidationError("No valid order rows were found; check the date, quantity, and amounts.")
    return CSVImportResult(tuple(orders), rejected)


def _parse_timestamp(value: str) -> datetime:
    value = value.strip()
    if not value:
        raise ValueError
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _parse_money(value: str) -> Decimal:
    cleaned = value.strip().replace("$", "").replace(",", "")
    amount = Decimal(cleaned)
    if amount < 0:
        raise ValueError
    return amount.quantize(Decimal("0.01"))


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)

