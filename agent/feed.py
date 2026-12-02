"""Pull newly seen jobs from the melbourne-tech-jobs /feed/jobs endpoint."""
import logging

import httpx

from agent.store import Store

CURSOR_KEY = "feed_cursor"
log = logging.getLogger("agent")


def still_open(feed_url: str, client: httpx.Client, job_id: str) -> bool | None:
    """True/False if melbourne-tech-jobs can tell whether the advert is still listed, None if it can't."""
    try:
        response = client.get(f"{feed_url.rstrip('/')}/{job_id}/open", timeout=60)
        if response.status_code in (404, 405):   # unknown job, or an older API without the check
            return None
        response.raise_for_status()
        value = response.json().get("open")
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        log.warning("open-advert check failed: %s", type(exc).__name__)
        return None
    return value if isinstance(value, bool) else None


def sync(store: Store, feed_url: str, client: httpx.Client, page_size: int = 200, max_pages: int = 50) -> int:
    """Fetch every job first seen since the stored cursor. Safe to re-run."""
    cursor = store.get_meta(CURSOR_KEY)
    total = 0
    for _ in range(max_pages):
        params = {"limit": page_size}
        if cursor:
            params.update(since=cursor["since"], after_id=cursor["after_id"])
        response = client.get(feed_url, params=params, timeout=30)
        response.raise_for_status()
        body = response.json()
        if body["items"]:
            total += store.save_jobs(body["items"])
        if body.get("next_cursor"):
            cursor = body["next_cursor"]
            # Advance only after the page is stored, so a crash re-fetches instead of skipping.
            store.set_meta(CURSOR_KEY, cursor)
        if not body.get("has_more"):
            break
    return total
