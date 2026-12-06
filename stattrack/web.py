from __future__ import annotations

import html
import json
import os
import re

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from .analytics import (
    CSVValidationError,
    attribute_orders,
    build_demo_orders,
    build_demo_posts,
    filter_posts,
    parse_orders_csv,
)
from .models import PLATFORMS, PLATFORM_LABELS, Order, Post
from .oauth import OAuthError, OAuthManager
from .store import Store


APP_VERSION = "0.1.0"
MAX_UPLOAD_BYTES = 1_000_000
# These providers are hidden from the demo UI until their flows can be fully tested.
DASHBOARD_PLATFORMS = ("youtube", "instagram", "facebook")
# Keep the Etsy CSV workflow in code and tests for future testing, but hide its dashboard section.
SHOW_ETSY_DASHBOARD = False
CREDENTIAL_FORM_SCRIPT = """
(() => {
  const form = document.getElementById("provider-credentials-form");
  if (!form) return;

  const button = form.querySelector('button[type="submit"]');
  const status = document.getElementById("credential-status");
  const providerHosts = {
    youtube: "accounts.google.com",
    instagram: "www.instagram.com",
    facebook: "www.facebook.com",
  };

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (button.disabled) return;

    const signInWindow = window.open("about:blank", "_blank");
    if (!signInWindow) {
      status.textContent = "Your browser blocked the new sign-in tab. Allow pop-ups for StatTrack and try again.";
      status.hidden = false;
      return;
    }
    signInWindow.opener = null;

    button.disabled = true;
    button.textContent = "Saving...";
    status.hidden = true;
    status.textContent = "";

    try {
      const response = await fetch(form.action, {
        method: "POST",
        headers: {
          "Accept": "application/json",
          "Content-Type": "application/x-www-form-urlencoded",
        },
        body: new URLSearchParams(new FormData(form)).toString(),
      });
      const result = await response.json();
      if (!response.ok) {
        throw new Error(result.error || "StatTrack could not save those values.");
      }

      const authorizationUrl = new URL(result.authorization_url);
      if (
        authorizationUrl.protocol !== "https:" ||
        authorizationUrl.hostname !== providerHosts[form.dataset.platform]
      ) {
        throw new Error("StatTrack received an invalid sign-in address.");
      }

      button.textContent = "Opening sign-in...";
      signInWindow.location.replace(authorizationUrl.href);
      status.textContent = "The sign-in page is open in another tab. Finish there, then return to this page.";
      status.hidden = false;
      button.disabled = false;
      button.textContent = "Save and continue";
    } catch (error) {
      signInWindow.close();
      status.textContent = error instanceof Error
        ? error.message
        : "StatTrack could not continue. Please try again.";
      status.hidden = false;
      button.disabled = false;
      button.textContent = "Save and continue";
    }
  });
})();
"""
class StatTrackApp:
    def __init__(self, database_path: str | Path | None = None):
        default_path = Path(__file__).resolve().parent.parent / "data" / "stattrack.sqlite3"
        self.store = Store(database_path or os.environ.get("STATTRACK_DB_PATH", default_path))
        self.oauth = OAuthManager()

    def posts_for_dashboard(self) -> list[Post]:
        return [post for post in self.store.load_posts() if post.source == "live"]

    def orders_for_dashboard(self) -> list[Order]:
        return [order for order in self.store.load_orders() if order.source == "csv"]


