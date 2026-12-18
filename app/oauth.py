"""Built-in OAuth 2.1 authorization server for a project's public MCP entry.

Lets OAuth-only MCP clients (Gemini Apps custom apps, Claude web custom
connectors, ...) authorize against CodeBridge itself:

  discovery   /.well-known/oauth-authorization-server   (RFC 8414)
              /.well-known/oauth-protected-resource     (RFC 9728)
              /.well-known/openid-configuration
  registration  POST /register        dynamic client registration (RFC 7591)
  consent       GET/POST /authorize   authorization code + PKCE (S256);
                                      gated by the per-project PAIRING CODE
  token         POST /token           authorization_code / refresh_token /
                                      client_credentials grants

Access tokens are compact JWS (HS256) signed with a key derived from the
project api_key -- Python stdlib only, no new dependencies. Refresh tokens are
random opaque strings persisted as SHA-256 hashes inside the client entry.
The static api_key stays valid the whole time (backward compatibility).

Everything here is served by the plain-asyncio gateway (gateway.py), which
intercepts these paths BEFORE the api_key check.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import secrets
import threading
import time
import urllib.parse
from typing import Any, Optional

AUTH_CODE_TTL = 120          # seconds; single-use
ACCESS_TOKEN_TTL = 3600      # seconds
REFRESH_TOKEN_TTL = 180 * 86400
OAUTH_PATHS = (
    "/.well-known/oauth-authorization-server",
    "/.well-known/oauth-protected-resource",
    "/.well-known/openid-configuration",
    "/register",
    "/authorize",
    "/token",
)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _derive_key(api_key: str) -> bytes:
    return hashlib.sha256(f"codebridge-oauth:{api_key}".encode()).digest()


def jwt_issue(claims: dict, key: bytes) -> str:
    head = {"alg": "HS256", "typ": "JWT"}
    seg = _b64url(json.dumps(head, separators=(",", ":")).encode()) + "." + \
        _b64url(json.dumps(claims, separators=(",", ":")).encode())
    sig = hmac.new(key, seg.encode(), hashlib.sha256).digest()
    return seg + "." + _b64url(sig)


def jwt_verify(token: str, key: bytes) -> Optional[dict]:
    """Verify signature + expiry only; caller checks audience/issuer."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    seg = parts[0] + "." + parts[1]
    want = hmac.new(key, seg.encode(), hashlib.sha256).digest()
    try:
        got = base64.urlsafe_b64decode(parts[2] + "=" * (-len(parts[2]) % 4))
    except Exception:
        return None
    if not hmac.compare_digest(want, got):
        return None
    try:
        pad = "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(parts[1] + pad))
    except Exception:
        return None
    if not isinstance(claims, dict):
        return None
    if claims.get("exp") is None or time.time() > float(claims["exp"]):
        return None
    return claims


def _pkce_ok(method: str, challenge: str, verifier: str) -> bool:
    if method != "S256" or not challenge or not verifier:
        return False
    return hmac.compare_digest(_b64url(hashlib.sha256(verifier.encode()).digest()),
                               challenge)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _scheme(headers: dict, host: str) -> str:
    proto = (headers.get("x-forwarded-proto") or "").split(",")[0].strip()
    if proto in ("http", "https"):
        return proto
    if host.endswith(".shares.zrok.io"):
        return "https"
    return "http"


