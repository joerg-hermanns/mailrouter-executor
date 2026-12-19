"""Cryptographic protection of the webhook: request signatures, replay protection and the TLS certificate.

Used by server.py (Verifier, sign_response), client.py (sign_request) and the CLI (new_secret,
generate_certificate, cert_fingerprint). The access list (access.py) is checked before any of this.

Three layers, all of them must pass:

1. TLS (HTTPS). The executor has its own certificate (self-signed is fine). MailRouter pins its SHA-256
   fingerprint, so a man in the middle cannot read the mail or the signed request – the handshake fails before
   anything is sent.
2. Per-client HMAC-SHA256 signature. Every authorised MailRouter instance has its own client id and a random
   256-bit secret. The signature covers the client id, a timestamp, a one-time nonce, method, path and the
   SHA-256 of the body – changing a single byte invalidates it.
3. Replay protection. The timestamp must be within ±max_clock_skew seconds and every nonce is accepted once.

The response is signed with the same secret (and bound to the request nonce), so MailRouter knows the result
really comes from the executor.

Request headers:
    X-MRX-Client:     client id
    X-MRX-Timestamp:  unix time in seconds
    X-MRX-Nonce:      32+ hex characters, random
    X-MRX-Signature:  v1=<hex>

    string to sign = "MRX1\\n{client}\\n{timestamp}\\n{nonce}\\n{METHOD}\\n{path}\\n{sha256(body) hex}"
    response       = "MRX1-RESPONSE\\n{nonce}\\n{status}\\n{sha256(body) hex}"
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import ipaddress
import re
import secrets
import socket
import threading
import time
from pathlib import Path

VERSION = "v1"                    # signature scheme prefix ("v1=<hex>") – allows a future change of the scheme
H_CLIENT, H_TS, H_NONCE, H_SIG = "X-MRX-Client", "X-MRX-Timestamp", "X-MRX-Nonce", "X-MRX-Signature"
# strict formats: no newlines can sneak into the string to sign, and the nonce has at least 128 bits
_NONCE = re.compile(r"^[0-9a-fA-F]{32,128}$")
_CLIENT = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class AuthError(Exception):
    """Request not authorised (the reason is logged, the client only gets a generic answer)."""


def new_secret() -> str:
    """New client secret: 256 random bits, URL-safe base64 without padding (43 characters)."""
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")


def _key(secret: str) -> bytes:
    """HMAC key = the secret string as UTF-8 (not base64-decoded), exactly as MailRouter uses it."""
    return secret.encode("utf-8")


def string_to_sign(client: str, ts: str, nonce: str, method: str, path: str, body: bytes) -> bytes:
    """Canonical request representation that is signed (see the module docstring).

    The body is represented by its SHA-256, so the string stays small for large mails. Must stay byte-identical
    to the copy in MailRouter.
    """
    return "\n".join(["MRX1", client, ts, nonce, method.upper(), path,
                      hashlib.sha256(body).hexdigest()]).encode("utf-8")


def sign_request(secret: str, client: str, method: str, path: str, body: bytes,
                 ts: int | None = None, nonce: str | None = None) -> dict[str, str]:
    """Headers for a request – used by MailRouter (copy of this function there) and by the test tool.

    `ts` and `nonce` default to the current time and 128 random bits; tests pass fixed values.
    """
    ts_s = str(int(time.time() if ts is None else ts))
    nonce = nonce or secrets.token_hex(16)
    mac = hmac.new(_key(secret), string_to_sign(client, ts_s, nonce, method, path, body), hashlib.sha256)
    return {H_CLIENT: client, H_TS: ts_s, H_NONCE: nonce, H_SIG: f"{VERSION}={mac.hexdigest()}"}


def sign_response(secret: str, nonce: str, status: int, body: bytes) -> str:
    """Value of the X-MRX-Signature response header.

    Bound to the request nonce, so an old (recorded) answer cannot be passed off as the answer to a new request,
    and to the status code, so e.g. a 500 cannot be turned into a 200.
    """
    msg = "\n".join(["MRX1-RESPONSE", nonce, str(status), hashlib.sha256(body).hexdigest()]).encode()
    return f"{VERSION}={hmac.new(_key(secret), msg, hashlib.sha256).hexdigest()}"


class NonceCache:
    """Remembers nonces for the length of the time window, so every request is accepted only once.

    A nonce only has to be remembered as long as its timestamp could still pass the clock-skew check; after
    that the timestamp check alone rejects a replay. Kept in memory only: a request recorded shortly before a
    restart could be replayed once within its time window – accepted, because TLS keeps third parties from
    recording requests in the first place.
    """

    def __init__(self, ttl: float, max_entries: int = 200_000):
        self.ttl, self.max_entries = ttl, max_entries
        self._seen: dict[str, float] = {}
        self._lock = threading.Lock()

    def add(self, key: str, now: float) -> bool:
        """True if `key` is new (and remembers it), False for a replay or when the cache is full."""
        with self._lock:
            # expired entries are only cleaned up once the cache is half full – cheap in normal operation
            if len(self._seen) > self.max_entries // 2:
                self._seen = {k: t for k, t in self._seen.items() if now - t < self.ttl}
            if key in self._seen and now - self._seen[key] < self.ttl:
                return False
            if len(self._seen) >= self.max_entries:      # flood: refuse rather than forget old nonces
                return False
            self._seen[key] = now
            return True


class Verifier:
    """Checks the signature headers of incoming requests (server side).

    `secrets_by_client` maps client id -> secret; `max_skew` is the accepted clock difference in seconds;
    `clock` is injectable for tests. Thread-safe (the nonce cache has its own lock).
    """

    def __init__(self, secrets_by_client: dict[str, str], max_skew: int = 300,
                 clock=time.time):
        self.secrets = secrets_by_client
        self.max_skew = max_skew
        self.clock = clock
        # a timestamp is accepted from now-skew to now+skew, so a nonce must be remembered for the whole
        # 2*skew window (plus a small margin)
        self.nonces = NonceCache(ttl=2 * max_skew + 5)

    def verify(self, headers, method: str, path: str, body: bytes) -> tuple[str, str]:
        """Returns (client id, nonce) or raises AuthError.

        Cheap format checks come first, the HMAC next, the nonce cache last. The AuthError message is for
        the log only; the client just gets "not authorised".
        """
        client = (headers.get(H_CLIENT) or "").strip()
        ts = (headers.get(H_TS) or "").strip()
        nonce = (headers.get(H_NONCE) or "").strip()
        sig = (headers.get(H_SIG) or "").strip()
        if not (client and ts and nonce and sig):
            raise AuthError("signature headers missing")
        if not _CLIENT.match(client):
            raise AuthError("invalid client id")
        secret = self.secrets.get(client)
        if not secret:
            raise AuthError(f"unknown client '{client}'")
        if not ts.isdigit():
            raise AuthError("invalid timestamp")
        now = self.clock()
        if abs(now - int(ts)) > self.max_skew:
            raise AuthError(f"timestamp outside ±{self.max_skew}s (clock skew {int(now) - int(ts)}s) – "
                            "check the time on both machines")
        if not _NONCE.match(nonce):
            raise AuthError("invalid nonce")
        if not sig.startswith(VERSION + "="):
            raise AuthError("unsupported signature version")
        expected = hmac.new(_key(secret), string_to_sign(client, ts, nonce, method, path, body),
                            hashlib.sha256).hexdigest()
        # constant-time compare: the response time must not reveal how many leading characters were right
        if not hmac.compare_digest(expected, sig[len(VERSION) + 1:].lower()):
            raise AuthError("signature invalid")
        # only valid requests reach the cache, so nobody can fill it with garbage; the key includes the client,
        # so two clients cannot collide
        if not self.nonces.add(f"{client}:{nonce}", now):
            raise AuthError("nonce already used (replay)")
        return client, nonce


# ------------------------------------------------------------------ TLS
def cert_fingerprint(cert_path: Path) -> str:
    """SHA-256 fingerprint of the certificate, as MailRouter expects it (AA:BB:…).

    Computed over the DER encoding (like browsers and openssl do). Only the first certificate in the PEM file
    is used.
    """
    import ssl
    pem = Path(cert_path).read_text(encoding="ascii")
    der = ssl.PEM_cert_to_DER_cert(pem)
    h = hashlib.sha256(der).hexdigest().upper()
    return ":".join(h[i:i + 2] for i in range(0, len(h), 2))


def generate_certificate(cert_path: Path, key_path: Path, names: list[str] | None = None,
                         days: int = 3650) -> None:
    """Self-signed certificate (EC P-256) for the executor. MailRouter pins the fingerprint, so no CA is needed.

    `names` (DNS names or IP addresses) go into the subjectAltName, together with this machine's name,
    "localhost" and 127.0.0.1; the first name becomes the CN. Overwrites existing files; the private key is
    written unencrypted – the data folder's permissions protect it (see __main__.restrict_acl).
    """
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    host = socket.gethostname()
    names = list(dict.fromkeys([*(names or []), host, "localhost"]))      # de-duplicated, order kept
    alt: list = []
    for n in names:
        try:
            alt.append(x509.IPAddress(ipaddress.ip_address(n)))
        except ValueError:
            alt.append(x509.DNSName(n))
    alt.append(x509.IPAddress(ipaddress.ip_address("127.0.0.1")))
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0][:64]),
                         x509.NameAttribute(NameOID.ORGANIZATION_NAME, "MailRouter Executor")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))      # tolerate a client clock slightly behind
            .not_valid_after(now + dt.timedelta(days=days))
            .add_extension(x509.SubjectAlternativeName(alt), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(key, hashes.SHA256()))
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
