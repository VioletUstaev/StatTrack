import json
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
import tempfile
import threading
from unittest.mock import patch
from urllib.request import Request, urlopen
from urllib.parse import parse_qs, urlencode, urlsplit
from pathlib import Path
import unittest

from stattrack.analytics import build_demo_orders, build_demo_posts
from stattrack.web import StatTrackApp, create_server, render_dashboard


class DashboardTests(unittest.TestCase):
    def test_connected_youtube_with_no_videos_is_not_shown_as_unconnected(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            app = StatTrackApp(Path(temp_dir) / "dashboard.sqlite3")
            today = datetime.now(timezone.utc).date()
            start = today - timedelta(days=6)
            with patch.object(app.oauth, "connected", side_effect=lambda platform: platform == "youtube"):
                dashboard = render_dashboard(
                    app,
                    [],
                    [],
                    start.isoformat(),
                    today.isoformat(),
                    "all",
                )

        self.assertIn("YouTube is connected, but this channel has no videos yet", dashboard)
        self.assertIn("After you publish one, click Sync now", dashboard)
        self.assertIn("YouTube is connected, but this channel has no published videos yet", dashboard)
        self.assertNotIn("No social accounts connected yet", dashboard)

    def test_instagram_meta_app_disclaimer_remains_visible_when_credentials_are_configured(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, patch.dict(
            "os.environ",
            {
                "INSTAGRAM_CLIENT_ID": "instagram-client-id",
                "INSTAGRAM_CLIENT_SECRET": "not-a-real-secret",
                "META_CLIENT_ID": "facebook-client-id",
                "META_CLIENT_SECRET": "another-not-a-real-secret",
            },
        ):
            app = StatTrackApp(Path(temp_dir) / "dashboard.sqlite3")
            today = datetime.now(timezone.utc).date()
            start = today - timedelta(days=6)
            dashboard = render_dashboard(
                app,
                [],
                [],
                start.isoformat(),
                today.isoformat(),
                "all",
            )

        self.assertIn("Requires a Meta developer app configured for Instagram Login", dashboard)
        self.assertIn("Meta controls app eligibility", dashboard)
        self.assertIn('href="/connect/instagram"', dashboard)

    def test_empty_dashboard_has_no_fake_accounts_and_examples_are_separate(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            app = StatTrackApp(Path(temp_dir) / "dashboard.sqlite3")
            today = datetime.now(timezone.utc).date()
            start = today - timedelta(days=6)
            posts = app.posts_for_dashboard()
            orders = app.orders_for_dashboard()
            self.assertEqual(posts, [])
            self.assertEqual(orders, [])

            dashboard = render_dashboard(
                app,
                posts,
                orders,
                start.isoformat(),
                today.isoformat(),
                "all",
                all_orders=orders,
            )
            self.assertIn("No social accounts connected yet", dashboard)
            self.assertIn("View example dashboard", dashboard)
            self.assertIn("Not connected", dashboard)
            self.assertNotIn("Example only", dashboard)
            self.assertNotIn("18300", dashboard)
            self.assertNotIn("At a glance", dashboard)
            self.assertNotIn("Maya Makes Prints", dashboard)
            self.assertNotIn("TikTok", dashboard)
            self.assertNotIn("Etsy sales data", dashboard)
            self.assertNotIn("orders-template.csv", dashboard)
            self.assertNotIn("Orders / revenue", dashboard)

            example_posts = build_demo_posts()
            example_orders = build_demo_orders()
            example_page = render_dashboard(
                app,
                example_posts,
                example_orders,
                start.isoformat(),
                today.isoformat(),
                "all",
                all_orders=example_orders,
                example_mode=True,
            )
            self.assertIn("Example dashboard", example_page)
            self.assertIn("Views", example_page)
            self.assertIn("YouTube", example_page)
            self.assertIn("Instagram", example_page)
            self.assertIn("Facebook Pages", example_page)
            self.assertNotIn("TikTok", example_page)
            self.assertNotIn("Etsy sales data", example_page)
            self.assertIn("Example only", example_page)
            self.assertIn("EXAMPLE PROFILE", example_page)
            self.assertIn("Connected and logged in", example_page)
            self.assertNotIn("Before sign-in, set up a Meta developer app", example_page)
            self.assertNotIn("Not set up yet. Complete the one-time app setup", example_page)
            self.assertNotIn("Connected for this run", example_page)
            self.assertIn("YouTube account", example_page)
            self.assertIn("Instagram account", example_page)
            self.assertIn("Facebook Pages account", example_page)
            self.assertIn("Profile details are not included in the current sync.", example_page)
            self.assertNotIn("Maya Makes Prints", example_page)
            self.assertNotIn("@mayamakesprints", example_page)
            self.assertNotIn("Subscribers", example_page)
            self.assertNotIn("Followers", example_page)
            self.assertNotIn("18,420", example_page)
            self.assertNotIn("12,800", example_page)
            self.assertNotIn("8,650", example_page)
            self.assertNotIn("24,700", example_page)
            self.assertIn("Sign-in preview only", example_page)
            self.assertNotIn('href="/connect/instagram"', example_page)
            self.assertLess(
                example_page.index("Platform metrics"),
                example_page.index("Combined post views"),
            )

    def test_connected_instagram_card_uses_profile_preview_and_success_status(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, patch.dict(
            "os.environ",
            {
                "INSTAGRAM_CLIENT_ID": "instagram-client-id",
                "INSTAGRAM_CLIENT_SECRET": "not-a-real-secret",
            },
        ):
            app = StatTrackApp(Path(temp_dir) / "dashboard.sqlite3")
            today = datetime.now(timezone.utc).date()
            start = today - timedelta(days=6)
            with patch.object(app.oauth, "connected", side_effect=lambda platform: platform == "instagram"):
                dashboard = render_dashboard(
                    app,
                    [],
                    [],
                    start.isoformat(),
                    today.isoformat(),
                    "all",
                )

        self.assertIn("Instagram account", dashboard)
        self.assertIn("Profile details are not included in the current sync.", dashboard)
        self.assertIn("LIVE CONNECTION", dashboard)
        self.assertIn("Connected and logged in. Insights depend on account type and post type.", dashboard)
        self.assertNotIn("Meta controls app eligibility", dashboard)
        self.assertIn('action="/sync/instagram"', dashboard)

    def test_local_server_serves_dashboard_and_health_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            app = StatTrackApp(Path(temp_dir) / "server.sqlite3")
            server = create_server(app, port=0)
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                root = f"http://127.0.0.1:{server.server_port}"
                with urlopen(root + "/health", timeout=2) as response:
                    self.assertEqual(response.read(), b"ok")
                with urlopen(root, timeout=2) as response:
                    dashboard = response.read().decode("utf-8")
                    self.assertEqual(response.status, 200)
                    self.assertIn("Your content, in one view.", dashboard)
                    self.assertIn("No social accounts connected yet", dashboard)
                    self.assertIn("Set up Instagram sign-in", dashboard)
                    self.assertIn("Before sign-in, set up a Meta developer app for Instagram Login", dashboard)
                    self.assertIn("never asks for your social password", dashboard)
                    self.assertNotIn("TikTok", dashboard)
                    self.assertNotIn("Etsy sales data", dashboard)
                    self.assertNotIn("orders-template.csv", dashboard)
                    self.assertNotIn("Orders / revenue", dashboard)
                    self.assertNotIn("18300", dashboard)
                with urlopen(root + "/setup/youtube", timeout=2) as response:
                    setup = response.read().decode("utf-8")
                    content_security_policy = response.headers["Content-Security-Policy"]
                    self.assertIn("Connect your YouTube account", setup)
                    self.assertIn("connect-src 'self'", content_security_policy)
                    self.assertIn("Save and continue", setup)
                    self.assertIn("Google will show the same bold words", setup)
                    self.assertIn("YouTube Data API v3", setup)
                    self.assertIn("Google Auth Platform", setup)
                    self.assertIn("<strong>App name</strong>", setup)
                    self.assertIn("not</strong> the app name", setup)
                    self.assertIn("Web application", setup)
                    self.assertIn("Authorized redirect URIs", setup)
                    self.assertIn("Client ID", setup)
                    self.assertIn('action="/setup/credentials/youtube"', setup)
                    self.assertIn('name="client_secret" type="password"', setup)
                    self.assertIn('id="provider-credentials-form"', setup)
                    self.assertIn('src="/setup-credentials.js"', setup)
                    self.assertIn("open or edit project files", setup)
                    self.assertNotIn(".env", setup)
                    self.assertIn("127.0.0.1", setup)
                with urlopen(root + "/setup-credentials.js", timeout=2) as response:
                    self.assertEqual(response.status, 200)
                    credential_script = response.read().decode("utf-8")
                    self.assertIn("Saving...", credential_script)
                    self.assertIn('window.open("about:blank", "_blank")', credential_script)
                    self.assertIn("signInWindow.location.replace(authorizationUrl.href)", credential_script)
                    self.assertIn("Allow pop-ups for StatTrack", credential_script)
                    self.assertIn("The sign-in page is open in another tab", credential_script)
                    self.assertIn("button.disabled = false;", credential_script)
                settings_path = Path(temp_dir) / ".env"
                credential_body = urlencode(
                    {"client_id": "test-client-id", "client_secret": "test-client-secret"}
                ).encode("utf-8")
                with patch("stattrack.oauth.LOCAL_ENV_PATH", settings_path), patch.dict(
                    "os.environ",
                    {"YOUTUBE_CLIENT_ID": "", "YOUTUBE_CLIENT_SECRET": ""},
                ):
                    credential_request = Request(
                        root + "/setup/credentials/youtube",
                        data=credential_body,
                        headers={
                            "Content-Type": "application/x-www-form-urlencoded",
                            "Origin": root,
                        },
                        method="POST",
                    )
                    with urlopen(credential_request, timeout=2) as response:
                        self.assertEqual(response.status, 200)
                        response_body = response.read().decode("utf-8")
                    authorization_response = json.loads(response_body)
                    location = authorization_response["authorization_url"]
                    self.assertIn("accounts.google.com/o/oauth2/v2/auth", location)
                    query = parse_qs(urlsplit(location).query)
                    self.assertEqual(query["client_id"], ["test-client-id"])
                    self.assertNotIn("test-client-secret", response_body)
                    self.assertIn("YOUTUBE_CLIENT_ID=test-client-id", settings_path.read_text(encoding="utf-8"))
                    self.assertIn(
                        "YOUTUBE_CLIENT_SECRET=test-client-secret",
                        settings_path.read_text(encoding="utf-8"),
                    )
                    empty_request = Request(
                        root + "/setup/credentials/youtube",
                        data=urlencode({"client_id": "", "client_secret": ""}).encode("utf-8"),
                        headers={
                            "Content-Type": "application/x-www-form-urlencoded",
                            "Origin": "null",
                        },
                        method="POST",
                    )
                    with self.assertRaises(HTTPError) as raised:
                        urlopen(empty_request, timeout=2)
                    self.assertEqual(raised.exception.code, 400)
                    error_body = raised.exception.read().decode("utf-8")
                    self.assertIn("Enter both values", json.loads(error_body)["error"])
                    raised.exception.close()
                with urlopen(root + "/setup/instagram", timeout=2) as response:
                    instagram_setup = response.read().decode("utf-8")
                    self.assertIn("Set up Instagram sign-in for StatTrack", instagram_setup)
                    self.assertIn("Save and continue", instagram_setup)
                    self.assertIn("Meta may impose additional app", instagram_setup)
                    self.assertIn("creating a developer app does not guarantee", instagram_setup)
                    self.assertIn("StatTrack cannot override that decision", instagram_setup)
                    self.assertIn("copy code from Meta", instagram_setup)
                    self.assertIn("does not connect Facebook to your StatTrack account", instagram_setup)
                    self.assertIn("You authorize with Instagram, not Facebook", instagram_setup)
                    self.assertIn("Instagram App ID", instagram_setup)
                    self.assertIn('action="/setup/credentials/instagram"', instagram_setup)
                    self.assertIn("Instagram App Secret from Meta", instagram_setup)
                    self.assertIn("Invalid platform app", instagram_setup)
                    self.assertIn("Business login settings", instagram_setup)
                    self.assertNotIn(".env", instagram_setup)
                    self.assertIn("Other", instagram_setup)
                    self.assertIn("Business", instagram_setup)
                    self.assertIn("API setup with Instagram Login", instagram_setup)
                    self.assertIn("Do not choose Facebook Login", instagram_setup)
                    self.assertIn("separate Meta app for Instagram", instagram_setup)
                    self.assertIn(
                        'href="https://developers.facebook.com/"',
                        instagram_setup,
                    )
                    self.assertIn("My Apps \u2192 Create App", instagram_setup)
                    self.assertNotIn("developers.facebook.com/apps/creation/", instagram_setup)
                    self.assertNotIn("documentation/instagram-platform", instagram_setup)
                with urlopen(root + "/setup/facebook", timeout=2) as response:
                    facebook_setup = response.read().decode("utf-8")
                    self.assertIn('action="/setup/credentials/facebook"', facebook_setup)
                    self.assertIn("App Secret from Meta", facebook_setup)
                with patch.dict(
                    "os.environ",
                    {"YOUTUBE_CLIENT_ID": "", "YOUTUBE_CLIENT_SECRET": ""},
                ):
                    with urlopen(root + "/connect/youtube", timeout=2) as response:
                        connect_setup = response.read().decode("utf-8")
                        self.assertEqual(response.status, 200)
                        self.assertIn("Connect your YouTube account", connect_setup)
                        self.assertNotIn("Add YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET", connect_setup)
                with urlopen(root + "/?example=1", timeout=2) as response:
                    example_dashboard = response.read().decode("utf-8")
                    self.assertIn("Example dashboard", example_dashboard)
                    self.assertIn("synthetic", example_dashboard.lower())
                    self.assertNotIn("TikTok", example_dashboard)
                    self.assertNotIn("Etsy sales data", example_dashboard)

                boundary = "stattrack-test-boundary"
                csv_body = (
                    "order_id,ordered_at,quantity,revenue,product_id,unit_cost,buyer_email\n"
                    "order-live,2026-12-04T10:00:00Z,1,25.00,print-1,8.00,private@example.test\n"
                ).encode("utf-8")
                body = (
                    f"--{boundary}\r\n"
                    'Content-Disposition: form-data; name="orders_csv"; filename="orders.csv"\r\n'
                    "Content-Type: text/csv\r\n\r\n"
                ).encode("ascii") + csv_body + f"\r\n--{boundary}--\r\n".encode("ascii")
                request = Request(
                    root + "/orders",
                    data=body,
                    headers={
                        "Content-Type": f"multipart/form-data; boundary={boundary}",
                        "Origin": root,
                    },
                    method="POST",
                )
                with urlopen(request, timeout=2) as response:
                    self.assertIn("Imported 1 Etsy order rows.", response.read().decode("utf-8"))
                self.assertIn("order-live", {order.order_id for order in app.store.load_orders()})
                self.assertNotIn("private@example.test", (Path(temp_dir) / "server.sqlite3").read_text(
                    encoding="latin-1"
                ))
            finally:
                server.shutdown()
                thread.join(timeout=2)
                server.server_close()


if __name__ == "__main__":
    unittest.main()