class OAuthState:
    """Per-entry runtime OAuth state, rebuilt from config on every settings
    change (see ProcessManager.sync_entry_oauth). Safe to swap atomically.

    Entry-scoped on purpose: the JWT signing key derives from the ENTRY
    api_key and `project` (the token audience) is the ENTRY name, so a hot
    pairing switch — which touches neither — keeps every issued token valid.
    `label` is display-only (consent page) and follows the current pairing."""

    def __init__(self, project: str, api_key: str) -> None:
        self.project = project
        self.label = project   # consent-page display; manager updates on switch
        self.signing_key = _derive_key(api_key)
        self.pairing_code = ""
        self.clients: dict[str, dict] = {}   # client_id -> config entry
        self.on_register: Any = None         # callback(client_dict) -> persist
        self.on_persist_refresh: Any = None  # callback(client_id, hashes)
        self._lock = threading.Lock()
        self._codes: dict[str, dict] = {}    # auth code -> flow context
        self._nonce = secrets.token_hex(8)

    # ---- config sync -------------------------------------------------
    def load_config(self, oauth_cfg: dict) -> None:
        with self._lock:
            self.pairing_code = str(oauth_cfg.get("pairing_code") or "")
            self.clients = {}
            for c in oauth_cfg.get("clients") or []:
                cid = str(c.get("client_id") or "")
                if cid:
                    self.clients[cid] = dict(c)

    # ---- helpers -----------------------------------------------------
    def issuer(self, scheme: str, host: str) -> str:
        return f"{scheme}://{host}"

    def register_client(self, payload: dict) -> tuple[Optional[str], dict]:
        """RFC 7591 dynamic registration. Returns (client_secret, response)."""
        name = str(payload.get("client_name") or "")[:60]
        redirs = payload.get("redirect_uris") or []
        if not isinstance(redirs, list):
            return None, {"error": "invalid_client_metadata",
                          "error_description": "redirect_uris must be a list"}
        cid = "cb-" + secrets.token_urlsafe(12).replace("-", "").replace("_", "")[:20]
        secret = secrets.token_urlsafe(24)   # confidential client
        entry = {"client_id": cid, "client_secret": secret, "name": name,
                 "kind": "dcr", "redirect_uris": [str(r) for r in redirs][:5],
                 "created": time.strftime("%Y-%m-%d %H:%M")}
        with self._lock:
            self.clients[cid] = dict(entry)
        if self.on_register:
            try:
                self.on_register(entry)
            except Exception:
                pass
        resp = {"client_id": cid, "client_secret": secret,
                "client_id_issued_at": int(time.time()),
                "client_secret_expires_at": 0,
                "token_endpoint_auth_method": "client_secret_basic",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "redirect_uris": entry["redirect_uris"]}
        if name:
            resp["client_name"] = name
        return secret, resp

    def issue_access_token(self, client_id: str, scope: str) -> str:
        now = int(time.time())
        return jwt_issue({
            "iss": "codebridge", "aud": self.project, "sub": client_id,
            "scope": scope, "iat": now, "exp": now + ACCESS_TOKEN_TTL,
            "jti": self._nonce + secrets.token_hex(6),
        }, self.signing_key)

    def validate_access_token(self, token: str) -> Optional[dict]:
        claims = jwt_verify(token, self.signing_key)
        if not claims or claims.get("iss") != "codebridge":
            return None
        if claims.get("aud") != self.project:
            return None
        if claims.get("sub") not in self.clients:   # instant revocation
            return None
        return claims


def _json_response(status: int, payload: dict, extra_headers: str = "") -> tuple:
    body = json.dumps(payload).encode()
    head = (f"HTTP/1.1 {status} {'OK' if status == 200 else 'ERR'}\r\n"
            if status == 200 else f"HTTP/1.1 {status} Error\r\n")
    ctype = ("Content-Type: application/json\r\n"
             f"Content-Length: {len(body)}\r\n"
             "Cache-Control: no-store\r\nPragma: no-cache\r\n"
             "Connection: close\r\n")
    return head + ctype + extra_headers + "\r\n", body


def _redirect(location: str) -> tuple:
    head = (f"HTTP/1.1 302 Found\r\nLocation: {location}\r\n"
            "Content-Length: 0\r\nConnection: close\r\n\r\n")
    return head, b""


def _consent_page(base: str, params: dict, error: str = "") -> tuple:
    """The one piece of new UI: the pairing-code consent page."""
    q = urllib.parse.urlencode({k: v for k, v in params.items() if v})
    err = (f'<p class="err">{html.escape(error)}</p>' if error else "")
    body = f"""<!doctype html><html lang="zh"><meta charset="utf-8">
<title>CodeBridge 授权</title><style>
body{{font-family:system-ui,sans-serif;background:#f5f6f8;display:flex;
justify-content:center;padding-top:8vh}} .card{{background:#fff;border-radius:12px;
box-shadow:0 2px 12px rgba(0,0,0,.08);padding:32px;max-width:430px;width:92%}}
h2{{margin:0 0 6px}} code{{background:#eef;font-size:.9em}}
input{{width:100%;padding:10px;margin:10px 0;font-size:15px;box-sizing:border-box;
border:1px solid #ccc;border-radius:8px}}
button{{width:100%;padding:11px;font-size:15px;border:0;border-radius:8px;
background:#2563eb;color:#fff;cursor:pointer}} .err{{color:#c00}}
.muted{{color:#666;font-size:.85em}}</style><div class="card">
<h2>授权连接 CodeBridge</h2>
<p class="muted">工程 <code>{html.escape(params.get("project", ""))}</code>
· 客户端 <code>{html.escape(params.get("client", "未注册"))}</code></p>
{err}
<form method="post" action="{base}/authorize">
<input type="hidden" name="q" value="{html.escape(q)}">
<p>请输入 CodeBridge「设置」弹窗中显示的<b>配对码</b>，确认是你本人操作：</p>
<input name="pairing" placeholder="配对码" autocomplete="off" autofocus>
<button type="submit">允许连接</button></form>
<p class="muted">同意后该客户端将以 OAuth 方式访问本工程的 MCP 接口；
可随时在设置中吊销。</p></div></html>"""
    data = body.encode()
    head = ("HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
            f"Content-Length: {len(data)}\r\n"
            "Cache-Control: no-store\r\nConnection: close\r\n\r\n")
    return head, data


