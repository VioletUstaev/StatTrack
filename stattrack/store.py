from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Iterable, Iterator

from .models import Order, Post


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connection() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS raw_ingestions (
                    id TEXT PRIMARY KEY,
                    source_platform TEXT NOT NULL,
                    synced_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS posts (
                    platform TEXT NOT NULL,
                    post_id TEXT NOT NULL,
                    source_record_id TEXT NOT NULL REFERENCES raw_ingestions(id),
                    published_at TEXT NOT NULL,
                    title TEXT NOT NULL,
                    views INTEGER,
                    likes INTEGER,
                    comments INTEGER,
                    shares INTEGER,
                    saves INTEGER,
                    reposts INTEGER,
                    reach INTEGER,
                    estimated_revenue TEXT,
                    source TEXT NOT NULL,
                    PRIMARY KEY (platform, post_id)
                );
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    source_record_id TEXT NOT NULL REFERENCES raw_ingestions(id),
                    ordered_at TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    revenue TEXT NOT NULL,
                    product_id TEXT,
                    unit_cost TEXT,
                    source TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_posts_published_at ON posts(published_at);
                CREATE INDEX IF NOT EXISTS idx_orders_ordered_at ON orders(ordered_at);
                """
            )

    def save_posts(self, posts: Iterable[Post]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            for post in posts:
                source_id = str(uuid.uuid4())
                safe_payload = {
                    "post_id": post.post_id,
                    "published_at": post.published_at.isoformat(),
                    "title": post.title,
                    "views": post.views,
                    "likes": post.likes,
                    "comments": post.comments,
                    "shares": post.shares,
                    "saves": post.saves,
                    "reposts": post.reposts,
                    "reach": post.reach,
                    "estimated_revenue": (
                        str(post.estimated_revenue) if post.estimated_revenue is not None else None
                    ),
                }
                connection.execute(
                    "INSERT INTO raw_ingestions VALUES (?, ?, ?, ?)",
                    (source_id, post.platform, now, json.dumps(safe_payload)),
                )
                connection.execute(
                    """
                    INSERT INTO posts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(platform, post_id) DO UPDATE SET
                        source_record_id = excluded.source_record_id,
                        published_at = excluded.published_at,
                        title = excluded.title,
                        views = excluded.views,
                        likes = excluded.likes,
                        comments = excluded.comments,
                        shares = excluded.shares,
                        saves = excluded.saves,
                        reposts = excluded.reposts,
                        reach = excluded.reach,
                        estimated_revenue = excluded.estimated_revenue,
                        source = excluded.source
                    """,
                    (
                        post.platform,
                        post.post_id,
                        source_id,
                        post.published_at.isoformat(),
                        post.title,
                        post.views,
                        post.likes,
                        post.comments,
                        post.shares,
                        post.saves,
                        post.reposts,
                        post.reach,
                        str(post.estimated_revenue) if post.estimated_revenue is not None else None,
                        post.source,
                    ),
                )

    def load_posts(self) -> list[Post]:
        from .models import Post

        with self._connection() as connection:
            rows = connection.execute("SELECT * FROM posts").fetchall()
        return [
            Post(
                post_id=row["post_id"],
                platform=row["platform"],
                published_at=datetime.fromisoformat(row["published_at"]),
                title=row["title"],
                views=row["views"],
                likes=row["likes"],
                comments=row["comments"],
                shares=row["shares"],
                saves=row["saves"],
                reposts=row["reposts"],
                reach=row["reach"],
                estimated_revenue=(
                    Decimal(row["estimated_revenue"]) if row["estimated_revenue"] is not None else None
                ),
                source=row["source"],
            )
            for row in rows
        ]

    def save_orders(self, orders: Iterable[Order]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            for order in orders:
                source_id = str(uuid.uuid4())
                safe_payload = {
                    "order_id": order.order_id,
                    "ordered_at": order.ordered_at.isoformat(),
                    "quantity": order.quantity,
                    "revenue": str(order.revenue),
                    "product_id": order.product_id,
                    "unit_cost": str(order.unit_cost) if order.unit_cost is not None else None,
                }
                connection.execute(
                    "INSERT INTO raw_ingestions VALUES (?, ?, ?, ?)",
                    (source_id, "etsy", now, json.dumps(safe_payload)),
                )
                connection.execute(
                    """
                    INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(order_id) DO UPDATE SET
                        source_record_id = excluded.source_record_id,
                        ordered_at = excluded.ordered_at,
                        quantity = excluded.quantity,
                        revenue = excluded.revenue,
                        product_id = excluded.product_id,
                        unit_cost = excluded.unit_cost,
                        source = excluded.source
                    """,
                    (
                        order.order_id,
                        source_id,
                        order.ordered_at.isoformat(),
                        order.quantity,
                        str(order.revenue),
                        order.product_id,
                        str(order.unit_cost) if order.unit_cost is not None else None,
                        order.source,
                    ),
                )

    def load_orders(self) -> list[Order]:
        with self._connection() as connection:
            rows = connection.execute("SELECT * FROM orders").fetchall()
        return [
            Order(
                order_id=row["order_id"],
                ordered_at=datetime.fromisoformat(row["ordered_at"]),
                quantity=row["quantity"],
                revenue=Decimal(row["revenue"]),
                product_id=row["product_id"],
                unit_cost=Decimal(row["unit_cost"]) if row["unit_cost"] is not None else None,
                source=row["source"],
            )
            for row in rows
        ]

