from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .models import PLATFORM_LABELS, Post


API_VERSION = os.environ.get("META_GRAPH_API_VERSION", "v27.0")
REQUEST_TIMEOUT_SECONDS = 15
STATE_TTL_SECONDS = 600
LOCAL_ENV_PATH = Path(__file__).resolve().parent.parent / ".env"


class OAuthError(Exception):
    """A safe, user-presentable OAuth or provider API error."""


@dataclass(frozen=True)
class Provider:
    key: str
    client_id_env: str
    client_secret_env: str
    authorization_url: str
    token_url: str
    scopes: tuple[str, ...]
    client_id_param: str = "client_id"


PROVIDERS = {
    "youtube": Provider(
        "youtube",
        "YOUTUBE_CLIENT_ID",
        "YOUTUBE_CLIENT_SECRET",
        "https://accounts.google.com/o/oauth2/v2/auth",
        "https://oauth2.googleapis.com/token",
        (
            "https://www.googleapis.com/auth/youtube.readonly",
        ),
    ),
    "instagram": Provider(
        "instagram",
        "INSTAGRAM_CLIENT_ID",
        "INSTAGRAM_CLIENT_SECRET",
        "https://www.instagram.com/oauth/authorize",
        "https://api.instagram.com/oauth/access_token",
        ("instagram_business_basic", "instagram_business_manage_insights"),
    ),
    "facebook": Provider(
        "facebook",
        "META_CLIENT_ID",
        "META_CLIENT_SECRET",
        f"https://www.facebook.com/{API_VERSION}/dialog/oauth",
        f"https://graph.facebook.com/{API_VERSION}/oauth/access_token",
        ("pages_show_list", "pages_read_engagement"),
    ),
    "tiktok": Provider(
        "tiktok",
        "TIKTOK_CLIENT_KEY",
        "TIKTOK_CLIENT_SECRET",
        "https://www.tiktok.com/v2/auth/authorize/",
        "https://open.tiktokapis.com/v2/oauth/token/",
        ("user.info.basic", "video.list"),
        client_id_param="client_key",
    ),
}