def _authorize_redirect(state: OAuthState, params: dict, host: str,
                        scheme: str, form: dict) -> tuple:
    base = state.issuer(scheme, host)
    cid = params.get("client_id", "")
    redir = params.get("redirect_uri", "")
    if cid not in state.clients:
        return _json_response(400, {"error": "unauthorized_client"})
    if not redir:
        return _json_response(400, {"error": "invalid_request",
                                    "error_description": "redirect_uri required"})
    if params.get("response_type") != "code":
        err = "unsupported_response_type"
        return _redirect(f"{redir}{'&' if '?' in redir else '?'}error={err}")
    if params.get("code_challenge_method", "S256") != "S256" or \
            not params.get("code_challenge"):
        return _json_response(400, {"error": "invalid_request",
                                    "error_description": "PKCE S256 required"})
    pairing = (form.get("pairing") or "").strip().upper().replace(" ", "")
    if not pairing or not state.pairing_code or \
            not hmac.compare_digest(pairing, state.pairing_code.upper()):
        return _consent_page(base, {"project": state.label or state.project,
                                    "client": state.clients[cid].get("name") or cid,
                                    **params}, "配对码不正确")
    code = secrets.token_urlsafe(24)
    with state._lock:
        # keep only recent codes
        for k in [k for k, v in state._codes.items() if v["exp"] < time.time()]:
            state._codes.pop(k, None)
        state._codes[code] = {
            "client_id": cid, "redirect_uri": redir,
            "challenge": params.get("code_challenge", ""),
            "scope": params.get("scope") or "mcp",
            "exp": time.time() + AUTH_CODE_TTL,
        }
    sep = "&" if "?" in redir else "?"
    return _redirect(f"{redir}{sep}code={urllib.parse.quote(code)}"
                     f"&state={urllib.parse.quote(params.get('state', ''))}")


def _token_grant(state: OAuthState, form: dict, auth_header: str) -> tuple:
    grant = form.get("grant_type", "")
    cid = form.get("client_id", "")
    # client auth: Basic header or form body; DCR clients always have a secret
    if auth_header.lower().startswith("basic "):
        try:
            raw = base64.b64decode(auth_header[6:]).decode()
            cid, secret = (raw.split(":", 1) + [""])[:2]
        except Exception:
            return _json_response(401, {"error": "invalid_client"})
    else:
        secret = form.get("client_secret", "")
    client = state.clients.get(cid)
    if client is None:
        return _json_response(401, {"error": "invalid_client"})
    want = str(client.get("client_secret") or "")
    if not want or not secret or not hmac.compare_digest(secret, want):
        return _json_response(401, {"error": "invalid_client"})

    if grant == "client_credentials":
        tok = state.issue_access_token(cid, form.get("scope") or "mcp")
        return _json_response(200, {"access_token": tok, "token_type": "Bearer",
                                    "expires_in": ACCESS_TOKEN_TTL,
                                    "scope": form.get("scope") or "mcp"})

    if grant == "authorization_code":
        code = form.get("code", "")
        verifier = form.get("code_verifier", "")
        with state._lock:
            ctx = state._codes.pop(code, None)
        if not ctx or ctx["exp"] < time.time():
            return _json_response(400, {"error": "invalid_grant",
                                        "error_description": "code expired/used"})
        if ctx["client_id"] != cid or ctx["redirect_uri"] != form.get("redirect_uri", ""):
            return _json_response(400, {"error": "invalid_grant"})
        if not _pkce_ok("S256", ctx["challenge"], verifier):
            return _json_response(400, {"error": "invalid_grant",
                                        "error_description": "PKCE failed"})
        refresh = secrets.token_urlsafe(32)
        client["refresh_hashes"] = (client.get("refresh_hashes") or []) + [_hash(refresh)]
        if state.on_persist_refresh:
            try:
                state.on_persist_refresh(cid, client["refresh_hashes"])
            except Exception:
                pass
        tok = state.issue_access_token(cid, ctx["scope"])
        return _json_response(200, {"access_token": tok, "token_type": "Bearer",
                                    "expires_in": ACCESS_TOKEN_TTL,
                                    "refresh_token": refresh, "scope": ctx["scope"]})

    if grant == "refresh_token":
        rh = _hash(form.get("refresh_token", ""))
        if rh not in (client.get("refresh_hashes") or []):
            return _json_response(400, {"error": "invalid_grant"})
        tok = state.issue_access_token(cid, form.get("scope") or "mcp")
        # Google persistent-linking requirement: return the SAME refresh token
        return _json_response(200, {"access_token": tok, "token_type": "Bearer",
                                    "expires_in": ACCESS_TOKEN_TTL,
                                    "refresh_token": form.get("refresh_token", "")})

    return _json_response(400, {"error": "unsupported_grant_type"})


