"""Private helper (underscore = not a stage, registry ignores it). Shared by `links` (finding
URLs) and `social` (matching response items to leads) so the regex has ONE home."""
import re

_IG = re.compile(r"instagram\.com/([a-zA-Z0-9_\.]+)")


def handle_from_url(url):
    m = _IG.search(url) if isinstance(url, str) else None
    if not m:
        return None
    return m.group(1).split("?")[0].strip("/").lower()


def identity(item):
    if not isinstance(item, dict):
        return None
    from_url = handle_from_url(item.get("inputUrl"))
    if from_url:
        return from_url
    raw_username = item.get("username")
    if isinstance(raw_username, str) and raw_username:
        return raw_username.split("?")[0].strip("/").lower()
    return None
