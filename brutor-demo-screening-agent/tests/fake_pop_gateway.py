"""A fake Core Gateway for proof of possession, on a real local HTTP server.

It holds the gateway's DPoP rules (RFC 9449) in miniature, so the agent's
real SDK path is exercised end to end over the network: the token exchange
(`POST /v1/auth/token`) issues a token bound to the proof's key (`cnf.jkt`)
after a nonce challenge; every governed request must carry `Authorization:
DPoP <token>` and a proof whose signature, `typ`, `alg`, `htm`, `htu` (the
configured public URL + path), `iat`, `nonce`, `ath` and key verify, and whose
`jti` was never seen (the replay check last). The refusals are the gateway's:

    no nonce or a stale one      401 WWW-Authenticate: DPoP error="use_dpop_nonce" + DPoP-Nonce
    a proof seen before          401 DPoP error="invalid_dpop_proof", dpop_replayed
    a bound token as Bearer      401 Bearer error="invalid_token", dpop_bound_token_as_bearer
    a JWT-SVID as Bearer         403 CREDENTIAL_BINDING_REQUIRED (binding pop, presented bearer)

(An API key bound to the agent does not exist: the Control Plane binds none
to an identity bound to `pop`.)
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

SPIFFE_ID = "spiffe://borealis.example/brutor-demo/screening-agent"


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def jwt(claims: dict[str, Any]) -> str:
    """An unsigned token-shaped JWT (the SDK reads claims, never verifies)."""
    return ".".join([b64url(json.dumps({"alg": "ES256", "typ": "JWT"}).encode()),
                     b64url(json.dumps(claims).encode()), b64url(b"sig")])


def jwt_svid(ttl: float = 300.0) -> str:
    return jwt({"sub": SPIFFE_ID, "aud": ["brutor"], "exp": int(time.time() + ttl), "iss": "https://spire"})


def thumbprint(jwk: dict[str, Any]) -> str:
    members = {k: jwk[k] for k in ("crv", "kty", "x", "y")}
    return b64url(hashlib.sha256(json.dumps(members, separators=(",", ":"), sort_keys=True).encode()).digest())


@dataclass
class FakePopGateway:
    public_url: str = ""          # the gateway's BRUTOR_GATEWAY_PUBLIC_URL; default: its own address
    replay_enforced: bool = True  # a plant switches it off
    bearer_downgrade: bool = False  # a plant accepts a bound token as Bearer
    nonce: str = field(default_factory=lambda: "n1." + secrets.token_urlsafe(16))
    seen_jti: set[str] = field(default_factory=set)
    bound: dict[str, str] = field(default_factory=dict)  # token -> jkt
    calls: list[dict[str, Any]] = field(default_factory=list)
    exchanges: int = 0
    # The runtime hooks routes (/v1/runtime-hooks/*, the approvals poll) are
    # passed, once the proof verifies, to this server (a FakeDecisionApi's URL).
    upstream: str = ""
    # The verified proofs of the requests passed upstream: (method, path, jti).
    forwarded: list[tuple[str, str, str]] = field(default_factory=list)

    # -- server -----------------------------------------------------------------
    def start(self) -> str:
        gateway = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _do(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                headers = {k.lower(): v for k, v in self.headers.items()}
                status, out, payload = gateway.handle(self.command, self.path, headers, body)
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                for k, v in out.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = _do

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self.public_url = self.public_url or self.url
        return self.url

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    # -- the rules ---------------------------------------------------------------
    def _proof(self, headers: dict[str, str], method: str, path: str, token: str | None) -> tuple[str | None, Any]:
        """(reason, claims): reason None when the proof verifies."""
        proof = headers.get("dpop")
        if not proof:
            return "dpop_proof_missing", None
        try:
            h64, p64, s64 = proof.split(".")
            header, claims = json.loads(unb64(h64)), json.loads(unb64(p64))
        except ValueError:
            return "dpop_proof_malformed", None
        if header.get("typ") != "dpop+jwt":
            return "dpop_typ", None
        if header.get("alg") != "ES256":
            return "dpop_alg", None
        jwk = header.get("jwk") or {}
        if "d" in jwk or jwk.get("kty") != "EC" or jwk.get("crv") != "P-256":
            return "dpop_jwk", None
        key = ec.EllipticCurvePublicNumbers(int.from_bytes(unb64(jwk["x"]), "big"),
                                            int.from_bytes(unb64(jwk["y"]), "big"), ec.SECP256R1()).public_key()
        sig = unb64(s64)
        try:
            key.verify(encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")),
                       f"{h64}.{p64}".encode(), ec.ECDSA(hashes.SHA256()))
        except InvalidSignature:
            return "dpop_signature", None
        if claims.get("htm") != method:
            return "dpop_htm", None
        if claims.get("htu") != self.public_url + path.split("?")[0]:
            return "dpop_htu", None
        if abs(time.time() - int(claims.get("iat", 0))) > 60:
            return "dpop_iat", None
        if claims.get("nonce") != self.nonce:
            return "use_dpop_nonce", None
        if token is not None:
            if claims.get("ath") != b64url(hashlib.sha256(token.encode()).digest()):
                return "dpop_ath", None
            if self.bound.get(token) != thumbprint(jwk):
                return "dpop_key_mismatch", None
        if self.replay_enforced:
            jti = f"{thumbprint(jwk)}.{claims.get('jti')}"
            if jti in self.seen_jti:
                return "dpop_replayed", None
            self.seen_jti.add(jti)
        return None, {"jkt": thumbprint(jwk), **claims}

    def handle(self, method: str, path: str, headers: dict[str, str], body: bytes) -> tuple[int, dict, Any]:
        self.calls.append({"method": method, "path": path, "headers": headers, "body": body})
        nonce = {"DPoP-Nonce": self.nonce}
        if path == "/v1/auth/token":
            form = {k: v[0] for k, v in parse_qs(body.decode()).items()}
            if not form.get("subject_token"):
                return 400, {}, {"error": "invalid_request", "brutor_code": "subject_token_missing"}
            reason, claims = self._proof(headers, "POST", path, None)
            if reason == "use_dpop_nonce":
                return 400, nonce, {"error": "use_dpop_nonce", "brutor_code": "dpop_nonce_missing",
                                    "error_description": "use_dpop_nonce: dpop_nonce_missing: send the nonce"}
            if reason:
                return 400, nonce, {"error": "invalid_dpop_proof", "brutor_code": reason,
                                    "error_description": f"{reason}: refused"}
            self.exchanges += 1
            token = jwt({"sub": SPIFFE_ID, "exp": int(time.time() + 600), "cnf": {"jkt": claims["jkt"]},
                         "jti": secrets.token_hex(8)})
            self.bound[token] = claims["jkt"]
            return 200, nonce, {"access_token": token, "token_type": "DPoP", "expires_in": 600,
                                "issued_token_type": "urn:ietf:params:oauth:token-type:access_token"}

        auth = headers.get("authorization", "")
        scheme, _, credential = auth.partition(" ")
        if scheme == "DPoP":
            if credential not in self.bound:
                return 401, {"WWW-Authenticate": 'Bearer error="invalid_token", error_description="token_not_dpop_bound"'}, \
                    {"error": {"code": "invalid_token", "message": "token_not_dpop_bound: refused"}}
            reason, claims = self._proof(headers, method, path, credential)
            if reason == "use_dpop_nonce":
                return 401, {**nonce, "WWW-Authenticate": 'DPoP error="use_dpop_nonce", error_description="dpop_nonce_missing", algs="ES256 EdDSA"'}, \
                    {"error": {"code": "use_dpop_nonce", "message": "use_dpop_nonce: dpop_nonce_missing"}}
            if reason:
                return 401, {**nonce, "WWW-Authenticate": f'DPoP error="invalid_dpop_proof", error_description="{reason}: refused", algs="ES256 EdDSA"'}, \
                    {"error": {"code": "invalid_dpop_proof", "message": f"{reason}: the proof is refused"}}
            if self.upstream and path.startswith(("/v1/runtime-hooks/", "/v1/approvals/")):
                self.forwarded.append((method, path.split("?")[0], str(claims.get("jti"))))
                return self._forward(method, path, headers, body, nonce)
            return self._served(method, path, nonce)
        if scheme == "Bearer":
            if credential in self.bound and not self.bearer_downgrade:
                return 401, {"WWW-Authenticate": 'Bearer error="invalid_token", error_description="dpop_bound_token_as_bearer: present it with its proof"'}, \
                    {"error": {"code": "invalid_token", "message": "dpop_bound_token_as_bearer: present it with its proof"}}
            if credential in self.bound:
                return self._served(method, path, {})
            if credential.startswith("eyJ"):
                return 403, {}, {"error": {"code": "CREDENTIAL_BINDING_REQUIRED",
                                           "message": "CREDENTIAL_BINDING_REQUIRED: Agent 'brutor-demo-screening-worker' "
                                                      "must authenticate with proof of possession",
                                           "credential_binding": {"agent_id": "ag-1", "required": "pop",
                                                                  "presented": "bearer"}}}
        return 401, {"WWW-Authenticate": "Bearer"}, {"error": {"code": "invalid_token", "message": "no credential"}}

    def _forward(self, method: str, path: str, headers: dict[str, str], body: bytes,
                 extra: dict[str, str]) -> tuple[int, dict, Any]:
        """The authenticated request, to the upstream server, without its credential."""
        import httpx

        kept = {k: v for k, v in headers.items() if k not in ("authorization", "dpop", "host", "content-length")}
        answer = httpx.request(method, self.upstream + path, content=body or None, headers=kept, timeout=10)
        out = {**extra, **{k: v for k, v in answer.headers.items()
                           if k.lower() not in ("content-length", "content-type", "date", "server")}}
        return answer.status_code, out, answer.json() if answer.content else None

    def _served(self, method: str, path: str, extra: dict[str, str]) -> tuple[int, dict, Any]:
        # A fresh run handle on every governed answer, as the gateway returns one.
        out = {**extra, "x-brutor-run-id": f"brr_v1.pop.{len(self.calls):04d}"}
        if path.endswith("/chat/completions"):
            return 200, out, {"id": "c", "object": "chat.completion", "model": "gpt-5.2",
                              "choices": [{"index": 0, "finish_reason": "stop",
                                           "message": {"role": "assistant", "content": '{"ok": true}'}}]}
        if path.endswith("/responses"):
            return 200, out, {"id": "r", "object": "response", "output_text": '{"ok": true}', "output": []}
        if path == "/v1/proxy/llm/models" and method == "GET":
            return 200, extra, {"object": "list", "data": [{"id": "gpt-5.2", "object": "model"}]}
        if path.startswith("/v1/runs/") and path.endswith("/end"):
            return 200, extra, {"run_id": "run-dpop-1", "state": "completed"}
        return 404, extra, {"error": "not found"}

    def governed(self) -> list[dict[str, Any]]:
        return [c for c in self.calls if c["path"] != "/v1/auth/token"]