def handle_request(state: OAuthState, method: str, path: str, query: str,
                   headers: dict, body: bytes) -> Optional[tuple]:
    """Return (head, body_bytes) if `path` is an OAuth endpoint, else None.

    `head` is the full response head INCLUDING the trailing blank line.
    """
    route = path.rstrip("/") or "/"
    matched = next((p for p in OAUTH_PATHS if route == p or route.endswith(p)), None)
    if not matched:
        return None
    host = headers.get("host") or "localhost"
    scheme = _scheme(headers, host)
    base = state.issuer(scheme, host)

    if matched == "/.well-known/oauth-authorization-server" or \
            matched == "/.well-known/openid-configuration":
        meta = {
            "issuer": base,
            "authorization_endpoint": f"{base}/authorize",
            "token_endpoint": f"{base}/token",
            "registration_endpoint": f"{base}/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token",
                                      "client_credentials"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["client_secret_basic",
                                                      "client_secret_post"],
            "scopes_supported": ["mcp"],
        }
        return _json_response(200, meta)

    if matched == "/.well-known/oauth-protected-resource":
        meta = {"resource": base, "authorization_servers": [base],
                "scopes_supported": ["mcp"]}
        return _json_response(200, meta)

    if matched == "/register":
        if method != "POST":
            return _json_response(405, {"error": "invalid_request"})
        try:
            payload = json.loads(body or b"{}")
        except Exception:
            return _json_response(400, {"error": "invalid_client_metadata"})
        _, resp = state.register_client(payload if isinstance(payload, dict) else {})
        status = 201 if "client_id" in resp else 400
        return _json_response(status, resp)

    if matched == "/authorize":
        params = {k: v[0] for k, v in
                  urllib.parse.parse_qs(query, keep_blank_values=True).items()}
        if method == "GET":
            if not params.get("client_id"):
                return _json_response(400, {"error": "invalid_request"})
            page = {"project": state.project,
                    "client": (state.clients.get(params["client_id"]) or {})
                    .get("name") or params["client_id"], **params}
            return _consent_page(base, page)
        form = _parse_form(body)
        q = form.pop("q", "")
        if q:
            # browser form POST: the original /authorize query string rides
            # in the hidden "q" field (the URL itself carries no query)
            params = {k: v[0] for k, v in
                      urllib.parse.parse_qs(q, keep_blank_values=True).items()}
        params.update({k: v for k, v in form.items()
                       if k != "pairing" and v})
        return _authorize_redirect(state, params, host, scheme, form)

    if matched == "/token":
        if method != "POST":
            return _json_response(405, {"error": "invalid_request"})
        return _token_grant(state, _parse_form(body),
                            headers.get("authorization", ""))

    return None


def _parse_form(body: bytes) -> dict:
    out = {}
    for k, v in urllib.parse.parse_qs(body.decode("utf-8", "replace"),
                                      keep_blank_values=True).items():
        out[k] = v[0]
    return out