class OAuthManager:
    """Runs OAuth authorization and read-only syncs for one local app process."""

    def __init__(self) -> None:
        self._states: dict[str, tuple[str, float, str | None]] = {}
        self._tokens: dict[str, dict[str, Any]] = {}
        self._last_errors: dict[str, str] = {}

    def is_configured(self, platform: str) -> bool:
        provider = _provider(platform)
        return bool(os.environ.get(provider.client_id_env) and os.environ.get(provider.client_secret_env))

    def save_credentials(self, platform: str, client_id: str, client_secret: str) -> None:
        provider = _provider(platform)
        if platform == "tiktok":
            raise OAuthError("TikTok setup is not available in this local version.")
        client_id = client_id.strip()
        client_secret = client_secret.strip()
        if not client_id or not client_secret:
            raise OAuthError("Enter both values before saving.")
        if len(client_id) > 4096 or len(client_secret) > 4096:
            raise OAuthError("One of the values is too long.")
        if any(character in value for value in (client_id, client_secret) for character in "\r\n\x00"):
            raise OAuthError("Each value must fit on one line.")
        if platform in ("instagram", "facebook"):
            other_platform = "facebook" if platform == "instagram" else "instagram"
            other_client_id = os.environ.get(PROVIDERS[other_platform].client_id_env)
            if other_client_id and client_id == other_client_id:
                raise OAuthError("Instagram and Facebook need different Meta apps. Enter the ID from the other app.")

        values = {
            provider.client_id_env: client_id,
            provider.client_secret_env: client_secret,
        }
        try:
            _save_local_env_values(LOCAL_ENV_PATH, values)
        except OSError as exc:
            raise OAuthError(
                "StatTrack could not save the values on this computer. Check that the StatTrack folder is writable."
            ) from exc

        self.disconnect(platform)
        os.environ.update(values)

    def is_connectable(self, platform: str) -> tuple[bool, str | None]:
        _provider(platform)
        if platform == "tiktok":
            return (
                False,
                "TikTok requires an HTTPS callback and a hosted app. This local-only prototype keeps "
                "TikTok sample data available but does not enable its live login.",
            )
        if platform in ("instagram", "facebook"):
            other_platform = "facebook" if platform == "instagram" else "instagram"
            client_id = os.environ.get(PROVIDERS[platform].client_id_env)
            other_client_id = os.environ.get(PROVIDERS[other_platform].client_id_env)
            if client_id and client_id == other_client_id:
                return (
                    False,
                    "Instagram and Facebook must use separate Meta apps with different app IDs.",
                )
        if not self.is_configured(platform):
            return False, "This StatTrack copy needs provider setup before sign-in is available."
        return True, None

    def connected(self, platform: str) -> bool:
        token = self._tokens.get(platform)
        if not token:
            return False
        expires_at = token.get("expires_at")
        return expires_at is None or expires_at > time.time() + 30

    def status(self, platform: str) -> str:
        if self.connected(platform):
            return "Connected for this run"
        if platform in self._last_errors:
            return self._last_errors[platform]
        connectable, reason = self.is_connectable(platform)
        return "Ready to connect" if connectable else reason or "Not configured"

    def last_error(self, platform: str) -> str | None:
        return self._last_errors.get(platform)

    def start_url(self, platform: str) -> str:
        provider = _provider(platform)
        connectable, reason = self.is_connectable(platform)
        if not connectable:
            raise OAuthError(reason or "This platform is not configured.")
        client_id = os.environ[provider.client_id_env]
        redirect_uri = _redirect_uri(platform)
        state = secrets.token_urlsafe(32)
        code_verifier = secrets.token_urlsafe(64) if platform == "youtube" else None
        self._states[state] = (platform, time.time() + STATE_TTL_SECONDS, code_verifier)
        self._purge_states()
        params = {
            provider.client_id_param: client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(provider.scopes) if platform == "youtube" else ",".join(provider.scopes),
            "state": state,
        }
        if platform == "youtube":
            params["access_type"] = "offline"
            params["prompt"] = "consent"
            params["code_challenge"] = _code_challenge(code_verifier or "")
            params["code_challenge_method"] = "S256"
        if platform == "instagram":
            params["enable_fb_login"] = "false"
        return provider.authorization_url + "?" + urlencode(params)

    def finish(self, platform: str, query: dict[str, list[str]]) -> None:
        provider = _provider(platform)
        state = _first(query, "state")
        expected = self._states.pop(state, None) if state else None
        if not expected or expected[0] != platform or expected[1] < time.time():
            raise OAuthError("The login request expired or could not be verified. Please try again.")
        provider_error = _first(query, "error_description") or _first(query, "error")
        if provider_error:
            raise OAuthError("The platform did not authorize this connection.")
        code = _first(query, "code")
        if not code:
            raise OAuthError("The platform did not return an authorization code.")

        payload = {
            "client_id": os.environ[provider.client_id_env],
            "client_secret": os.environ[provider.client_secret_env],
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": _redirect_uri(platform),
        }
        if expected[2]:
            payload["code_verifier"] = expected[2]
        if platform == "tiktok":
            payload["client_key"] = payload.pop("client_id")
        response = _request_json(provider.token_url, method="POST", form=payload)
        token = response.get("access_token")
        if not token and platform == "instagram":
            token_data = response.get("data")
            if isinstance(token_data, list) and token_data and isinstance(token_data[0], dict):
                token = token_data[0].get("access_token")
        if not token:
            raise OAuthError("The platform did not issue an access token.")
        expires_in = response.get("expires_in")
        self._tokens[platform] = {
            "access_token": str(token),
            "expires_at": time.time() + int(expires_in) if expires_in else None,
        }
        self._last_errors.pop(platform, None)

    def disconnect(self, platform: str) -> None:
        _provider(platform)
        self._tokens.pop(platform, None)
        self._last_errors.pop(platform, None)

    def sync(self, platform: str) -> tuple[list[Post], str | None]:
        if not self.connected(platform):
            raise OAuthError(f"Connect {PLATFORM_LABELS[platform]} again before syncing.")
        access_token = self._tokens[platform]["access_token"]
        try:
            if platform == "youtube":
                posts, warning = _sync_youtube(access_token)
            elif platform == "instagram":
                posts, warning = _sync_instagram(access_token)
            elif platform == "facebook":
                posts, warning = _sync_facebook(access_token)
            elif platform == "tiktok":
                posts, warning = _sync_tiktok(access_token)
            else:
                raise OAuthError("This platform is not supported.")
        except OAuthError as exc:
            self._last_errors[platform] = str(exc)
            raise
        self._last_errors[platform] = warning or ""
        if not warning:
            self._last_errors.pop(platform, None)
        return posts, warning

    def _purge_states(self) -> None:
        now = time.time()
        self._states = {key: value for key, value in self._states.items() if value[1] >= now}


def _provider(platform: str) -> Provider:
    try:
        return PROVIDERS[platform]
    except KeyError as exc:
        raise OAuthError("Unknown social platform.") from exc


def _save_local_env_values(path: Path, updates: dict[str, str]) -> None:
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    output: list[str] = []
    written: set[str] = set()
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in line:
            name = line.split("=", 1)[0].strip()
            if name in updates:
                if name not in written:
                    output.append(f"{name}={updates[name]}")
                    written.add(name)
                continue
        output.append(line)
    output.extend(f"{name}={value}" for name, value in updates.items() if name not in written)
    content = "\n".join(output) + "\n"

    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix=".stattrack-settings-",
        dir=path.parent,
        text=True,
    )
    try:
        with os.fdopen(file_descriptor, "w", encoding="utf-8", newline="\n") as temporary_file:
            temporary_file.write(content)
        os.replace(temporary_name, path)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def _redirect_uri(platform: str) -> str:
    port = os.environ.get("STATTRACK_PORT", "8765")
    return f"http://127.0.0.1:{port}/oauth/{platform}/callback"


