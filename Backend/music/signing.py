import hashlib
import hmac
import time

LIFETIME = 6 * 3600


def sign(secret: str, track_id: str, exp: int) -> str:
    return hmac.new(secret.encode(), f"{track_id}:{exp}".encode(), hashlib.sha256).hexdigest()


def valid(secret: str, track_id: str, exp: int, sig: str) -> bool:
    if not secret or exp <= time.time():
        return False
    return hmac.compare_digest(sign(secret, track_id, exp).encode(), sig.encode())
