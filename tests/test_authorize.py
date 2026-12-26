import base64
import hashlib
import json
import threading
from http.server import HTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from shaking_poster.authorize import CALLBACK, SCOPES, Authorization, main
from shaking_poster.x_api import XClient


def response(body):
    result = requests.Response()
    result.status_code = 200
    result._content = json.dumps(body).encode("utf-8")
    return result


@pytest.mark.parametrize("secret", ["secret", ""])
def test_authorization_callback_exchanges_pkce_and_saves_tokens(
    tmp_path, monkeypatch, secret, capsys
):
    output = tmp_path / "x_tokens.json"
    authorization = Authorization("client", secret, output)
    query = parse_qs(urlsplit(authorization.url()).query)
    assert query["redirect_uri"] == [CALLBACK]
    assert query["scope"] == [SCOPES]
    assert query["code_challenge_method"] == ["S256"]
    expected = (
        base64.urlsafe_b64encode(hashlib.sha256(authorization.verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    assert query["code_challenge"] == [expected]
    exchanges = []

    def exchange(url, **kwargs):
        exchanges.append(kwargs)
        assert url == "https://api.x.com/2/oauth2/token"
        assert kwargs["data"]["code_verifier"] == authorization.verifier
        assert kwargs["data"]["code"] == "authorization-code"
        assert kwargs["data"]["redirect_uri"] == CALLBACK
        assert kwargs["data"]["grant_type"] == "authorization_code"
        if secret:
            assert kwargs["auth"] == ("client", secret)
        else:
            assert kwargs["auth"] is None
            assert kwargs["data"]["client_id"] == "client"
        return response(
            {
                "access_token": "user-access",
                "refresh_token": "user-refresh",
                "token_type": "bearer",
                "expires_in": 7200,
                "scope": SCOPES,
            }
        )

    monkeypatch.setattr("shaking_poster.authorize.requests.post", exchange)
    server = HTTPServer(("127.0.0.1", 0), authorization.handler())
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/callback"
        assert (
            requests.get(url, params={"state": "wrong", "code": "bad"}, timeout=5).status_code
            == 400
        )
        assert not exchanges
        assert not authorization.done
        result = requests.get(
            url, params={"state": authorization.state, "code": "authorization-code"}, timeout=5
        )
        assert result.status_code == 200
        assert authorization.done and authorization.error is None
        assert "user-access" not in result.text
        assert "user-refresh" not in result.text
        client = XClient("client", secret, "", "", output)
        assert client.tokens["access_token"] == "user-access"
        assert client.tokens["refresh_token"] == "user-refresh"
        assert (
            requests.get(
                url, params={"state": authorization.state, "code": "authorization-code"}, timeout=5
            ).status_code
            == 409
        )
        assert len(exchanges) == 1
        captured = capsys.readouterr()
        assert "authorization-code" not in captured.err + captured.out
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.mark.parametrize(
    "params",
    [
        {"error": "access_denied"},
        {"code": "code"},
    ],
)
def test_denied_or_invalid_tokens_do_not_create_token_file(tmp_path, monkeypatch, params):
    output = tmp_path / "x_tokens.json"
    authorization = Authorization("client", "secret", output)
    monkeypatch.setattr(
        "shaking_poster.authorize.requests.post",
        lambda *args, **kwargs: response(
            {
                "access_token": "access",
                "token_type": "bearer",
                "expires_in": 7200,
            }
        ),
    )
    server = HTTPServer(("127.0.0.1", 0), authorization.handler())
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        result = requests.get(
            f"http://127.0.0.1:{server.server_port}/callback",
            params={**params, "state": authorization.state},
            timeout=5,
        )
        assert result.status_code in (400, 500)
        assert authorization.done and authorization.error
        assert not output.exists()
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_helper_requires_explicit_replace_before_reading_credentials(tmp_path, monkeypatch):
    path = tmp_path / "x_tokens.json"
    path.write_text("existing tokens", encoding="utf-8")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr("sys.argv", ["authorize"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    assert path.read_text(encoding="utf-8") == "existing tokens"
