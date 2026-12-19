"""Client side of the protocol (used by `python -m executor test`; MailRouter has its own copy in
mailrouter/actions/executor.py). Pins the TLS certificate by its SHA-256 fingerprint and checks the
response signature.

Flow of a call: sign the body (security.sign_request) -> TLS handshake, accepted only if the server certificate
has the pinned fingerprint -> POST -> verify the X-MRX-Signature of the answer.
"""
from __future__ import annotations

import json

import requests
from requests.adapters import HTTPAdapter

from .security import sign_request, sign_response


class PinnedAdapter(HTTPAdapter):
    """Accepts exactly the certificate with this fingerprint – checked during the TLS handshake, before the
    request (with the mail) is sent.

    The executor uses a self-signed certificate, so CA and host name checks are switched off; urllib3's
    assert_fingerprint compares the SHA-256 of the presented certificate instead, which is stricter: only this one
    certificate is accepted, no matter which CA might sign another one for the same name.
    """

    def __init__(self, fingerprint: str, **kw):
        # accept "AA:BB:…", "aabb…" or with spaces – urllib3 wants plain hex
        self.fingerprint = fingerprint.replace(":", "").replace(" ", "").lower()
        super().__init__(**kw)

    def init_poolmanager(self, *args, **kw):
        kw["assert_fingerprint"] = self.fingerprint
        kw["cert_reqs"] = "CERT_NONE"           # the fingerprint replaces the CA check
        kw["assert_hostname"] = False
        return super().init_poolmanager(*args, **kw)

    def cert_verify(self, conn, url, verify, cert):
        # requests calls this for every connection and would otherwise switch CA verification back on
        conn.cert_reqs = "CERT_NONE"
        conn.assert_fingerprint = self.fingerprint
        conn.assert_hostname = False


def call(url: str, client: str, secret: str, fingerprint: str, path: str, payload: dict,
         timeout: float = 60) -> tuple[int, dict]:
    """Sends a signed POST to `url` + `path` and returns (HTTP status, JSON answer).

    `fingerprint` empty: normal CA verification instead of pinning. Raises RuntimeError if a success answer is
    not correctly signed, and the usual requests exceptions for network / TLS errors (also on a fingerprint
    mismatch). A non-JSON answer is returned as {"error": <start of the text>}.
    """
    base = url.rstrip("/")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = sign_request(secret, client, "POST", path, body)
    headers["Content-Type"] = "application/json"
    s = requests.Session()
    if fingerprint:
        s.mount("https://", PinnedAdapter(fingerprint))
    resp = s.post(base + path, data=body, headers=headers, timeout=timeout,
                  verify=not fingerprint)
    # success answers must be signed; errors before authentication (401, 413 …) cannot be and only fail anyway
    expected = sign_response(secret, headers["X-MRX-Nonce"], resp.status_code, resp.content)
    if resp.status_code < 300 and resp.headers.get("X-MRX-Signature") != expected:
        raise RuntimeError("response signature invalid – not the expected executor?")
    try:
        data = resp.json()
    except ValueError:
        data = {"error": resp.text[:300]}
    return resp.status_code, data