def make_handler(app: StatTrackApp) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "StatTrack"

        def log_message(self, _format: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            path = parsed.path
            query = parse_qs(parsed.query, keep_blank_values=True)
            if not self._host_is_local():
                self._send_text(403, "Use StatTrack from its local address.")
                return
            if path == "/health":
                self._send_text(200, "ok")
                return
            if path == "/setup-credentials.js":
                self._send(200, CREDENTIAL_FORM_SCRIPT.encode("utf-8"), "text/javascript; charset=utf-8")
                return
            if path == "/":
                self._dashboard(query)
                return
            setup_match = re.fullmatch(r"/setup/(youtube|instagram|facebook|tiktok)", path)
            if setup_match:
                self._render_page(200, render_connection_setup(setup_match.group(1)))
                return
            if path == "/orders-template.csv":
                self._send(
                    200,
                    b"order_id,ordered_at,quantity,revenue,product_id,unit_cost\r\n",
                    "text/csv; charset=utf-8",
                    extra_headers={"Content-Disposition": 'attachment; filename="etsy-orders-template.csv"'},
                )
                return
            match = re.fullmatch(r"/connect/(youtube|instagram|facebook|tiktok)", path)
            if match:
                try:
                    self._redirect(app.oauth.start_url(match.group(1)))
                except OAuthError as exc:
                    self._render_page(
                        200,
                        render_connection_setup(match.group(1), reason=str(exc)),
                    )
                return
            match = re.fullmatch(r"/oauth/(youtube|instagram|facebook|tiktok)/callback", path)
            if match:
                self._callback(match.group(1), query)
                return
            self._send_text(404, "Not found.")

        def do_POST(self) -> None:
            parsed = urlsplit(self.path)
            if not self._host_is_local() or not self._origin_is_local():
                self._send_text(403, "This request was blocked because it did not come from this local app.")
                return
            credentials_match = re.fullmatch(r"/setup/credentials/(youtube|instagram|facebook)", parsed.path)
            if credentials_match:
                self._save_credentials(credentials_match.group(1))
                return
            sync_match = re.fullmatch(r"/sync/(youtube|instagram|facebook|tiktok)", parsed.path)
            if sync_match:
                self._sync(sync_match.group(1))
                return
            disconnect_match = re.fullmatch(r"/disconnect/(youtube|instagram|facebook|tiktok)", parsed.path)
            if disconnect_match:
                try:
                    self._read_body(maximum=16_384)
                except ValueError as exc:
                    self._send_text(400, str(exc))
                    return
                app.oauth.disconnect(disconnect_match.group(1))
                self._redirect("/?notice=Disconnected%20for%20this%20run.")
                return
            if parsed.path == "/orders":
                self._import_orders()
                return
            self._send_text(404, "Not found.")

        def _callback(self, platform: str, query: dict[str, list[str]]) -> None:
            try:
                app.oauth.finish(platform, query)
                posts, warning = app.oauth.sync(platform)
                if posts:
                    app.store.save_posts(posts)
                notice = (
                    f"Connected to {PLATFORM_LABELS[platform]}; synced {len(posts)} posts."
                    if posts
                    else f"Connected to {PLATFORM_LABELS[platform]}; no posts were found yet."
                )
                destination = "/?notice=" + quote(notice)
                if warning:
                    destination += "&warning=" + quote(warning)
                self._redirect(destination)
            except OAuthError as exc:
                self._redirect("/?alert=" + quote(str(exc)))

        def _sync(self, platform: str) -> None:
            try:
                self._read_body(maximum=16_384)
            except ValueError as exc:
                self._send_text(400, str(exc))
                return
            try:
                posts, warning = app.oauth.sync(platform)
                if posts:
                    app.store.save_posts(posts)
                message = f"Synced {len(posts)} {PLATFORM_LABELS[platform]} posts."
                destination = "/?notice=" + quote(message)
                if warning:
                    destination += "&warning=" + quote(warning)
            except OAuthError as exc:
                destination = "/?alert=" + quote(str(exc))
            self._redirect(destination)

        def _save_credentials(self, platform: str) -> None:
            try:
                raw_body = self._read_body(maximum=16_384).decode("utf-8")
                fields = parse_qs(raw_body, keep_blank_values=True, max_num_fields=4)
                client_id = fields.get("client_id", [""])[0]
                client_secret = fields.get("client_secret", [""])[0]
                app.oauth.save_credentials(platform, client_id, client_secret)
                authorization_url = app.oauth.start_url(platform)
            except UnicodeDecodeError:
                self._send_json(
                    400,
                    {"error": "The form could not be read. Please try again."},
                )
                return
            except (OAuthError, ValueError) as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, {"authorization_url": authorization_url})

        def _import_orders(self) -> None:
            try:
                body = self._read_body(MAX_UPLOAD_BYTES + 32_000)
                content_type = self.headers.get("Content-Type", "")
                message = BytesParser(policy=policy.default).parsebytes(
                    f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("ascii")
                    + body
                )
                if not message.is_multipart():
                    raise CSVValidationError("Choose an Etsy CSV file to upload.")
                csv_bytes = None
                for part in message.iter_parts():
                    if part.get_param("name", header="content-disposition") == "orders_csv":
                        csv_bytes = part.get_payload(decode=True)
                        break
                if csv_bytes is None:
                    raise CSVValidationError("Choose an Etsy CSV file to upload.")
                if len(csv_bytes) > MAX_UPLOAD_BYTES:
                    raise CSVValidationError("CSV file exceeds the 1 MB upload limit.")
                text = csv_bytes.decode("utf-8-sig")
                result = parse_orders_csv(text)
                if result.orders:
                    app.store.save_orders(result.orders)
                notice = f"Imported {len(result.orders)} Etsy order rows."
                destination = "/?notice=" + quote(notice)
                if result.rejected_rows:
                    destination += "&warning=" + quote(
                        f"{result.rejected_rows} malformed row(s) were skipped; no buyer details were saved."
                    )
                self._redirect(destination)
            except (CSVValidationError, UnicodeDecodeError, ValueError) as exc:
                self._redirect("/?alert=" + quote(str(exc)))

        def _dashboard(self, query: dict[str, list[str]]) -> None:
            today = datetime.now(timezone.utc).date()
            start_value = _query_value(query, "from") or (today - timedelta(days=6)).isoformat()
            end_value = _query_value(query, "to") or today.isoformat()
            selected_platform = _query_value(query, "platform") or "all"
            example_mode = _query_value(query, "example") == "1"
            try:
                all_posts = build_demo_posts() if example_mode else app.posts_for_dashboard()
                all_orders = build_demo_orders() if example_mode else app.orders_for_dashboard()
                posts = filter_posts(
                    all_posts,
                    start_date=start_value,
                    end_date=end_value,
                    platform=selected_platform,
                    today=today,
                )
                start_date = date.fromisoformat(start_value)
                end_date = date.fromisoformat(end_value)
                orders = [
                    order for order in all_orders
                    if start_date <= _date_utc(order.ordered_at) <= end_date
                ]
            except ValueError as exc:
                self._render_page(
                    400,
                    render_dashboard(
                        app,
                        [],
                        [],
                        start_value,
                        end_value,
                        selected_platform,
                        alert=str(exc),
                    ),
                )
                return
            self._render_page(
                200,
                render_dashboard(
                    app,
                    posts,
                    orders,
                    start_value,
                    end_value,
                    selected_platform,
                    notice=_query_value(query, "notice"),
                    alert=_query_value(query, "alert"),
                    warning=_query_value(query, "warning"),
                    all_orders=all_orders,
                    example_mode=example_mode,
                ),
            )

        def _read_body(self, maximum: int) -> bytes:
            raw_length = self.headers.get("Content-Length", "")
            try:
                length = int(raw_length)
            except ValueError as exc:
                raise ValueError("A valid Content-Length header is required.") from exc
            if length < 0 or length > maximum:
                raise ValueError("This request is larger than the allowed upload size.")
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("The upload ended before it was complete.")
            return body

        def _host_is_local(self) -> bool:
            host = self.headers.get("Host", "").lower()
            return host in (f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}")

        def _origin_is_local(self) -> bool:
            origin = self.headers.get("Origin")
            if not origin or origin == "null":
                return True
            return origin in (
                f"http://127.0.0.1:{self.server.server_port}",
                f"http://localhost:{self.server.server_port}",
            )

        def _render_page(self, status: int, content: str) -> None:
            self._send(status, content.encode("utf-8"), "text/html; charset=utf-8")

        def _send_text(self, status: int, content: str) -> None:
            self._send(status, content.encode("utf-8"), "text/plain; charset=utf-8")

        def _send_json(self, status: int, content: dict[str, str]) -> None:
            self._send(
                status,
                json.dumps(content).encode("utf-8"),
                "application/json; charset=utf-8",
            )

        def _send(
            self,
            status: int,
            body: bytes,
            content_type: str,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; connect-src 'self'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
            )
            for name, value in (extra_headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def _redirect(self, target: str) -> None:
            self.send_response(303)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()

    return Handler


def create_server(app: StatTrackApp, host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("StatTrack can only bind to the local computer.")
    return ThreadingHTTPServer(("127.0.0.1", port), make_handler(app))


def render_connection_setup(
    platform: str,
    reason: str | None = None,
) -> str:
    esc = html.escape
    label = PLATFORM_LABELS[platform]
    sign_in_label = {
        "youtube": "Sign in with YouTube",
        "instagram": "Sign in with Instagram",
        "facebook": "Sign in with Facebook",
        "tiktok": "Sign in with TikTok",
    }[platform]
    port = os.environ.get("STATTRACK_PORT", "8765")
    redirect_uri = f"http://127.0.0.1:{port}/oauth/{platform}/callback"
    if platform == "tiktok":
        instructions = (
            "<h2>Live TikTok login is not available in the local app</h2>"
            "<p>TikTok requires a registered HTTPS callback address. This local prototype uses "
            "a private computer-only address, so it will not send you through an unsafe public tunnel.</p>"
            "<p>Example data is available from the dashboard. Live TikTok support can be added after "
            "StatTrack is deployed with HTTPS and proper account/session protection.</p>"
        )
    elif platform == "instagram":
        reason_note = f"<p class=\"muted\">{esc(reason)}</p>" if reason else ""
        instructions = f"""
        <h2>Set up Instagram sign-in for StatTrack</h2>
        <p class="notice warning"><strong>Before you continue:</strong> this StatTrack copy needs a Meta
        developer app configured for Instagram Login. The person setting it up must be able to create and
        configure an app in Meta for Developers using a Facebook account. Meta may impose additional app
        or account eligibility requirements; creating a developer app does not guarantee Meta will allow
        sign-in. You authorize with Instagram, not Facebook. If Meta says “Invalid platform app”, it has
        rejected the app setup before returning to StatTrack, and StatTrack cannot override that decision.</p>
        <p>These are one-time setup steps for the person running this copy of StatTrack. You do not need to
        copy code from Meta. StatTrack only reads stats; it does not publish posts.</p>
        <h3>In Meta</h3>
        <ol>
          <li>Open <a href="https://developers.facebook.com/" target="_blank" rel="noopener noreferrer">
        Meta for Developers</a> and sign in with Facebook. Meta requires this Facebook sign-in to
        create the app. It does not connect Facebook to your StatTrack account.</li>
          <li>Click <strong>My Apps → Create App</strong>. Choose <strong>Other</strong>, then
        <strong>Business</strong>.</li>
          <li>In the new app, find <strong>Instagram</strong> and click <strong>Set up</strong>.
        Choose <strong>API setup with Instagram Login</strong>. Do not choose Facebook Login.
        Make a separate Meta app for Instagram; do not reuse the Facebook app.</li>
          <li>Find Instagram's business login settings. In the box called
        <strong>OAuth Redirect URIs</strong>, add this address exactly:
        <p><code>{esc(redirect_uri)}</code></p>
        Click <strong>Save</strong>.</li>
          <li>On that Instagram settings page, copy the <strong>Instagram App ID</strong> and
        <strong>Instagram App Secret</strong>. Do not paste the secret into a chat or send it to anyone.</li>
        </ol>
        <h3>If Instagram says “Invalid platform app”</h3>
        <p>In Meta, confirm the app type is <strong>Business</strong>, Instagram is set up with
        <strong>API setup with Instagram Login</strong>, and the ID and secret came from
        <strong>Instagram → API setup with Instagram Login → Set up Instagram business login → Business login settings</strong>.
        Do not use the app's general ID or Facebook Login credentials. Confirm the OAuth Redirect URI
        exactly matches the address above.</p>
        <h3>Then sign in</h3>
        <p>Copy the <strong>Instagram App ID</strong> and <strong>Instagram App Secret</strong> into the
        boxes below and click <strong>Save and continue</strong>. StatTrack will open Instagram's sign-in
        page. Sign in there. You need an Instagram Creator or Business account. A Facebook Page is not required.</p>
        <p class="notice warning">Never send an App Secret in a message. If you already shared yours,
        do not use it: remove that Meta app and create a new one. Use the new App Secret.</p>
        {reason_note}
        """
    elif platform == "youtube":
        reason_note = f"<p class=\"muted\">{esc(reason)}</p>" if reason else ""
        instructions = f"""
        <h2>Connect your YouTube account</h2>
        <p>Do these steps once. Google will show the same bold words on its pages. You do not need to
        understand the technical terms—just follow the steps and match the labels.</p>
        <h3>In Google Cloud Console</h3>
        <ol>
          <li>Open <a href="https://console.cloud.google.com/" target="_blank" rel="noopener noreferrer">
            Google Cloud Console</a>. Sign in with the Google account that owns your YouTube channel.
            At the top, select the project you already made. If you do not have one, click
            <strong>Create project</strong>.</li>
          <li>In the left menu, click <strong>APIs &amp; Services</strong>, then <strong>Library</strong>.
            Search for <strong>YouTube Data API v3</strong>. Click it, then click <strong>Enable</strong>.</li>
          <li>In the left menu, click <strong>Google Auth Platform</strong>, then <strong>Branding</strong>.
            Find <strong>App name</strong> and type <strong>StatTrack</strong>. This is the name Google
            will show you when it asks if you want to allow access.</li>
          <li>Still under <strong>Google Auth Platform</strong>, click <strong>Audience</strong>.
            If asked, choose <strong>External</strong>. Under <strong>Test users</strong>, click
            <strong>Add users</strong> and enter the Google email you use for YouTube. Click
            <strong>Save</strong>.</li>
          <li>Click <strong>Clients</strong>, then <strong>Create client</strong>. For
            <strong>Application type</strong>, choose <strong>Web application</strong>. If there is a
            <strong>Name</strong> box, type <strong>StatTrack local</strong>; this is just a label for you.
            Find <strong>Authorized redirect URIs</strong> and click <strong>Add URI</strong>. Paste this
            address into that box:
            <p><code>{esc(redirect_uri)}</code></p>
            This address is <strong>not</strong> the app name. It only tells Google where to bring you
            back after you click Allow. Click <strong>Create</strong>. Google will show a
            <strong>Client ID</strong> and a <strong>Client secret</strong>. Do not paste the secret
            into a chat or send it to anyone. If you already shared the secret, delete this client and
            create a new one before continuing.</li>
        </ol>
        <h3>Then sign in</h3>
        <p>Copy Google's <strong>Client ID</strong> and <strong>Client secret</strong> into the boxes
        below and click <strong>Save and continue</strong>. StatTrack will open Google's sign-in page.
        Choose the same Google account you added under <strong>Test users</strong>, then click
        <strong>Allow</strong> when Google asks about <strong>StatTrack</strong>. If you have no videos,
        StatTrack will show that YouTube is connected but has no videos yet.</p>
        <p class="muted">StatTrack only reads YouTube video views, likes, and comments. It does not read earnings.</p>
        {reason_note}
        """
    else:
        reason_note = f"<p class=\"muted\">{esc(reason)}</p>" if reason else ""
        instructions = f"""
        <h2>Connect a Facebook Page</h2>
        <p>These steps set up Facebook sign-in once for this copy of StatTrack. They do not connect your
        account yet. StatTrack can read Pages you manage; it cannot show personal-profile post insights.</p>
        <h3>In Meta</h3>
        <ol>
          <li>Open <a href="https://developers.facebook.com/" target="_blank" rel="noopener noreferrer">
            Meta for Developers</a> and sign in with Facebook.</li>
          <li>Click <strong>My Apps → Create App</strong>. Choose <strong>Other</strong>, then
            <strong>Business</strong>. Create a new app for Facebook Pages.</li>
          <li>In the app, add <strong>Facebook Login</strong>. Open its <strong>Settings</strong> page.
            Find <strong>Valid OAuth Redirect URIs</strong> and add this address exactly:
            <p><code>{esc(redirect_uri)}</code></p></li>
          <li>Open the app's <strong>Settings → Basic</strong> page. Copy its <strong>App ID</strong>
            and <strong>App Secret</strong>. Do not paste the secret into a chat or send it to anyone.</li>
        </ol>
        <h3>Then sign in</h3>
        <p>Copy the Facebook <strong>App ID</strong> and <strong>App Secret</strong> into the boxes
        below and click <strong>Save and continue</strong>. StatTrack will open Facebook's sign-in page.
        Facebook will ask you to sign in and approve access to the Pages you manage. Do not enter your
        password in StatTrack.</p>
        <p class="muted">If you share an App Secret by mistake, remove that Meta app and create a new one
        before connecting.</p>
        {reason_note}
        """
    credentials_form = (
        ""
        if platform == "tiktok"
        else _render_credentials_form(platform)
    )
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Set up {esc(label)} · StatTrack</title>
<style>
body{{margin:0;background:#f6f7fb;color:#17243a;font:16px/1.6 "Segoe UI",Arial,sans-serif}}
main{{max-width:760px;margin:7vh auto;padding:24px}}
a{{color:#335cff}}h1{{font-size:32px;letter-spacing:-.04em;margin-bottom:8px}}
.card{{background:white;border:1px solid #e4e9f1;border-radius:16px;padding:24px}}
.muted{{color:#68758a;font-size:14px}}code{{background:#f1f3f8;border-radius:5px;padding:3px 6px;overflow-wrap:anywhere}}
.notice{{padding:12px 14px;border:1px solid #f1dfb8;border-radius:10px;background:#fff7e7;color:#785400}}
.credential-form{{margin-top:24px;padding-top:20px;border-top:1px solid #e4e9f1}}
.credential-form label{{display:grid;gap:6px;margin:14px 0;font-weight:600}}
.credential-form input{{width:100%;padding:11px;border:1px solid #cbd3df;border-radius:8px;font:inherit}}
.credential-form button,.button{{display:inline-block;padding:11px 16px;border:0;border-radius:8px;background:#335cff;color:white;font:600 15px "Segoe UI",Arial,sans-serif;text-decoration:none;cursor:pointer}}
.credential-form button:disabled{{opacity:.7;cursor:wait}}
.notice.success{{background:#eaf8f1;border-color:#c8ecd9;color:#155f45}}
li{{margin:12px 0}}.back{{display:inline-block;margin-bottom:18px;text-decoration:none}}
</style></head>
<body><main><a class="back" href="/">&larr; Back to StatTrack</a>
<div class="card"><div class="muted">StatTrack connection setup</div><h1>{esc(label)}</h1>
{instructions}
{credentials_form}
<p><a class="back" href="/">Return to dashboard</a></p>
</div></main></body></html>"""


def _render_credentials_form(platform: str) -> str:
    labels = {
        "youtube": ("Client ID from Google", "Client secret from Google"),
        "instagram": ("Instagram App ID from Meta", "Instagram App Secret from Meta"),
        "facebook": ("App ID from Meta", "App Secret from Meta"),
    }
    client_id_label, client_secret_label = labels[platform]
    sign_in_label = {
        "youtube": "Sign in with YouTube",
        "instagram": "Sign in with Instagram",
        "facebook": "Sign in with Facebook",
    }[platform]
    return f"""
    <section class="credential-form">
      <h2>Paste the two values here</h2>
      <p>Copy these from the Google or Meta page you just used. StatTrack saves them on this computer,
      then opens {html.escape(sign_in_label.replace("Sign in with ", ""))}'s sign-in page. You do not
      need to open or edit project files.</p>
      <form id="provider-credentials-form" data-platform="{platform}" method="post"
        action="/setup/credentials/{platform}">
        <label for="provider-client-id">{html.escape(client_id_label)}
          <input id="provider-client-id" name="client_id" type="text" autocomplete="off"
            autocapitalize="off" spellcheck="false" maxlength="4096" required>
        </label>
        <label for="provider-client-secret">{html.escape(client_secret_label)}
          <input id="provider-client-secret" name="client_secret" type="password"
            autocomplete="new-password" maxlength="4096" required>
        </label>
        <button type="submit">Save and continue</button>
      </form>
      <p id="credential-status" class="notice" role="status" aria-live="polite" hidden></p>
      <p class="muted">Never send the secret in a message. If you already shared it, make a new one with
      Google or Meta before saving it here. StatTrack will not show the secret again after you save.</p>
    </section>
    <script src="/setup-credentials.js" defer></script>
    """


def render_dashboard(
    app: StatTrackApp,
    posts: list[Post],
    orders: list[Order],
    start_date: str,
    end_date: str,
    selected_platform: str,
    notice: str | None = None,
    alert: str | None = None,
    warning: str | None = None,
    all_orders: list[Order] | None = None,
    example_mode: bool = False,
) -> str:
    esc = html.escape
    selected_platform = selected_platform if selected_platform in DASHBOARD_PLATFORMS else "all"
    posts = [post for post in posts if post.platform in DASHBOARD_PLATFORMS]
    today = datetime.now(timezone.utc).date()
    if start_date == (today - timedelta(days=6)).isoformat() and end_date == today.isoformat():
        range_label = "Last 7 days"
    else:
        range_label = f"{start_date} to {end_date}"
    all_orders = all_orders if all_orders is not None else app.orders_for_dashboard()
    saved_posts = [] if example_mode else app.store.load_posts()
    view_posts = [
        post for post in saved_posts
        if post.platform in DASHBOARD_PLATFORMS
        and (selected_platform == "all" or post.platform == selected_platform)
    ]
    connected_in_view = [
        platform for platform in DASHBOARD_PLATFORMS
        if (selected_platform == "all" or platform == selected_platform)
        and app.oauth.connected(platform)
    ]
    attribution = attribute_orders(posts, all_orders, 48) if SHOW_ETSY_DASHBOARD else {}
    alerts = ""
    for kind, message in (("success", notice), ("error", alert), ("warning", warning)):
        if message:
            alerts += f'<div class="notice {kind}" role="status">{esc(message)}</div>'

    platform_cards = []
    for platform in DASHBOARD_PLATFORMS:
        label = PLATFORM_LABELS[platform]
        connectable, reason = app.oauth.is_connectable(platform)
        connected = app.oauth.connected(platform)
        live_count = sum(post.platform == platform and post.source == "live" for post in saved_posts)
        example_count = sum(post.platform == platform for post in posts) if example_mode else 0
        status = (
            "Example view"
            if example_mode
            else ("Connected for this run" if connected else "Not connected")
        )
        status_class = "demo" if example_mode else ("connected" if connected else "muted")
        if example_mode:
            action = '<span class="example-login-note">Sign-in preview only</span>'
        elif connected:
            action = (
                f'<form method="post" action="/sync/{platform}"><button class="button secondary" type="submit">'
                "Sync now</button></form>"
                f'<form method="post" action="/disconnect/{platform}"><button class="text-button" type="submit">'
                "Disconnect</button></form>"
            )
        elif connectable:
            sign_in_labels = {
                "youtube": "Sign in with YouTube",
                "instagram": "Sign in with Instagram",
                "facebook": "Sign in with Facebook",
                "tiktok": "Sign in with TikTok",
            }
            action = f'<a class="button secondary" href="/connect/{platform}">{sign_in_labels[platform]}</a>'
        else:
            action_labels = {
                "youtube": "Set up YouTube sign-in",
                "instagram": "Set up Instagram sign-in",
                "facebook": "Set up Facebook sign-in",
                "tiktok": "Learn about TikTok login",
            }
            action_label = action_labels[platform]
            action = f'<a class="button secondary" href="/setup/{platform}">{action_label}</a>'
        metric_note = {
            "youtube": "Channel videos and available performance counts.",
            "instagram": "For Instagram professional accounts; insights depend on post type.",
            "facebook": "For Pages you manage, not personal profiles.",
            "tiktok": "Live login needs a hosted app; examples remain available.",
        }[platform]
        if example_mode:
            metric_note = "Connected and logged in"
        elif connected:
            metric_note = {
                "youtube": "Connected and logged in. Channel videos and available performance counts.",
                "instagram": "Connected and logged in. Insights depend on account type and post type.",
                "facebook": "Connected and logged in. Data covers Pages you manage, not personal profiles.",
                "tiktok": "Connected and logged in.",
            }[platform]
        elif platform == "instagram":
            metric_note = (
                "Requires a Meta developer app configured for Instagram Login. Meta controls app eligibility; "
                "if Meta rejects the setup, StatTrack cannot complete sign-in. You authorize with Instagram."
                if connectable
                else "Before sign-in, set up a Meta developer app for Instagram Login. Meta may require additional "
                "eligibility or app settings. You authorize with Instagram, not Facebook."
            )
        elif not connectable and platform != "tiktok":
            metric_note = (
                "A Google Cloud project alone is not enough. Enable YouTube Data API v3 and create an "
                "OAuth client; the setup guide walks you through it."
                if platform == "youtube"
                else "Not set up yet. Complete the one-time app setup; sign-in then opens on the provider's website."
            )
        elif platform == "tiktok" and reason:
            metric_note = "Not available in the local version. TikTok requires a secure hosted login."
        profile_preview = ""
        if example_mode or connected:
            initials = "".join(part[0] for part in label.split()[:2]).upper()
            profile_badge = "EXAMPLE PROFILE" if example_mode else "LIVE CONNECTION"
            badge_class = "example-account" if example_mode else "live-account"
            profile_preview = (
                '<div class="profile-preview">'
                f'<span class="profile-avatar" aria-hidden="true">{esc(initials)}</span>'
                f'<span class="profile-identity"><strong>{esc(label)} account</strong>'
                '<span>Profile details are not included in the current sync.</span>'
                f'<small class="{badge_class}">{profile_badge}</small></span></div>'
            )
        platform_cards.append(
            f'<article class="platform-card"><div class="platform-heading"><div>'
            f'<h3>{esc(label)}</h3><span class="status {status_class}">{esc(status)}</span></div>'
            f'<span class="post-count">{example_count if example_mode else live_count} '
            f'{"example posts" if example_mode else "posts"}</span></div>'
            f'{profile_preview}<p>{esc(metric_note)}</p><div class="platform-actions">{action}</div></article>'
        )

    platform_sections = []
    platform_metrics = (
        ("posts", "Posts"),
        ("views", "Views"),
        ("likes", "Likes"),
        ("comments", "Comments"),
        ("shares", "Shares"),
        ("saves", "Saves"),
        ("reposts", "Reposts"),
        ("reach", "Reach"),
    )
    for platform in DASHBOARD_PLATFORMS:
        platform_posts = [post for post in posts if post.platform == platform]
        if not platform_posts:
            continue
        metric_cards = []
        for metric, label in platform_metrics:
            if metric == "posts":
                value: int | None = len(platform_posts)
            else:
                available = [getattr(post, metric) for post in platform_posts]
                non_null = [amount for amount in available if amount is not None]
                value = sum(non_null) if non_null else None
            metric_cards.append(
                f'<article class="metric-card"><span>{esc(label)}</span>'
                f"<strong>{_number(value)}</strong>"
                f'<small>{esc(PLATFORM_LABELS[platform])} · {_source_label(platform_posts)}</small></article>'
            )
        platform_sections.append(
            f'<article class="platform-metrics"><div class="platform-metrics-heading">'
            f'<h3>{esc(PLATFORM_LABELS[platform])}</h3>'
            f'<span>{len(platform_posts)} posts in this date range</span></div>'
            f'<div class="metric-grid">{"".join(metric_cards)}</div></article>'
        )

    rows = []
    for post in posts:
        order_cells = ""
        if SHOW_ETSY_DASHBOARD:
            order_count, revenue, profit = attribution.get(post.post_id, (0, Decimal("0"), None))
            order_cells = f"<td>{order_count} / {_money(revenue)}</td><td>{_money(profit)}</td>"
        metrics = (
            _number(post.views),
            _number(post.likes),
            _number(post.comments),
            _number(post.shares),
            _number(post.saves),
            _number(post.reposts),
            _number(post.reach),
        )
        rate = f"{post.engagement_rate * 100:.1f}%" if post.engagement_rate is not None else "—"
        rate_formula = esc(post.engagement_formula)
        source = "Sample" if post.source == "demo" else "Live"
        rows.append(
            "<tr>"
            f'<td><div class="post-title">{esc(post.title)}</div><span class="source-tag">{source}</span></td>'
            f"<td>{esc(PLATFORM_LABELS.get(post.platform, post.platform))}</td>"
            f"<td>{esc(post.published_at.astimezone(timezone.utc).strftime('%b %d, %Y'))}</td>"
            f"<td>{metrics[0]}</td><td>{metrics[1]}</td><td>{metrics[2]}</td><td>{metrics[3]}</td>"
            f"<td>{metrics[4]}</td><td>{metrics[5]}</td><td>{metrics[6]}</td>"
            f'<td title="{rate_formula}">{rate}</td>'
            f"{order_cells}</tr>"
        )
    if not rows:
        if example_mode:
            empty_table_message = "No example posts found for this date range."
        elif view_posts:
            empty_table_message = "No posts found in this date range. Try a wider date range or choose All platforms."
        elif connected_in_view == ["youtube"]:
            empty_table_message = (
                "YouTube is connected, but this channel has no published videos yet. "
                "After you publish a video, click Sync now."
            )
        elif connected_in_view:
            empty_table_message = (
                f"{', '.join(PLATFORM_LABELS[platform] for platform in connected_in_view)} is connected, "
                "but no posts were found yet. If you have not published content, this is expected."
            )
        elif selected_platform in DASHBOARD_PLATFORMS:
            empty_table_message = (
                f"No {PLATFORM_LABELS[selected_platform]} posts in this view. Connect that account or "
                "choose All platforms."
            )
        else:
            empty_table_message = "No posts found for this date range. Connect an account or expand the dates."
        table_columns = 13 if SHOW_ETSY_DASHBOARD else 11
        table_body = f'<tr><td colspan="{table_columns}" class="empty">{esc(empty_table_message)}</td></tr>'
    else:
        table_body = "".join(rows)

    if platform_sections:
        stats_content = "".join(platform_sections)
    elif example_mode:
        stats_content = (
            '<div class="empty-state"><h3>No example posts in this date range</h3>'
            '<p>Choose a wider date range to view the synthetic sample records.</p></div>'
        )
    elif connected_in_view and not view_posts:
        if connected_in_view == ["youtube"]:
            empty_title = "YouTube is connected, but this channel has no videos yet"
            empty_copy = (
                "The connection worked. If you have not uploaded a video, there is nothing to show yet. "
                "After you publish one, click Sync now on the YouTube card."
            )
        else:
            connected_names = ", ".join(PLATFORM_LABELS[platform] for platform in connected_in_view)
            empty_title = f"{connected_names} connected, no posts found yet"
            empty_copy = (
                "The connection worked. If you have not published content on these accounts, "
                "there are no post stats to show yet."
            )
        stats_content = (
            f'<div class="empty-state"><h3>{esc(empty_title)}</h3>'
            f'<p>{esc(empty_copy)}</p></div>'
        )
    elif view_posts:
        stats_content = (
            '<div class="empty-state"><h3>No posts in this date range</h3>'
            '<p>Your connected account has posts, but none match the dates you selected. '
            'Try a wider date range or choose All platforms.</p></div>'
        )
    elif selected_platform in DASHBOARD_PLATFORMS:
        stats_content = (
            f'<div class="empty-state"><h3>No {esc(PLATFORM_LABELS[selected_platform])} account connected yet</h3>'
            f'<p>Connect this account or choose All platforms to view posts from other connected accounts.</p>'
            '<a class="button secondary" href="/?platform=all">Show all platforms</a></div>'
        )
    else:
        example_link = '<a class="button secondary" href="/?example=1">View example dashboard</a>'
        stats_content = (
            '<div class="empty-state"><h3>No social accounts connected yet</h3>'
            '<p>Your dashboard is empty until you connect an account. Connect just one to start; '
            'you do not need to connect every account.</p>'
            f"{example_link}</div>"
        )

    example_banner = (
        '<div class="notice warning">Example dashboard · Every number is synthetic and is not connected '
        '<a href="/">Return to your real dashboard</a>.</div>'
        if example_mode
        else ""
    )
    example_action = (
        '<a class="text-link" href="/">Back to my dashboard</a>'
        if example_mode
        else '<a class="text-link" href="/?example=1">See a sample dashboard</a>'
    )
    combined_chart = _render_chart(posts, start_date, end_date)
    etsy_dashboard_section = ""
    table_order_headers = ""
    if SHOW_ETSY_DASHBOARD:
        etsy_summary = _etsy_summary(orders, example_mode)
        order_source = "Example orders" if example_mode else "Your imported Etsy CSV"
        profit_hint = "Profit is estimated as revenue − unit cost × quantity; fees and shipping are excluded."
        etsy_dashboard_section = f"""
  <section class="section"><div class="section-head"><div><h2>Etsy sales data</h2><p>{esc(order_source)} · {esc(profit_hint)}</p></div></div>
    <div class="metric-grid etsy-metrics">{etsy_summary}</div>
    <div class="panel upload-panel" style="margin-top:12px"><p>Upload a CSV in StatTrack's safe template format. Native Etsy export headers may need mapping first. Only order ID, date, quantity, revenue, product ID, and unit cost are retained; buyer details and other columns are dropped.</p>
      <form class="upload-row" action="/orders" method="post" enctype="multipart/form-data">
        <label for="orders-csv">CSV file <input id="orders-csv" name="orders_csv" type="file" accept=".csv,text/csv" required></label>
        <button class="button secondary" type="submit">Import orders</button>
      </form>
      <p class="hint"><a href="/orders-template.csv">Download the CSV template</a>. Profit is an estimate: revenue − (unit cost × quantity); it excludes fees, taxes, shipping, and other expenses.</p>
    </div>
  </section>"""
        table_order_headers = "<th>Orders / revenue</th><th>Profit</th>"

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="theme-color" content="#f6f7fb">
  <title>StatTrack — Creator analytics</title>
  <style>
    :root {{ color-scheme: light; --ink:#17243a; --muted:#68758a; --line:#e4e9f1; --paper:#fff; --canvas:#f6f7fb; --blue:#335cff; --green:#13795b; --amber:#946200; }}
    * {{ box-sizing:border-box; }}
    body {{ margin:0; background:var(--canvas); color:var(--ink); font:15px/1.5 "Segoe UI", Arial, sans-serif; }}
    a {{ color:inherit; }}
    .shell {{ max-width:1420px; margin:auto; padding:24px clamp(16px,3vw,42px) 48px; }}
    header {{ display:flex; justify-content:space-between; align-items:center; gap:20px; margin-bottom:30px; }}
    .brand {{ display:flex; align-items:center; gap:12px; font-size:19px; font-weight:750; letter-spacing:-.03em; }}
    .brand-mark {{ width:36px; height:36px; display:grid; place-items:center; border-radius:12px; background:#e8edff; color:var(--blue); font-weight:900; }}
    .local-label {{ color:var(--muted); font-size:13px; }}
    .hero {{ display:flex; align-items:end; justify-content:space-between; gap:22px; margin-bottom:22px; }}
    h1 {{ font-size:clamp(28px,4vw,40px); line-height:1.1; letter-spacing:-.045em; margin:4px 0 8px; }}
    h2 {{ margin:0; font-size:20px; letter-spacing:-.025em; }}
    h3 {{ margin:0; font-size:17px; }}
    .eyebrow {{ color:var(--blue); text-transform:uppercase; font-weight:700; font-size:11px; letter-spacing:.11em; }}
    .hero p,.section-copy {{ margin:0; color:var(--muted); }}
    .date-label {{ display:inline-flex; gap:8px; border:1px solid var(--line); background:var(--paper); border-radius:999px; padding:8px 13px; color:var(--muted); white-space:nowrap; font-size:13px; }}
    .notice {{ border-radius:10px; padding:12px 15px; margin:0 0 14px; border:1px solid; }}
    .notice.success {{ background:#eaf8f1; color:#155f45; border-color:#c8ecd9; }}
    .notice.warning {{ background:#fff7e7; color:#785400; border-color:#f1dfb8; }}
    .notice.error {{ background:#fff0ee; color:#8d2c20; border-color:#f1cfca; }}
    .section {{ margin-top:30px; }}
    .section-head {{ display:flex; justify-content:space-between; align-items:end; gap:16px; margin-bottom:14px; }}
    .section-head p {{ margin:3px 0 0; color:var(--muted); font-size:13px; }}
    .filters {{ background:var(--paper); border:1px solid var(--line); border-radius:14px; padding:14px; display:flex; gap:10px; align-items:end; flex-wrap:wrap; }}
    label {{ display:grid; gap:5px; color:var(--muted); font-size:12px; font-weight:650; }}
    input,select {{ min-height:40px; border:1px solid #d5dce7; border-radius:8px; background:white; color:var(--ink); padding:7px 10px; font:inherit; }}
    .button {{ min-height:40px; display:inline-flex; justify-content:center; align-items:center; padding:8px 14px; border:0; border-radius:8px; text-decoration:none; font:600 13px "Segoe UI",Arial,sans-serif; cursor:pointer; }}
    .button.primary {{ color:white; background:var(--blue); }}
    .button.secondary {{ color:#2948cc; background:#edf0ff; }}
    .text-button {{ border:0; background:none; color:var(--muted); padding:5px 0; font:600 12px "Segoe UI",Arial,sans-serif; cursor:pointer; }}
    .metric-grid {{ display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:10px; }}
    .etsy-metrics {{ grid-template-columns:repeat(3,minmax(0,1fr)); }}
    .metric-card {{ min-height:92px; padding:13px 14px; background:var(--paper); border:1px solid var(--line); border-radius:13px; }}
    .metric-card span {{ display:block; color:var(--muted); font-size:12px; }}
    .metric-card strong {{ display:block; font-size:23px; letter-spacing:-.035em; margin:4px 0 1px; }}
    .metric-card small {{ color:var(--muted); font-size:11px; }}
    .platform-metrics {{ margin:0 0 16px; }}
    .platform-metrics-heading {{ display:flex; align-items:baseline; gap:10px; margin-bottom:9px; }}
    .platform-metrics-heading span {{ color:var(--muted); font-size:12px; }}
    .empty-state {{ padding:28px; text-align:center; background:var(--paper); border:1px solid var(--line); border-radius:14px; }}
    .empty-state h3 {{ font-size:19px; }}
    .empty-state p {{ color:var(--muted); margin:7px auto 16px; max-width:540px; }}
    .text-link {{ color:var(--blue); font-size:13px; font-weight:650; text-decoration:none; }}
    .platform-grid {{ display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:12px; }}
    .platform-card,.panel {{ background:var(--paper); border:1px solid var(--line); border-radius:14px; }}
    .platform-card {{ padding:15px; display:flex; min-height:187px; flex-direction:column; }}
    .platform-heading {{ display:flex; align-items:start; justify-content:space-between; gap:8px; }}
    .status {{ display:inline-block; margin-top:5px; font-size:11px; }}
    .status.connected {{ color:var(--green); }} .status.demo {{ color:var(--amber); }} .status.muted {{ color:var(--muted); }}
    .post-count {{ color:var(--muted); font-size:11px; white-space:nowrap; }}
    .profile-preview {{ display:flex; align-items:center; gap:9px; margin-top:12px; padding:9px; border:1px solid var(--line); border-radius:10px; background:#fafbff; }}
    .profile-avatar {{ width:36px; height:36px; display:grid; place-items:center; flex:0 0 auto; border-radius:50%; background:#e8edff; color:var(--blue); font-size:12px; font-weight:750; }}
    .profile-identity {{ display:grid; flex:1 1 0; min-width:0; line-height:1.35; }}
    .profile-identity strong {{ overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-size:12px; }}
    .profile-identity>span {{ overflow:hidden; text-overflow:ellipsis; white-space:nowrap; color:var(--muted); font-size:11px; }}
    .profile-identity small {{ color:var(--amber); font-size:9px; font-weight:750; letter-spacing:.06em; }}
    .profile-identity small.live-account {{ color:var(--green); }}
    .example-login-note {{ color:var(--muted); font-size:11px; }}
    .platform-card p {{ color:var(--muted); font-size:12px; margin:12px 0; }}
    .platform-actions {{ display:flex; gap:12px; align-items:center; margin-top:auto; }}
    .platform-actions form {{ margin:0; }}
    .chart-panel {{ padding:16px 18px; }}
    .chart-note {{ color:var(--muted); font-size:12px; margin:3px 0 12px; }}
    .chart {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(60px,1fr)); gap:10px; align-items:end; min-height:150px; }}
    .bar-group {{ min-width:0; display:grid; grid-template-rows:16px 100px 18px; gap:5px; text-align:center; color:var(--muted); font-size:11px; }}
    .bar-value {{ white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }}
    .bar-track {{ height:100px; display:flex; align-items:end; justify-content:center; border-bottom:1px solid var(--line); }}
    .bar {{ width:min(38px,70%); min-height:3px; border-radius:6px 6px 0 0; background:linear-gradient(180deg,#7088ff,#385cff); }}
    .panel {{ overflow:hidden; }}
    .table-wrap {{ overflow-x:auto; }}
    table {{ border-collapse:collapse; width:100%; min-width:1170px; font-size:12px; }}
    th {{ padding:11px 9px; background:#f9faff; color:var(--muted); text-align:left; font-size:10px; text-transform:uppercase; letter-spacing:.055em; white-space:nowrap; }}
    td {{ padding:12px 9px; border-top:1px solid var(--line); white-space:nowrap; }}
    .post-title {{ max-width:245px; white-space:normal; font-size:12px; font-weight:650; }}
    .source-tag {{ display:inline-block; margin-top:3px; color:var(--muted); font-size:10px; }}
    .empty {{ text-align:center; color:var(--muted); padding:26px; }}
    .split {{ display:grid; grid-template-columns:1.05fr .95fr; gap:14px; align-items:start; }}
    .upload-panel {{ padding:17px; }}
    .upload-panel p {{ color:var(--muted); font-size:13px; }}
    .upload-row {{ display:flex; gap:10px; align-items:end; flex-wrap:wrap; }}
    .upload-row input[type=file] {{ max-width:100%; font-size:12px; }}
    .hint {{ color:var(--muted); font-size:11px; margin:10px 0 0; }}
    .footer {{ margin-top:32px; border-top:1px solid var(--line); padding-top:16px; color:var(--muted); font-size:12px; }}
    @media(max-width:950px) {{ .platform-grid {{ grid-template-columns:repeat(2,minmax(0,1fr)); }} .split {{ grid-template-columns:1fr; }} }}
    @media(max-width:650px) {{ .shell {{ padding:18px 14px 36px; }} header,.hero {{ align-items:flex-start; flex-direction:column; }} .metric-grid {{ grid-template-columns:repeat(2,minmax(0,1fr)); }} .platform-grid {{ grid-template-columns:1fr; }} .filters>* {{ flex:1 1 130px; }} .filters button {{ flex:1 1 100%; }} }}
  </style>
</head>
<body>
<main class="shell">
  <header><div class="brand"><span class="brand-mark" aria-hidden="true">S</span> StatTrack</div>
    <span class="local-label">Private local prototype · tokens stay in memory</span></header>
  {alerts}
  {example_banner}
  <section class="hero"><div><div class="eyebrow">Creator analytics</div><h1>Your content, in one view.</h1>
    <p>Review post performance across your accounts. Connect only the platforms you use.</p></div>
    <div><span class="date-label">{esc(range_label)}</span><div style="margin-top:8px">{example_action}</div></div></section>
  <section class="section" aria-labelledby="filters-title"><div class="section-head"><div><h2 id="filters-title">Date range and platform</h2>
    <p>Starts on the last 7 calendar days. Change either date any time.</p></div></div>
    <form class="filters" method="get" action="/">
      <label>From <input type="date" name="from" value="{esc(start_date)}" required></label>
      <label>To <input type="date" name="to" value="{esc(end_date)}" required></label>
      <label>Platform <select name="platform"><option value="all"{_selected(selected_platform, 'all')}>All platforms</option>
        {_platform_options(selected_platform)}</select></label>
      {"<input type='hidden' name='example' value='1'>" if example_mode else ""}
      <button class="button primary" type="submit">Update view</button>
    </form>
  </section>
  <section class="section"><div class="section-head"><div><h2>Connect your accounts</h2>
    <p>Choose a platform below to sign in. The login opens on that platform's website; StatTrack never asks for your social password.
      If a button says "Set up", complete that provider's one-time setup for this copy of StatTrack first.</p></div></div>
    <div class="platform-grid">{''.join(platform_cards)}</div>
    <p class="hint">Provider app setup is needed once for this copy of StatTrack. Afterward, sign in to your own social account.</p>
  </section>
  <section class="section"><div class="section-head"><div><h2>Platform metrics</h2>
    <p>Each set of totals is labeled by source. A dash means the platform did not provide that metric.</p></div></div>
    {stats_content}
  </section>
  {etsy_dashboard_section}
  <section class="section">
    <div class="section-head"><div><h2>What to know</h2><p>Clear limits, no hidden estimates.</p></div></div>
    <div class="panel upload-panel"><p><strong>Optional accounts:</strong> You can use one platform by itself. Unavailable fields stay blank instead of being shown as zero.</p>
      <p><strong>Read-only:</strong> StatTrack has no post publishing or messaging features.</p>
      <p><strong>Privacy:</strong> OAuth access tokens exist only in this app process and are discarded when it stops. SQLite stores normalized metrics and allowlisted order fields, not account tokens or buyer details.</p>
      <p><strong>Revenue:</strong> YouTube monetization is not loaded by this prototype yet.</p>
    </div>
  </section>
  <section class="section"><div class="section-head"><div><h2>Combined post views</h2>
    <p>All platform views together by post publish date. Individual platform totals are shown above.</p></div></div>
    <div class="panel chart-panel"><div class="chart-note">Combined across: {esc(", ".join(PLATFORM_LABELS[platform] for platform in sorted({post.platform for post in posts})) or "no connected platforms")}. Counts may be lifetime post views, not views received on that date.</div>{combined_chart}</div>
  </section>
  <section class="section"><div class="section-head"><div><h2>Post performance</h2>
    <p>Each row names its platform. Unsupported metrics are left blank rather than estimated.</p></div></div>
    <div class="panel table-wrap"><table><thead><tr><th>Post</th><th>Platform</th><th>Published</th><th>Views</th>
      <th>Likes</th><th>Comments</th><th>Shares</th><th>Saves</th><th>Reposts</th><th>Reach</th><th>Engagement</th>
      {table_order_headers}</tr></thead><tbody>{table_body}</tbody></table></div>
  </section>
  <footer class="footer">StatTrack {APP_VERSION} · Local-only prototype · {"Example numbers are synthetic and not real account data." if example_mode else "No sample account metrics are mixed into this dashboard."}</footer>
</main>
</body>
</html>"""


def _render_chart(posts: list[Post], start_date: str, end_date: str) -> str:
    if not any(post.views is not None for post in posts):
        return '<p class="empty">View data will appear here after a connected account provides it.</p>'
    start = date.fromisoformat(start_date)
    end = date.fromisoformat(end_date)
    if (end - start).days > 30:
        start = end - timedelta(days=30)
    totals: dict[date, int] = {}
    for post in posts:
        day = _date_utc(post.published_at)
        if post.views is not None:
            totals[day] = totals.get(day, 0) + post.views
    span = (end - start).days
    dates = [start + timedelta(days=index) for index in range(span + 1)]
    if len(dates) > 31:
        dates = dates[-31:]
    maximum = max((totals.get(day, 0) for day in dates), default=0)
    bars = []
    for day in dates:
        amount = totals.get(day, 0)
        height = max(3, round(amount / maximum * 100)) if maximum else 3
        bars.append(
            f'<div class="bar-group"><span class="bar-value">{_number(amount)}</span>'
            f'<div class="bar-track"><div class="bar" style="height:{height}px" title="{amount:,} views"></div></div>'
            f'<span>{day.strftime("%b %d")}</span></div>'
        )
    if not bars:
        return '<p class="empty">No dates in this range.</p>'
    return '<div class="chart" role="img" aria-label="Post views grouped by publish date">' + "".join(bars) + "</div>"


def _etsy_summary(orders: list[Order], example_mode: bool = False) -> str:
    if not orders:
        return '<p class="empty">No Etsy orders for this date range.</p>'
    revenue = sum((order.revenue for order in orders), Decimal("0"))
    profits = [order.profit for order in orders]
    profit = (
        sum((value for value in profits if value is not None), Decimal("0"))
        if all(value is not None for value in profits)
        else None
    )
    values = (("Orders", str(len(orders))), ("Revenue", _money(revenue)), ("Est. profit", _money(profit)))
    return "".join(
        f'<article class="metric-card"><span>{label}</span><strong>{value}</strong>'
        f'<small>{"Example only" if example_mode else "From Etsy CSV"}</small></article>'
        for label, value in values
    )


def _source_label(posts: list[Post]) -> str:
    return "Example only" if all(post.source == "demo" for post in posts) else "Connected account data"


def _query_value(query: dict[str, list[str]], key: str) -> str | None:
    values = query.get(key)
    return values[0] if values else None


def _date_utc(value: datetime) -> date:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).date()


def _number(value: object) -> str:
    return "—" if value is None else f"{int(value):,}"


def _money(value: object) -> str:
    return "—" if value is None else f"${value:,.2f}"


def _selected(current: str, value: str) -> str:
    return " selected" if current == value else ""


def _platform_options(selected: str) -> str:
    return "".join(
        f'<option value="{platform}"{_selected(selected, platform)}>'
        f'{html.escape(PLATFORM_LABELS[platform])}</option>'
        for platform in DASHBOARD_PLATFORMS
    )