def _first(query: dict[str, list[str]], key: str) -> str | None:
    values = query.get(key)
    return values[0] if values else None


def _code_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _request_json(
    url: str,
    method: str = "GET",
    form: dict[str, str] | None = None,
    token: str | None = None,
    json_body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    headers = {"Accept": "application/json", "User-Agent": "StatTrack-local-prototype/0.1"}
    body = None
    if form is not None:
        body = urlencode(form).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if json_body is not None:
        body = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(url, data=body, headers=headers, method=method)
    try:
        with urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            data = json.loads(response.read(2_000_000).decode("utf-8"))
    except HTTPError as exc:
        if exc.code in (401, 403):
            raise OAuthError("The platform rejected access. Reconnect and confirm the requested read permissions.") from exc
        raise OAuthError(f"The platform API returned HTTP {exc.code}.") from exc
    except (URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise OAuthError("Could not read a valid response from the platform. Try syncing again.") from exc
    if not isinstance(data, dict):
        raise OAuthError("The platform returned an unexpected response.")
    if data.get("error"):
        error = data["error"]
        code = error.get("code") if isinstance(error, dict) else None
        if code in (190, 401, 403):
            raise OAuthError("The platform rejected access. Reconnect and confirm the requested read permissions.")
        raise OAuthError("The platform API rejected this request. Check app review and account permissions.")
    return data


def _sync_youtube(token: str) -> tuple[list[Post], str | None]:
    channels = _request_json(
        "https://www.googleapis.com/youtube/v3/channels?part=contentDetails&mine=true",
        token=token,
    )
    channel_items = channels.get("items") or []
    if not channel_items:
        return [], (
            "Google authorized StatTrack, but this Google account has no YouTube channel available. "
            "Try signing in with the Google account that owns your channel."
        )
    playlist_id = channel_items[0].get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads")
    if not playlist_id:
        return [], "YouTube did not return an uploads playlist."
    playlist = _request_json(
        "https://www.googleapis.com/youtube/v3/playlistItems?"
        + urlencode({"part": "contentDetails", "playlistId": playlist_id, "maxResults": 50}),
        token=token,
    )
    video_ids = [
        item.get("contentDetails", {}).get("videoId")
        for item in playlist.get("items", [])
        if item.get("contentDetails", {}).get("videoId")
    ]
    if not video_ids:
        return [], (
            "Your YouTube connection worked, but this channel has no uploaded videos yet. "
            "Video stats will appear after you publish a video."
        )
    videos = _request_json(
        "https://www.googleapis.com/youtube/v3/videos?"
        + urlencode({"part": "snippet,statistics", "id": ",".join(video_ids)}),
        token=token,
    )
    posts = []
    for item in videos.get("items", []):
        snippet = item.get("snippet", {})
        stats = item.get("statistics", {})
        posts.append(
            Post(
                post_id=str(item.get("id", "")),
                platform="youtube",
                published_at=_parse_datetime(snippet.get("publishedAt")),
                title=str(snippet.get("title", "YouTube video"))[:300],
                views=_to_int(stats.get("viewCount")),
                likes=_to_int(stats.get("likeCount")),
                comments=_to_int(stats.get("commentCount")),
                source="live",
                source_payload={
                    "id": item.get("id"),
                    "published_at": snippet.get("publishedAt"),
                    "title": str(snippet.get("title", ""))[:300],
                    "views": stats.get("viewCount"),
                    "likes": stats.get("likeCount"),
                    "comments": stats.get("commentCount"),
                },
            )
        )
    return posts, "The current adapter does not fetch YouTube Analytics shares, reach, or earnings."


def _sync_instagram(token: str) -> tuple[list[Post], str | None]:
    base = f"https://graph.instagram.com/{API_VERSION}"
    response = _request_json(
        base
        + "/me/media?"
        + urlencode(
            {
                "fields": "id,caption,media_type,timestamp,like_count,comments_count,media_product_type",
                "limit": "100",
            }
        ),
        token=token,
    )
    posts: list[Post] = []
    warnings: list[str] = []
    for item in response.get("data", []):
        media_id = str(item.get("id", ""))
        product_type = item.get("media_product_type", "")
        metrics = ["views", "reach", "saved", "shares", "reposts"]
        if product_type not in ("REELS", "STORY"):
            metrics.remove("views")
        insight_values: dict[str, int] = {}
        if media_id:
            try:
                insights = _request_json(
                    f"{base}/{media_id}/insights?"
                    + urlencode({"metric": ",".join(metrics), "period": "lifetime"}),
                    token=token,
                )
                insight_values = {
                    str(metric.get("name")): _to_int(
                        (metric.get("values") or [{}])[0].get("value")
                    )
                    for metric in insights.get("data", [])
                    if metric.get("values")
                }
            except OAuthError:
                warnings.append("Some Instagram insight fields were unavailable for one or more posts.")
        caption = str(item.get("caption", "Instagram post")).strip()
        posts.append(
            Post(
                post_id=media_id,
                platform="instagram",
                published_at=_parse_datetime(item.get("timestamp")),
                title=(caption or "Instagram post")[:300],
                views=insight_values.get("views"),
                likes=_to_int(item.get("like_count")),
                comments=_to_int(item.get("comments_count")),
                shares=insight_values.get("shares"),
                saves=insight_values.get("saved"),
                reposts=insight_values.get("reposts"),
                reach=insight_values.get("reach"),
                source="live",
                source_payload={
                    "id": media_id,
                    "media_type": item.get("media_type"),
                    "published_at": item.get("timestamp"),
                    "title": (caption or "Instagram post")[:300],
                    "likes": item.get("like_count"),
                    "comments": item.get("comments_count"),
                    **insight_values,
                },
            )
        )
    warning = warnings[0] if warnings else None
    return posts, warning


def _sync_facebook(token: str) -> tuple[list[Post], str | None]:
    base = f"https://graph.facebook.com/{API_VERSION}"
    page_data = _request_json(
        base + "/me/accounts?" + urlencode({"fields": "id,name,access_token", "limit": "100"}),
        token=token,
    )
    posts: list[Post] = []
    for page in page_data.get("data", []):
        page_id = str(page.get("id", ""))
        page_token = page.get("access_token")
        if not page_id or not page_token:
            continue
        page_posts = _request_json(
            f"{base}/{page_id}/posts?"
            + urlencode(
                {
                    "fields": "id,message,created_time,shares,likes.summary(true),comments.summary(true)",
                    "limit": "100",
                }
            ),
            token=str(page_token),
        )
        for item in page_posts.get("data", []):
            post_id = str(item.get("id", ""))
            likes = item.get("likes", {}).get("summary", {}).get("total_count")
            comments = item.get("comments", {}).get("summary", {}).get("total_count")
            shares = item.get("shares", {}).get("count")
            message = str(item.get("message", "Facebook Page post")).strip()
            posts.append(
                Post(
                    post_id=post_id,
                    platform="facebook",
                    published_at=_parse_datetime(item.get("created_time")),
                    title=(message or "Facebook Page post")[:300],
                    likes=_to_int(likes),
                    comments=_to_int(comments),
                    shares=_to_int(shares),
                    source="live",
                    source_payload={
                        "id": post_id,
                        "created_time": item.get("created_time"),
                        "title": (message or "Facebook Page post")[:300],
                        "likes": likes,
                        "comments": comments,
                        "shares": shares,
                    },
                )
            )
    return posts, "The current adapter does not fetch Facebook Page reach or view insights."


def _sync_tiktok(token: str) -> tuple[list[Post], str | None]:
    fields = "id,title,create_time,view_count,like_count,comment_count,share_count"
    response = _request_json(
        f"https://open.tiktokapis.com/v2/video/list/?{urlencode({'fields': fields})}",
        method="POST",
        token=token,
        json_body={"max_count": 20},
    )
    data = response.get("data", {})
    posts = []
    for item in data.get("videos", []):
        post_id = str(item.get("id", ""))
        posts.append(
            Post(
                post_id=post_id,
                platform="tiktok",
                published_at=_parse_datetime(item.get("create_time")),
                title=str(item.get("title", "TikTok video"))[:300],
                views=_to_int(item.get("view_count")),
                likes=_to_int(item.get("like_count")),
                comments=_to_int(item.get("comment_count")),
                shares=_to_int(item.get("share_count")),
                source="live",
                source_payload={
                    "id": post_id,
                    "create_time": item.get("create_time"),
                    "title": str(item.get("title", ""))[:300],
                    "view_count": item.get("view_count"),
                    "like_count": item.get("like_count"),
                    "comment_count": item.get("comment_count"),
                    "share_count": item.get("share_count"),
                },
            )
        )
    return posts, "TikTok's video list does not include saves, reposts, reach, or earnings."


def _parse_datetime(value: Any) -> datetime:
    if not value:
        raise OAuthError("A post was missing its publish date; this sync was not saved.")
    try:
        if isinstance(value, (int, float)):
            parsed = datetime.fromtimestamp(value, tz=timezone.utc)
        else:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise OAuthError("A post had an invalid publish date; this sync was not saved.") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _to_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None

