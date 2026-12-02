"""Fetch MMR from rankedkings.com's JSON API.

The page at https://rankedkings.com/mmr-checker submits to a JSON endpoint:
    GET https://api.rankedkings.com/lol-mmr/v2/check/{REGION}/{NAME}%23{TAG}/{QUEUE}/false

Response (200) on success:
    {"status": "SUCCESS", "mmr": 764, "lp": 14, "rank": "Bronze II (14 LP)",
     "tier": "BRONZE", "division": "II", "health": {...}, ...}

Response on lookup failure: 200 with empty body, or a non-SUCCESS status.
"""
from __future__ import annotations

import urllib.parse
from dataclasses import dataclass

import httpx

API_URL = "https://api.rankedkings.com/lol-mmr/v2/check/{region}/{riot_id}/{queue}/false"

# Map config queue_type strings → API queue codes
QUEUE_MAP = {
    "ranked solo": "RANKED_SOLO",
    "ranked flex": "RANKED_FLEX",
    "normal draft": "NORMAL_DRAFT",
    "swift play": "SWIFTPLAY",
    "swiftplay": "SWIFTPLAY",
    "aram": "ARAM",
}

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://rankedkings.com",
    "Referer": "https://rankedkings.com/",
}


@dataclass
class MMRResult:
    ok: bool
    mmr: int | None = None
    rank: str | None = None
    tier: str | None = None
    division: str | None = None
    lp: int | None = None
    actual_mmr: int | None = None
    actual_rank: str | None = None
    raw: dict | None = None
    error: str | None = None


def _queue_code(queue_type: str) -> str:
    key = queue_type.strip().lower()
    return QUEUE_MAP.get(key, queue_type.replace(" ", "_").upper())


def _build_url(summoner: dict, queue_type: str | None = None) -> str:
    riot_id = f"{summoner['name']}#{summoner['tag']}"
    return API_URL.format(
        region=summoner["region"],
        riot_id=urllib.parse.quote(riot_id, safe=""),
        queue=_queue_code(queue_type or summoner["queue_type"]),
    )


async def fetch_mmr(
    summoner: dict,
    client: httpx.AsyncClient | None = None,
    max_attempts: int = 8,
    poll_delay: float = 3.0,
    queue_type: str | None = None,
) -> MMRResult:
    """Fetch MMR; on HTTP 202 (queued) the API computes asynchronously, so retry."""
    import asyncio

    url = _build_url(summoner, queue_type=queue_type)
    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(headers=DEFAULT_HEADERS, timeout=30.0)
    try:
        last_status = None
        for attempt in range(max_attempts):
            try:
                r = await client.get(url)
            except httpx.TimeoutException:
                return MMRResult(ok=False, error="timeout")
            except httpx.HTTPError as e:
                return MMRResult(ok=False, error=f"http error: {e}")

            last_status = r.status_code
            if r.status_code == 202:
                # Queued — wait then retry.
                await asyncio.sleep(poll_delay)
                continue
            if r.status_code != 200:
                return MMRResult(ok=False, error=f"HTTP {r.status_code}")

            body = r.text.strip()
            if not body:
                return MMRResult(ok=False, error="empty response (summoner not found?)")
            try:
                data = r.json()
            except Exception as e:
                return MMRResult(ok=False, error=f"invalid json: {e}")
            if data.get("status") != "SUCCESS" or data.get("mmr") is None:
                return MMRResult(
                    ok=False,
                    error=f"status={data.get('status')!r}",
                    raw=data,
                )
            actual = (data.get("health") or {}).get("actual") or {}
            return MMRResult(
                ok=True,
                mmr=int(data["mmr"]),
                rank=data.get("rank"),
                tier=data.get("tier"),
                division=data.get("division"),
                lp=data.get("lp"),
                actual_mmr=actual.get("mmr"),
                actual_rank=actual.get("rank"),
                raw=data,
            )
        return MMRResult(
            ok=False,
            error=f"still queued after {max_attempts} attempts (last status {last_status})",
        )
    finally:
        if own_client:
            await client.aclose()


# Map our queue_type strings → blitz's league_lol dict keys.
BLITZ_QUEUE_KEY = {
    "ranked solo": "RANKED_SOLO_5x5",
    "ranked flex": "RANKED_FLEX_SR",
}


async def fetch_mmr_with_fallback(
    summoner: dict,
    rk_client: httpx.AsyncClient | None = None,
    blitz_client: httpx.AsyncClient | None = None,
    max_attempts: int = 8,
    poll_delay: float = 3.0,
    queue_type: str | None = None,
) -> MMRResult:
    """Try rankedkings first. If it fails (service down / no recent games /
    any other 400), fall back to a blitz.gg-derived numeric MMR from the
    latest snapshot of the matching queue. The synthesized MMRResult keeps
    actual_mmr / actual_rank empty since blitz doesn't compute a distinct
    "actual" — only the current rank."""
    effective_queue = queue_type or summoner["queue_type"]
    result = await fetch_mmr(
        summoner,
        client=rk_client,
        max_attempts=max_attempts,
        poll_delay=poll_delay,
        queue_type=effective_queue,
    )
    if result.ok:
        return result

    # Fall back to blitz unless the failure is a transport-level glitch we'd
    # rather retry later: timeout, httpx error, or a parse failure. Everything
    # else — "HTTP 400" (service down), "empty response", "status='NO_RANKED_GAMES'"
    # / "UNRANKED" / anything non-SUCCESS from the API — is rankedkings saying
    # "I don't have a rank for this queue," which is exactly when blitz's own
    # ranked snapshot is a reasonable substitute.
    err = (result.error or "").lower()
    is_transport = (
        "timeout" in err
        or err.startswith("http error:")
        or "invalid json" in err
    )
    if is_transport:
        return result

    from blitz_stats import BLITZ_HEADERS, fetch_blitz_rank_current

    blitz_queue_key = BLITZ_QUEUE_KEY.get(
        effective_queue.strip().lower(), "RANKED_FLEX_SR"
    )
    own = blitz_client is None
    if own:
        blitz_client = httpx.AsyncClient(headers=BLITZ_HEADERS, timeout=15.0)
    try:
        blitz = await fetch_blitz_rank_current(
            summoner, queue_key=blitz_queue_key, client=blitz_client
        )
    finally:
        if own:
            await blitz_client.aclose()

    if not blitz:
        # Both sources failed — return the original rankedkings error so the
        # UI can explain what happened.
        return result

    return MMRResult(
        ok=True,
        mmr=blitz["mmr"],
        rank=blitz["rank"],
        tier=blitz["tier"],
        division=blitz["division"],
        lp=blitz["lp"],
        actual_mmr=None,
        actual_rank=None,
        raw={
            "source": "blitz",
            "queue_type": effective_queue,
            **blitz,
            "rankedkings_error": result.error,
        },
        error=None,
    )
