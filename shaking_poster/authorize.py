import argparse
import base64
import getpass
import hashlib
import os
import secrets
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import requests

from .x_api import oauth_tokens, save_tokens

CALLBACK = "http://127.0.0.1:8787/callback"
SCOPES = "tweet.read tweet.write users.read media offline.access"


class Authorization:
    def __init__(self, client_id: str, client_secret: str, output: str | Path) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.output = Path(output)
        self.state = secrets.token_urlsafe(32)
        self.verifier = secrets.token_urlsafe(64)
        self.done = False
        self.error: str | None = None

    def url(self) -> str:
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        return "https://x.com/i/oauth2/authorize?" + urlencode(
            {
                "response_type": "code",
                "client_id": self.client_id,
                "redirect_uri": CALLBACK,
                "scope": SCOPES,
                "state": self.state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )

    def exchange(self, code: str) -> None:
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CALLBACK,
            "code_verifier": self.verifier,
        }
        auth = None
        if self.client_secret:
            auth = (quote(self.client_id, safe=""), quote(self.client_secret, safe=""))
        else:
            data["client_id"] = self.client_id
        response = requests.post(
            "https://api.x.com/2/oauth2/token",
            data=data,
            auth=auth,
            timeout=20,
            allow_redirects=False,
        )
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("X token endpoint returned an unexpected status")
        save_tokens(self.output, oauth_tokens(response.json(), self.client_id))

    def handler(self) -> type[BaseHTTPRequestHandler]:
        authorization = self

        class Handler(BaseHTTPRequestHandler):
            def setup(self) -> None:
                super().setup()
                self.connection.settimeout(10)

            def respond(self, status: int, message: str) -> None:
                body = message.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                path = urlsplit(self.path)
                if path.path != "/callback":
                    self.respond(404, "Unknown endpoint")
                    return
                params = parse_qs(path.query, keep_blank_values=True)
                state = params.get("state", [])
                if len(state) != 1 or not secrets.compare_digest(
                    state[0].encode(), authorization.state.encode()
                ):
                    self.respond(
                        400,
                        "Invalid authorization state. Use the authorization link from your terminal.",
                    )
                    return
                if authorization.done:
                    self.respond(409, "Authorization has already finished.")
                    return
                if "error" in params:
                    authorization.error = (
                        "Authorization was denied by X. Run the helper again to retry."
                    )
                    authorization.done = True
                    self.respond(400, authorization.error)
                    return
                code = params.get("code", [])
                if len(code) != 1 or not code[0]:
                    self.respond(400, "Missing or invalid authorization code.")
                    return
                try:
                    authorization.exchange(code[0])
                except (requests.RequestException, ValueError, OSError) as exc:
                    authorization.error = (
                        f"Could not exchange or save X tokens: {exc}. Run the helper again."
                    )
                    authorization.done = True
                    self.respond(500, authorization.error)
                    return
                authorization.done = True
                self.respond(
                    200, "X authorization complete. Tokens saved privately. You can close this tab."
                )

            def log_message(self, format: str, *args: Any) -> None:
                # Callback URLs contain a short-lived authorization code.
                pass

        return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description="Authorize an X account once using OAuth 2.0 PKCE")
    # The all-interface option is only for Docker's loopback-only port mapping.
    parser.add_argument(
        "--listen-host",
        choices=("127.0.0.1", "0.0.0.0"),  # nosec B104
        default="127.0.0.1",
        help="Use 0.0.0.0 only inside Docker with a loopback-only published port",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Print the authorization URL without opening a browser",
    )
    parser.add_argument(
        "--public-client",
        action="store_true",
        help="Use a registered public client without a client secret",
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help="Replace an existing token file; stop the receiver first",
    )
    args = parser.parse_args()
    output = Path(os.getenv("DATA_DIR", "data")) / "x_tokens.json"
    if output.exists() and not args.replace:
        parser.error(
            "Token file already exists. Stop the receiver and use --replace to reauthorize."
        )
    client_id = os.getenv("X_CLIENT_ID") or input("X OAuth 2.0 Client ID: ").strip()
    secret = (
        ""
        if args.public_client
        else os.getenv("X_CLIENT_SECRET") or getpass.getpass("X OAuth 2.0 Client Secret: ")
    )
    if not client_id or (not args.public_client and not secret):
        parser.error("Client ID and confidential-client secret must not be empty")
    authorization = Authorization(client_id, secret, output)
    with HTTPServer((args.listen_host, 8787), authorization.handler()) as server:
        server.timeout = 1
        url = authorization.url()
        print("Authorize the X account that should publish the earthquakes.")
        print("Open this URL in a browser on the same computer as the helper (or Docker host):")
        print(url, flush=True)
        if not args.no_browser and not webbrowser.open(url):
            print(
                "Browser could not be opened automatically; open the URL above manually.",
                flush=True,
            )
        deadline = time.monotonic() + 600
        while not authorization.done and time.monotonic() < deadline:
            server.handle_request()
    if not authorization.done:
        parser.exit(1, "Authorization timed out after 10 minutes. Run the helper again.\n")
    if authorization.error:
        parser.exit(1, authorization.error + "\n")
    print(f"Tokens saved to {output}. No posts were created.")


if __name__ == "__main__":
    main()
