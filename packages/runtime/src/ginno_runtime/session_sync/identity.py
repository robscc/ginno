"""设备身份：一把 EC P-256 密钥同时用于自签 TLS 证书和请求签名。

- ``device_id``  = 证书公钥（SPKI）的 SHA-256，跨地址变化稳定。
- ``fingerprint`` = 整张证书的 SHA-256，配对邀请里带上，发起端先核对再提交任何东西。
- Tailscale 只负责组网：监听地址取自 ``tailscale status --json``，绝不猜、不回退到全接口。
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import json
import logging
import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from .. import paths

SYNC_DIRNAME = "sync/v1"
INVITE_TTL_S = 300
CERT_DAYS = 3650


def sync_dir() -> Path:
    return paths.home() / SYNC_DIRNAME


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@dataclass
class Identity:
    name: str
    cert_pem: bytes
    key_pem: bytes
    device_id: str
    fingerprint: str
    directory: Path

    @property
    def short(self) -> str:
        return self.device_id[:12]

    def sign(self, data: bytes) -> str:
        key = serialization.load_pem_private_key(self.key_pem, password=None)
        return _b64(key.sign(data, ec.ECDSA(hashes.SHA256())))


def default_device_name() -> str:
    return (os.uname().nodename or "ginno").split(".")[0][:40] or "ginno"


def _write_private(path: Path, data: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def _key_matches(cert_pem: bytes, key_pem: bytes) -> bool:
    try:
        cert = _cert(cert_pem)
        key = serialization.load_pem_private_key(key_pem, password=None)
        return cert.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        ) == key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    except Exception:  # noqa: BLE001 — unreadable means "does not match"
        return False


def _generate(name: str) -> tuple[bytes, bytes]:
    """A fresh key and self-signed certificate for ``name``."""
    key = ec.generate_private_key(ec.SECP256R1())
    # The display name may be non-ASCII (hostnames often are); the certificate
    # only needs a stable, case-insensitive-unique ASCII label.
    cn = "".join(ch if ch.isascii() and ch.isalnum() else "-" for ch in name).strip("-") or "ginno"
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    now = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=5)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject).issuer_name(issuer)
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now).not_valid_after(now + datetime.timedelta(days=CERT_DAYS))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH,
                                              x509.oid.ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
        .sign(key, hashes.SHA256())
    )
    return (cert.public_bytes(serialization.Encoding.PEM),
            key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption()))


def load_identity() -> Identity:
    """Load (creating on first use) this device's key and self-signed cert.

    Creation runs under a process-wide lock file: two processes touching a
    brand-new home at once (a listener starting while a CLI runs) used to each
    generate a pair and interleave their writes, leaving a key that did not
    match the certificate. A mismatching pair that already exists is replaced
    as a whole — the device then has a new identity and must be re-paired.
    """
    import fcntl

    directory = sync_dir()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    cert_path, key_path = directory / "device.crt", directory / "device.key"
    name_path = directory / "device.name"
    fd = os.open(directory / "device.lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        name = (name_path.read_text(encoding="utf-8").strip()
                if name_path.exists() else default_device_name()) or default_device_name()
        pair = (cert_path.read_bytes(), key_path.read_bytes()) if cert_path.exists() and key_path.exists() else None
        if pair is None or not _key_matches(*pair):
            if pair is not None:
                _log().warning("session_sync identity key/cert mismatch: regenerating (re-pair this device)")
            pair = _generate(name)
            _write_private(key_path, pair[1], 0o600)
            _write_private(cert_path, pair[0], 0o600)
            _write_private(name_path, name.encode("utf-8"), 0o600)
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    cert_pem, key_pem = pair
    return Identity(
        name=name, cert_pem=cert_pem, key_pem=key_pem,
        device_id=device_id_of(cert_pem), fingerprint=fingerprint_of(cert_pem), directory=directory,
    )


def _log():
    return logging.getLogger("ginno.session_sync")


def _cert(cert_pem: bytes) -> x509.Certificate:
    return x509.load_pem_x509_certificate(cert_pem if isinstance(cert_pem, bytes) else cert_pem.encode())


def device_id_of(cert_pem: bytes) -> str:
    return hashlib.sha256(_cert(cert_pem).public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()


def fingerprint_of(cert_pem: bytes) -> str:
    return hashlib.sha256(_cert(cert_pem).public_bytes(serialization.Encoding.DER)).hexdigest()


def verify_signature(cert_pem: bytes, data: bytes, signature_b64: str) -> bool:
    try:
        _cert(cert_pem).public_key().verify(_unb64(signature_b64), data, ec.ECDSA(hashes.SHA256()))
        return True
    except Exception:  # noqa: BLE001 — 任何验签失败都只是「不通过」
        return False


def signed_text(device_id: str, ts: str, method: str, path: str, body_hash: str) -> bytes:
    return f"{device_id}\n{ts}\n{method}\n{path}\n{body_hash}".encode("utf-8")


def body_hash(body: bytes | None) -> str:
    return hashlib.sha256(body or b"").hexdigest()


def make_invite(identity: Identity, ip: str, port: int, *, ttl_s: int = INVITE_TTL_S,
                main_port: int | None = None) -> tuple[str, dict]:
    """``port`` is the temporary PAIRING port; ``main_port`` is the sync
    listener the joiner should reach afterwards (defaults to port - 1, the
    convention when nothing else is running)."""
    secret = _b64(os.urandom(32))
    invite = {"v": 1, "ip": ip, "port": port, "main_port": int(main_port or port - 1),
              "device_id": identity.device_id,
              "fingerprint": identity.fingerprint, "name": identity.name,
              "secret": secret, "exp": int(datetime.datetime.now().timestamp()) + ttl_s}
    return _b64(json.dumps(invite, ensure_ascii=False).encode("utf-8")), invite


def parse_invite(text: str) -> dict:
    try:
        data = json.loads(_unb64("".join(text.split())))  # tolerate line wraps when pasted
    except (ValueError, UnicodeDecodeError) as exc:  # binascii.Error is a ValueError
        raise ValueError("邀请码无法解析：请完整复制对方打印的那一行") from exc
    if not isinstance(data, dict) or data.get("v") != 1:
        raise ValueError("不认识的邀请码版本")
    for key in ("ip", "port", "device_id", "fingerprint", "secret", "exp"):  # main_port optional (older senders)
        if key not in data:
            raise ValueError("邀请码缺少字段")
    if int(data["exp"]) < int(datetime.datetime.now().timestamp()):
        raise ValueError("邀请码已过期，请让对方重新生成")
    return data


def tailscale_ipv4(binary: str | None = None, timeout: float = 6.0) -> str | None:
    """This node's Tailscale IPv4 from ``tailscale status --json`` (no shell)."""
    env = os.environ.get("GINNO_TS_BINARY")
    # An explicitly named binary is the ONLY one consulted: a deliberate
    # override must not silently fall back to whatever else is on the machine.
    candidates = [binary or env] if (binary or env) else [
        "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
        "/usr/local/bin/tailscale", "/opt/homebrew/bin/tailscale", "tailscale",
    ]
    for cand in candidates:
        if not cand:
            continue
        try:
            out = subprocess.run([cand, "status", "--json"], capture_output=True, timeout=timeout,
                                 check=True).stdout
            self_info = json.loads(out).get("Self") or {}
            for ip in self_info.get("TailscaleIPs") or []:
                if "." in ip:
                    return ip
            return None
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
    return None


def is_loopback(ip: str) -> bool:
    return ip.startswith("127.")


def write_trust_bundle(peers: list[dict]) -> Path:
    """One PEM file with every paired device's certificate, used as the mTLS
    trust anchors for the listener (rewritten atomically on every change)."""
    bundle = sync_dir() / "trusted-peers.pem"
    payload = b"".join(p["cert_pem"] if isinstance(p["cert_pem"], bytes) else p["cert_pem"].encode()
                       for p in peers if p.get("cert_pem"))
    fd, tmp = tempfile.mkstemp(dir=sync_dir(), prefix="trust-", suffix=".pem")
    try:
        os.write(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    os.replace(tmp, bundle)
    return bundle


def ssl_pair(identity: Identity):
    """(certfile, keyfile) for uvicorn/httpx — taken from THIS identity's own
    directory, not the process-wide home (a client may act as another home)."""
    directory = identity.directory
    return str(directory / "device.crt"), str(directory / "device.key")
