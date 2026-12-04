"""HMAC signing for the marineradar.com Trends write API."""
import hashlib
import hmac


def site_signature(method: str, path_and_query: str, body: bytes, secret: str, now: int) -> str:
    """Header value for `x-mr-signature`: `t=<now>,v1=<hex HMAC-SHA256>`.

    The MAC covers `<now>.<METHOD>.<path and query>.` followed by the raw body bytes.
    `path_and_query` must be exactly what is sent on the wire.
    """
    mac = hmac.new(secret.encode(), f"{int(now)}.{method.upper()}.{path_and_query}.".encode(), hashlib.sha256)
    mac.update(body)
    return f"t={int(now)},v1={mac.hexdigest()}"
