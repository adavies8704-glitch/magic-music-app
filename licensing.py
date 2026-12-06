import base64
import hashlib
import hmac

PREFIX = "MUSIC"
_SECRET = b"change-this-secret-2f9a8c1d4b6e7f0a9c2d5e8b1a4f7c3d"


def _b32(data: bytes) -> str:
    return base64.b32encode(data).decode("ascii").rstrip("=")


def _sig(serial: str) -> str:
    digest = hmac.new(_SECRET, serial.encode("ascii"), hashlib.sha256).digest()
    return _b32(digest)[:13]


def generate(serial: str) -> str:
    serial = serial.strip().upper()
    body = _sig(serial)
    return f"{PREFIX}-{serial}-{body[:4]}-{body[4:8]}-{body[8:13]}"


def validate(code: str) -> bool:
    if not code:
        return False
    parts = code.strip().upper().split("-")
    if len(parts) != 5 or parts[0] != PREFIX:
        return False
    serial = parts[1]
    body = parts[2] + parts[3] + parts[4]
    return hmac.compare_digest(body, _sig(serial))