import json
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import unittest

from stattrack.models import Order, Post
from stattrack.store import Store


class StoreTests(unittest.TestCase):
    def test_upsert_tracks_source_and_stores_only_allowlisted_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            database = Path(temp_dir) / "stattrack.sqlite3"
            store = Store(database)
            post = Post(
                post_id="post-1",
                platform="youtube",
                published_at=datetime(2026, 12, 4, tzinfo=timezone.utc),
                title="My public post",
                views=123,
                source_payload={"buyer_email": "private@example.test"},
            )
            store.save_posts([post])
            store.save_posts([Post(**{**post.__dict__, "views": 456})])
            store.save_orders(
                [
                    Order(
                        order_id="order-1",
                        ordered_at=datetime(2026, 12, 4, tzinfo=timezone.utc),
                        quantity=1,
                        revenue=Decimal("20.00"),
                        unit_cost=Decimal("5.00"),
                    )
                ]
            )

            loaded = store.load_posts()
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0].views, 456)
            self.assertEqual(store.load_orders()[0].profit, Decimal("15.00"))

            with closing(sqlite3.connect(database)) as connection, connection:
                post_columns = {row[1] for row in connection.execute("PRAGMA table_info(posts)")}
                order_columns = {row[1] for row in connection.execute("PRAGMA table_info(orders)")}
                raw_payloads = [
                    row[0] for row in connection.execute("SELECT payload_json FROM raw_ingestions")
                ]
            self.assertNotIn("buyer_email", post_columns | order_columns)
            self.assertNotIn("private@example.test", json.dumps(raw_payloads))
            self.assertEqual(len(raw_payloads), 3)


if __name__ == "__main__":
    unittest.main()

