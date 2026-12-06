from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import unittest

from stattrack.analytics import (
    CSVValidationError,
    attribute_orders,
    filter_posts,
    parse_orders_csv,
    summarize,
)
from stattrack.models import Order, Post


class AnalyticsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.today = date(2026, 12, 4)
        self.posts = [
            Post(
                post_id="recent",
                platform="youtube",
                published_at=datetime(2026, 12, 4, 12, tzinfo=timezone.utc),
                title="Recent video",
                views=100,
                likes=10,
                comments=2,
            ),
            Post(
                post_id="first-day",
                platform="instagram",
                published_at=datetime(2026, 11, 28, 12, tzinfo=timezone.utc),
                title="First day",
                views=50,
                likes=5,
                shares=1,
                saves=3,
                reach=42,
            ),
            Post(
                post_id="old",
                platform="facebook",
                published_at=datetime(2026, 11, 27, 23, tzinfo=timezone.utc),
                title="Outside range",
                views=500,
            ),
        ]

    def test_default_range_covers_seven_inclusive_calendar_days(self) -> None:
        result = filter_posts(self.posts, today=self.today)
        self.assertEqual({post.post_id for post in result}, {"recent", "first-day"})

    def test_filter_validates_dates_and_platform(self) -> None:
        with self.assertRaisesRegex(ValueError, "start date"):
            filter_posts(self.posts, "2026-12-05", "2026-12-04")
        with self.assertRaisesRegex(ValueError, "supported platform"):
            filter_posts(self.posts, platform="unknown", today=self.today)

    def test_unavailable_fields_remain_unavailable_in_summary(self) -> None:
        summary = summarize(self.posts[:1], [])
        self.assertEqual(summary["views"], 100)
        self.assertEqual(summary["likes"], 10)
        self.assertIsNone(summary["shares"])
        self.assertIsNone(summary["reach"])
        self.assertIsNone(summary["revenue"])
        self.assertIsNone(summary["profit"])
        self.assertEqual(self.posts[0].engagement_formula, "(likes + comments) / views")
        unavailable = Post(
            post_id="unavailable",
            platform="tiktok",
            published_at=datetime(2026, 12, 4, tzinfo=timezone.utc),
            title="No metrics",
            views=100,
        )
        self.assertIsNone(unavailable.engagement_rate)

    def test_engagement_rate_and_order_attribution_use_selected_window(self) -> None:
        post = self.posts[0]
        orders = [
            Order(
                "in-window",
                post.published_at + timedelta(hours=24),
                2,
                Decimal("40.00"),
                unit_cost=Decimal("8.00"),
            ),
            Order(
                "outside-window",
                post.published_at + timedelta(hours=49),
                1,
                Decimal("20.00"),
                unit_cost=Decimal("5.00"),
            ),
        ]
        matched = attribute_orders([post], orders, 48)[post.post_id]
        self.assertEqual(matched, (1, Decimal("40.00"), Decimal("24.00")))
        self.assertAlmostEqual(post.engagement_rate or 0, 0.12)
        with self.assertRaisesRegex(ValueError, "24, 48, or 72"):
            attribute_orders([post], orders, 30)

    def test_csv_import_discards_buyer_fields_and_calculates_profit_inputs(self) -> None:
        csv_text = (
            "order_id,ordered_at,quantity,revenue,product_id,unit_cost,buyer_email,shipping_address\n"
            "order-1,2026-12-04T10:00:00Z,2,40.00,print-1,9.00,"
            "private@example.test,1 Fake Street\n"
        )
        result = parse_orders_csv(csv_text)
        self.assertEqual(result.rejected_rows, 0)
        self.assertEqual(len(result.orders), 1)
        self.assertEqual(result.orders[0].profit, Decimal("22.00"))
        self.assertFalse(hasattr(result.orders[0], "buyer_email"))
        self.assertFalse(hasattr(result.orders[0], "shipping_address"))

    def test_csv_rejects_missing_headers_and_quarantines_bad_rows(self) -> None:
        with self.assertRaisesRegex(CSVValidationError, "Missing required columns"):
            parse_orders_csv("order_id,revenue\n1,10.00\n")
        result = parse_orders_csv(
            "order_id,ordered_at,quantity,revenue\n"
            "good,2026-12-04,1,10.00\n"
            "bad,not-a-date,zero,-2\n"
        )
        self.assertEqual(len(result.orders), 1)
        self.assertEqual(result.rejected_rows, 1)


if __name__ == "__main__":
    unittest.main()

