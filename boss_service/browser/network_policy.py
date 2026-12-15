"""First-party BOSS resource policy, independent of the browser runtime."""
from urllib.parse import urlsplit


def trusted_document(url):
    try:
        value = urlsplit(url)
        return (value.scheme == "https" and value.hostname in ("www.zhipin.com", "zhipin.com")
                and value.port in (None, 443) and not value.username and not value.password)
    except (TypeError, ValueError):
        return False


def allowed_resource(url, *, websocket=False):
    try:
        value = urlsplit(url)
        host = value.hostname or ""
        return (value.scheme == ("wss" if websocket else "https")
                and value.port in (None, 443) and not value.username and not value.password
                and (host == "img.bosszhipin.com" or any(
                    host == suffix or host.endswith("." + suffix)
                    for suffix in ("zhipin.com", "zpstatic.com"))))
    except (TypeError, ValueError):
        return False
