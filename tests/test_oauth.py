import os
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from stattrack.oauth import OAuthError, OAuthManager


class OAuthTests(TestCase):
    def setUp(self) -> None:
        self.environment = patch.dict(
            os.environ,
            {
                "YOUTUBE_CLIENT_ID": "local-client-id",
                "YOUTUBE_CLIENT_SECRET": "not-a-real-secret",
                "INSTAGRAM_CLIENT_ID": "instagram-client-id",
                "INSTAGRAM_CLIENT_SECRET": "not-a-real-secret",
                "META_CLIENT_ID": "facebook-client-id",
                "META_CLIENT_SECRET": "another-not-a-real-secret",
            },
            clear=True,
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.manager = OAuthManager()

    def test_authorization_requests_read_only_youtube_scopes_and_state(self) -> None:
        authorization_url = self.manager.start_url("youtube")
        query = parse_qs(urlsplit(authorization_url).query)
        scopes = query["scope"][0].split()
        self.assertIn("https://www.googleapis.com/auth/youtube.readonly", scopes)
        self.assertNotIn("https://www.googleapis.com/auth/youtube", scopes)
        self.assertEqual(query["redirect_uri"][0], "http://127.0.0.1:8765/oauth/youtube/callback")
        self.assertEqual(query["code_challenge_method"][0], "S256")
        self.assertEqual(len(query["code_challenge"][0]), 43)
        self.assertEqual(len(query["state"][0]), 43)

    def test_instagram_authorization_does_not_force_reauthentication(self) -> None:
        query = parse_qs(urlsplit(self.manager.start_url("instagram")).query)
        scopes = query["scope"][0].split(",")
        self.assertIn("instagram_business_basic", scopes)
        self.assertIn("instagram_business_manage_insights", scopes)
        self.assertEqual(query["enable_fb_login"], ["false"])
        self.assertNotIn("force_reauth", query)

    def test_saving_credentials_updates_local_settings_without_losing_other_values(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            settings_path = Path(temp_dir) / ".env"
            settings_path.write_text(
                "# Keep this comment\nMETA_CLIENT_ID=existing-meta-id\nYOUTUBE_CLIENT_ID=old-id\n",
                encoding="utf-8",
            )
            with patch("stattrack.oauth.LOCAL_ENV_PATH", settings_path):
                self.manager.save_credentials("youtube", "new-id", "new-secret")

            saved = settings_path.read_text(encoding="utf-8")
            self.assertIn("# Keep this comment", saved)
            self.assertIn("META_CLIENT_ID=existing-meta-id", saved)
            self.assertIn("YOUTUBE_CLIENT_ID=new-id", saved)
            self.assertIn("YOUTUBE_CLIENT_SECRET=new-secret", saved)
            self.assertNotIn("YOUTUBE_CLIENT_ID=old-id", saved)
            self.assertEqual(os.environ["YOUTUBE_CLIENT_ID"], "new-id")
            self.assertEqual(os.environ["YOUTUBE_CLIENT_SECRET"], "new-secret")

    def test_saving_credentials_rejects_empty_or_multiline_values(self) -> None:
        with self.assertRaisesRegex(OAuthError, "Enter both values"):
            self.manager.save_credentials("youtube", "", "secret")
        with self.assertRaisesRegex(OAuthError, "one line"):
            self.manager.save_credentials("youtube", "client-id", "secret\ninjected=value")

    def test_youtube_empty_uploads_return_a_clear_success_message(self) -> None:
        authorization = parse_qs(urlsplit(self.manager.start_url("youtube")).query)
        with patch(
            "stattrack.oauth._request_json",
            return_value={"access_token": "temporary-token"},
        ):
            self.manager.finish(
                "youtube",
                {"state": authorization["state"], "code": ["authorization-code"]},
            )

        with patch(
            "stattrack.oauth._request_json",
            side_effect=[
                {"items": [{"contentDetails": {"relatedPlaylists": {"uploads": "uploads-id"}}}]},
                {"items": []},
            ],
        ):
            posts, warning = self.manager.sync("youtube")

        self.assertEqual(posts, [])
        self.assertIn("Your YouTube connection worked", warning or "")
        self.assertIn("no uploaded videos yet", warning or "")

    def test_callback_rejects_mismatched_state_before_token_exchange(self) -> None:
        with patch("stattrack.oauth._request_json") as request:
            with self.assertRaisesRegex(OAuthError, "could not be verified"):
                self.manager.finish("youtube", {"state": ["wrong"], "code": ["bad"]})
        request.assert_not_called()

    def test_valid_callback_keeps_token_only_in_process_memory(self) -> None:
        authorization = parse_qs(urlsplit(self.manager.start_url("instagram")).query)
        self.assertIn("instagram_business_manage_insights", authorization["scope"][0].split(","))
        self.assertEqual(authorization["enable_fb_login"], ["false"])
        self.assertNotIn("force_reauth", authorization)
        self.assertNotIn("force_authentication", authorization)
        state = authorization["state"][0]
        with patch(
            "stattrack.oauth._request_json",
            return_value={"data": [{"access_token": "temporary-token", "user_id": "ig-user"}]},
        ) as exchange:
            self.manager.finish("instagram", {"state": [state], "code": ["authorization-code"]})
        self.assertEqual(exchange.call_args.kwargs["form"]["grant_type"], "authorization_code")
        self.assertTrue(self.manager.connected("instagram"))
        self.assertEqual(self.manager.status("instagram"), "Connected for this run")

    def test_instagram_and_facebook_have_separate_app_ids_and_connections(self) -> None:
        instagram_url = self.manager.start_url("instagram")
        facebook_url = self.manager.start_url("facebook")
        instagram_query = parse_qs(urlsplit(instagram_url).query)
        facebook_query = parse_qs(urlsplit(facebook_url).query)
        self.assertEqual(instagram_query["client_id"], ["instagram-client-id"])
        self.assertEqual(facebook_query["client_id"], ["facebook-client-id"])
        self.assertEqual(urlsplit(instagram_url).netloc, "www.instagram.com")
        self.assertEqual(urlsplit(facebook_url).netloc, "www.facebook.com")
        self.assertNotEqual(
            instagram_query["redirect_uri"][0],
            facebook_query["redirect_uri"][0],
        )

        with patch(
            "stattrack.oauth._request_json",
            side_effect=[
                {"access_token": "instagram-token"},
                {"access_token": "facebook-token"},
            ],
        ):
            self.manager.finish(
                "instagram",
                {"state": instagram_query["state"], "code": ["instagram-code"]},
            )
            self.manager.finish(
                "facebook",
                {"state": facebook_query["state"], "code": ["facebook-code"]},
            )

        self.assertTrue(self.manager.connected("instagram"))
        self.assertTrue(self.manager.connected("facebook"))
        self.manager.disconnect("instagram")
        self.assertFalse(self.manager.connected("instagram"))
        self.assertTrue(self.manager.connected("facebook"))

    def test_instagram_and_facebook_cannot_share_the_same_meta_app_id(self) -> None:
        with patch.dict(os.environ, {"META_CLIENT_ID": "instagram-client-id"}):
            connectable, explanation = self.manager.is_connectable("instagram")
        self.assertFalse(connectable)
        self.assertIn("separate Meta apps", explanation or "")

    def test_tiktok_live_login_is_blocked_for_local_only_app(self) -> None:
        connectable, explanation = self.manager.is_connectable("tiktok")
        self.assertFalse(connectable)
        self.assertIn("HTTPS", explanation or "")
        with self.assertRaisesRegex(OAuthError, "HTTPS callback"):
            self.manager.start_url("tiktok")


if __name__ == "__main__":
    import unittest

    unittest.main()

