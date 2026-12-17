"""Built-in OAuth 2.1 authorization server on the MCP entry.

Covers the full Gemini-Apps-style flow against a REAL Gateway + upstream:
discovery metadata, DCR, consent page gated by the pairing code, PKCE
authorization-code exchange, refresh (same-token), client_credentials,
instant revocation, and backward compatibility of the static api_key.
"""
import base64
import hashlib
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import oauth as oauth_mod  # noqa: E402
from app.gateway import Gateway  # noqa: E402
from app import probe as probe_mod  # noqa: E402

API_KEY = "proj-key-abcdef123456"
PAIRING = "AB12-CD34"
REDIRECT = "https://oauth-redirect.googleusercontent.com/r/gemini-test"


def _b64url_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


class EchoHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        self.rfile.read(n)
        data = json.dumps({"echo": self.path, "jsonrpc": "2.0", "id": 1,
                           "result": {"serverInfo": {"name": "up"}}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST

    def log_message(self, *a):
        pass


def _http(method: str, url: str, body: bytes | None = None,
          headers: dict | None = None):
    """Returns (status, headers, body_bytes). Follows nothing."""
    req = urllib.request.Request(url, data=body, method=method,
                                 headers=headers or {})
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=5) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, hs, newurl):
        return None


def _form(d: dict) -> bytes:
    return urllib.parse.urlencode(d).encode()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Real Gateway (MCP entry) + echo upstream + fresh OAuth state."""
    import app.gateway as gwmod
    monkeypatch.setattr(gwmod, "DB_PATH", tmp_path / "access.db")

    up = ThreadingHTTPServer(("127.0.0.1", 0), EchoHandler)
    threading.Thread(target=up.serve_forever, daemon=True).start()

    state = oauth_mod.OAuthState("projx", API_KEY)
    state.load_config({"pairing_code": PAIRING, "clients": [
        {"client_id": "manual-agent-1", "client_secret": "s3cret-manual",
         "name": "脚本 agent", "kind": "manual"}]})

    gw = Gateway(listen_port=0, target_port=up.server_address[1],
                 project="projx", api_key=API_KEY, oauth_state=state)
    # Gateway binds inside a thread with port 0 -- rebind deterministically:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        free = s.getsockname()[1]
    gw.listen_port = free
    assert gw.start(), gw.error
    base = f"http://127.0.0.1:{free}"

    yield {"gw": gw, "state": state, "base": base, "up": up}

    gw.stop()
    up.shutdown()


class TestDiscovery:
    def test_authorization_server_metadata(self, env):
        st, hs, body = _http("GET", f"{env['base']}/.well-known/oauth-authorization-server")
        assert st == 200
        meta = json.loads(body)
        for k in ("issuer", "authorization_endpoint", "token_endpoint",
                  "registration_endpoint", "response_types_supported",
                  "code_challenge_methods_supported"):
            assert k in meta, k
        assert meta["response_types_supported"] == ["code"]
        assert meta["code_challenge_methods_supported"] == ["S256"]
        assert meta["issuer"] == env["base"]

    def test_protected_resource_metadata(self, env):
        st, _, body = _http("GET", f"{env['base']}/.well-known/oauth-protected-resource")
        assert st == 200
        meta = json.loads(body)
        assert meta["resource"] == env["base"]
        assert env["base"] in meta["authorization_servers"]

    def test_401_carries_resource_metadata_pointer(self, env):
        st, hs, _ = _http("POST", f"{env['base']}/mcp", b"{}",
                          {"Content-Type": "application/json"})
        assert st == 401
        www = hs.get("WWW-Authenticate") or hs.get("www-authenticate") or ""
        assert "resource_metadata=" in www
        assert "/.well-known/oauth-protected-resource" in www


class TestBackwardCompat:
    """旧功能不受影响:静态 api_key 三种用法照旧。"""

    def test_api_key_bearer_still_works(self, env):
        st, _, _ = _http("POST", f"{env['base']}/mcp", b"{}",
                         {"Content-Type": "application/json",
                          "Authorization": f"Bearer {API_KEY}"})
        assert st == 200

    def test_api_key_xheader_still_works(self, env):
        st, _, _ = _http("POST", f"{env['base']}/mcp", b"{}",
                         {"Content-Type": "application/json",
                          "X-API-Key": API_KEY})
        assert st == 200

    def test_wrong_secret_still_401(self, env):
        st, _, _ = _http("POST", f"{env['base']}/mcp", b"{}",
                         {"Content-Type": "application/json",
                          "Authorization": "Bearer nope"})
        assert st == 401


class TestDCR:
    def test_dynamic_registration_mints_client(self, env):
        st, _, body = _http(
            "POST", f"{env['base']}/register",
            json.dumps({"client_name": "Gemini Apps",
                        "redirect_uris": [REDIRECT]}).encode(),
            {"Content-Type": "application/json"})
        assert st == 201
        resp = json.loads(body)
        assert resp["client_id"] and resp["client_secret"]
        assert resp["redirect_uris"] == [REDIRECT]
        # visible in the state (and thus in the settings UI listing)
        assert resp["client_id"] in env["state"].clients


class TestAuthorizeFlow:
    def _dcr(self, env):
        st, _, body = _http(
            "POST", f"{env['base']}/register",
            json.dumps({"client_name": "Gemini", "redirect_uris": [REDIRECT]}).encode(),
            {"Content-Type": "application/json"})
        return json.loads(body)

    def _consent_submit(self, env, params, pairing):
        st, hs, body = _http(
            "POST", f"{env['base']}/authorize",
            _form({**params, "pairing": pairing}),
            {"Content-Type": "application/x-www-form-urlencoded",
             "Host": "public.example.com"})
        return st, hs, body

    def test_consent_page_shown_and_pairing_required(self, env):
        client = self._dcr(env)
        q = urllib.parse.urlencode({
            "response_type": "code", "client_id": client["client_id"],
            "redirect_uri": REDIRECT, "state": "st-123",
            "scope": "mcp", "code_challenge": _b64url_challenge("v" * 50),
            "code_challenge_method": "S256"})
        st, _, body = _http("GET", f"{env['base']}/authorize?{q}")
        assert st == 200
        assert "配对码" in body.decode()
        # wrong pairing -> error page, NO code redirect
        st2, hs2, body2 = _http(
            "POST", f"{env['base']}/authorize",
            _form(dict(urllib.parse.parse_qsl(q, keep_blank_values=True))
                  | {"pairing": "wrong"}),
            {"Content-Type": "application/x-www-form-urlencoded"})
        assert st2 == 200 and "配对码不正确" in body2.decode()
        assert "Location" not in {k.title() for k in hs2}

    def test_full_authorization_code_pkce_exchange(self, env):
        client = self._dcr(env)
        verifier = "a" * 64
        params = {
            "response_type": "code", "client_id": client["client_id"],
            "redirect_uri": REDIRECT, "state": "st-xyz", "scope": "mcp",
            "code_challenge": _b64url_challenge(verifier),
            "code_challenge_method": "S256"}
        st, hs, _ = self._consent_submit(env, params, PAIRING)
        assert st == 302, "pairing accepted should redirect"
        loc = hs.get("Location") or hs.get("location")
        assert loc.startswith(REDIRECT)
        frag = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(loc).query))
        assert frag["state"] == "st-xyz"
        code = frag["code"]

        # exchange with the WRONG verifier must fail
        st, _, body = _http(
            "POST", f"{env['base']}/token",
            _form({"grant_type": "authorization_code", "code": code,
                   "code_verifier": "b" * 64, "client_id": client["client_id"],
                   "client_secret": client["client_secret"],
                   "redirect_uri": REDIRECT}),
            {"Content-Type": "application/x-www-form-urlencoded"})
        assert st == 400 and json.loads(body)["error"] == "invalid_grant"

        # NOTE: the wrong attempt already consumed the code (single use);
        # run a fresh flow for the happy path
        st, hs, _ = self._consent_submit(env, params, PAIRING)
        loc = hs.get("Location") or hs.get("location")
        code = dict(urllib.parse.parse_qsl(
            urllib.parse.urlsplit(loc).query))["code"]

        st, _, body = _http(
            "POST", f"{env['base']}/token",
            _form({"grant_type": "authorization_code", "code": code,
                   "code_verifier": verifier, "client_id": client["client_id"],
                   "client_secret": client["client_secret"],
                   "redirect_uri": REDIRECT}),
            {"Content-Type": "application/x-www-form-urlencoded"})
        assert st == 200, body
        tok = json.loads(body)
        assert tok["token_type"] == "Bearer" and tok["refresh_token"]
        access, refresh = tok["access_token"], tok["refresh_token"]

        # access token works on the MCP entry
        st, _, _ = _http("POST", f"{env['base']}/mcp", b"{}",
                         {"Content-Type": "application/json",
                          "Authorization": f"Bearer {access}"})
        assert st == 200

        # refresh grant returns the SAME refresh token (Google requirement)
        st, _, body = _http(
            "POST", f"{env['base']}/token",
            _form({"grant_type": "refresh_token", "refresh_token": refresh,
                   "client_id": client["client_id"],
                   "client_secret": client["client_secret"]}),
            {"Content-Type": "application/x-www-form-urlencoded"})
        assert st == 200
        tok2 = json.loads(body)
        assert tok2["refresh_token"] == refresh
        assert tok2["access_token"] != access  # fresh access token also works
        st, _, _ = _http("POST", f"{env['base']}/mcp", b"{}",
                         {"Content-Type": "application/json",
                          "Authorization": f"Bearer {tok2['access_token']}"})
        assert st == 200

    def test_auth_code_single_use(self, env):
        client = self._dcr(env)
        verifier = "c" * 64
        params = {"response_type": "code", "client_id": client["client_id"],
                  "redirect_uri": REDIRECT, "state": "s",
                  "code_challenge": _b64url_challenge(verifier),
                  "code_challenge_method": "S256"}
        st, hs, _ = self._consent_submit(env, params, PAIRING)
        loc = hs.get("Location") or hs.get("location")
        code = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(loc).query))["code"]
        form = {"grant_type": "authorization_code", "code": code,
                "code_verifier": verifier, "client_id": client["client_id"],
                "client_secret": client["client_secret"],
                "redirect_uri": REDIRECT}
        st1, _, _ = _http("POST", f"{env['base']}/token", _form(form),
                          {"Content-Type": "application/x-www-form-urlencoded"})
        st2, _, _ = _http("POST", f"{env['base']}/token", _form(form),
                          {"Content-Type": "application/x-www-form-urlencoded"})
        assert st1 == 200 and st2 == 400

    def test_browser_consent_hidden_q_field(self, env):
        """Exact-browser flow: GET the consent page, then POST ONLY the hidden
        q field + pairing (the form action URL carries no query)."""
        client = self._dcr(env)
        verifier = "d" * 64
        q = urllib.parse.urlencode({
            "response_type": "code", "client_id": client["client_id"],
            "redirect_uri": REDIRECT, "state": "browser-st",
            "scope": "mcp", "code_challenge": _b64url_challenge(verifier),
            "code_challenge_method": "S256"})
        st, _, body = _http("GET", f"{env['base']}/authorize?{q}",
                            headers={"Host": "public.example.com"})
        html = body.decode()
        m = urllib.parse.parse_qs  # noqa: F841
        import re as _re
        hidden = _re.search(r'name="q" value="([^"]*)"', html)
        assert hidden, "consent page must carry the hidden q field"
        q_val = html_unescape = hidden.group(1).replace("&amp;", "&")

        # exactly what a browser sends: action URL without query
        st, hs, body = _http(
            "POST", f"{env['base']}/authorize",
            _form({"q": q_val, "pairing": PAIRING.lower()}),  # lowercase OK now
            {"Content-Type": "application/x-www-form-urlencoded",
             "Host": "public.example.com"})
        assert st == 302, f"browser-path consent failed: {body[:200]}"
        loc = hs.get("Location") or hs.get("location")
        frag = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(loc).query))
        assert frag["state"] == "browser-st"
        code = frag["code"]

        st, _, body = _http(
            "POST", f"{env['base']}/token",
            _form({"grant_type": "authorization_code", "code": code,
                   "code_verifier": verifier, "client_id": client["client_id"],
                   "client_secret": client["client_secret"],
                   "redirect_uri": REDIRECT}),
            {"Content-Type": "application/x-www-form-urlencoded"})
        assert st == 200, body

    def test_browser_path_wrong_pairing_shows_error_page(self, env):
        client = self._dcr(env)
        q = urllib.parse.urlencode({
            "response_type": "code", "client_id": client["client_id"],
            "redirect_uri": REDIRECT, "state": "s2",
            "scope": "mcp", "code_challenge": _b64url_challenge("v" * 50),
            "code_challenge_method": "S256"})
        st, _, body = _http("GET", f"{env['base']}/authorize?{q}")
        import re as _re
        q_val = _re.search(r'name="q" value="([^"]*)"',
                           body.decode()).group(1).replace("&amp;", "&")
        st, _, body = _http(
            "POST", f"{env['base']}/authorize",
            _form({"q": q_val, "pairing": "0000-0000"}),
            {"Content-Type": "application/x-www-form-urlencoded"})
        assert st == 200
        text = body.decode()
        assert "配对码不正确" in text
        assert 'name="q" value="' in text  # page still carries q for retry

    def test_wrong_client_secret_rejected(self, env):
        client = self._dcr(env)
        st, _, body = _http(
            "POST", f"{env['base']}/token",
            _form({"grant_type": "client_credentials",
                   "client_id": client["client_id"],
                   "client_secret": "bad"}))
        assert st == 401 and json.loads(body)["error"] == "invalid_client"


class TestClientCredentials:
    def test_manual_client_machine_flow(self, env):
        st, _, body = _http(
            "POST", f"{env['base']}/token",
            _form({"grant_type": "client_credentials",
                   "client_id": "manual-agent-1",
                   "client_secret": "s3cret-manual", "scope": "mcp"}))
        assert st == 200, body
        tok = json.loads(body)["access_token"]
        st, _, _ = _http("POST", f"{env['base']}/mcp", b"{}",
                         {"Content-Type": "application/json",
                          "Authorization": f"Bearer {tok}"})
        assert st == 200


class TestRevocation:
    def test_removed_client_tokens_die_instantly(self, env):
        st, _, body = _http(
            "POST", f"{env['base']}/token",
            _form({"grant_type": "client_credentials",
                   "client_id": "manual-agent-1",
                   "client_secret": "s3cret-manual"}))
        tok = json.loads(body)["access_token"]
        st, _, _ = _http("POST", f"{env['base']}/mcp", b"{}",
                         {"Content-Type": "application/json",
                          "Authorization": f"Bearer {tok}"})
        assert st == 200

        # revoke: rebuild state from a config WITHOUT the client (what
        # ProcessManager.sync_oauth does after UI deletion)
        env["state"].load_config({"pairing_code": PAIRING, "clients": []})
        st, _, _ = _http("POST", f"{env['base']}/mcp", b"{}",
                         {"Content-Type": "application/json",
                          "Authorization": f"Bearer {tok}"})
        assert st == 401

    def test_api_key_rotation_kills_old_tokens(self, env):
        st, _, body = _http(
            "POST", f"{env['base']}/token",
            _form({"grant_type": "client_credentials",
                   "client_id": "manual-agent-1",
                   "client_secret": "s3cret-manual"}))
        tok = json.loads(body)["access_token"]
        # signing key is derived from api_key: new state == new key
        fresh = oauth_mod.OAuthState("projx", "NEW-KEY")
        fresh.load_config({"pairing_code": PAIRING, "clients": [
            {"client_id": "manual-agent-1", "client_secret": "s3cret-manual"}]})
        env["gw"].oauth_state = fresh
        st, _, _ = _http("POST", f"{env['base']}/mcp", b"{}",
                         {"Content-Type": "application/json",
                          "Authorization": f"Bearer {tok}"})
        assert st == 401


class TestJwtUnit:
    def test_roundtrip_and_tamper(self):
        key = oauth_mod._derive_key("k1")
        tok = oauth_mod.jwt_issue({"sub": "a", "exp": 9999999999,
                                   "iss": "codebridge", "aud": "p"}, key)
        assert oauth_mod.jwt_verify(tok, key)["sub"] == "a"
        assert oauth_mod.jwt_verify(tok, oauth_mod._derive_key("k2")) is None
        # expired
        tok2 = oauth_mod.jwt_issue({"sub": "a", "exp": 1}, key)
        assert oauth_mod.jwt_verify(tok2, key) is None
        # garbage
        assert oauth_mod.jwt_verify("not.a.jwt", key) is None


def _text(b: bytes) -> str:
    return b.decode("utf-8", "replace")
