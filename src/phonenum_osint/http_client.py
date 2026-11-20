"""Shared HTTP client with rate limiting, retries, and robots.txt checking."""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import urlparse

import httpx
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from phonenum_osint.config import get_config

logger = logging.getLogger(__name__)

# Per-domain rate limiters: domain -> (lock, last_request_time)
_domain_locks: dict[str, asyncio.Lock] = {}
_domain_last_req: dict[str, float] = {}

# Robots.txt cache: domain -> set of disallowed paths (simplified)
_robots_cache: dict[str, set[str]] = {}
_robots_checked: set[str] = set()


def _get_user_agent() -> str:
    from phonenum_osint import __version__

    return f"phonenum-osint/{__version__} (+https://github.com/elchacal801/phonenum-osint)"


def _get_interval(domain: str) -> float:
    cfg = get_config()
    if "robokiller.com" in domain:
        return cfg.rate_limits.robokiller_interval
    if "freecnam.org" in domain:
        # Free community service: slower than everything else on purpose.
        return max(cfg.rate_limits.freecnam_interval, cfg.sources.freecnam.min_interval)
    return cfg.rate_limits.default_interval


async def _get_domain_lock(domain: str) -> asyncio.Lock:
    if domain not in _domain_locks:
        _domain_locks[domain] = asyncio.Lock()
    return _domain_locks[domain]


async def rate_limit(domain: str) -> None:
    lock = await _get_domain_lock(domain)
    interval = _get_interval(domain)
    async with lock:
        now = asyncio.get_running_loop().time()
        last = _domain_last_req.get(domain, 0.0)
        wait = interval - (now - last)
        if wait > 0:
            logger.debug("Rate limiting: sleeping %.1fs for %s", wait, domain)
            await asyncio.sleep(wait)
        _domain_last_req[domain] = asyncio.get_running_loop().time()


async def check_robots_txt(client: httpx.AsyncClient, url: str) -> bool:
    """Check if URL is allowed by robots.txt. Returns True if allowed."""
    parsed = urlparse(url)
    domain = parsed.netloc
    path = parsed.path

    if domain not in _robots_checked:
        _robots_checked.add(domain)
        try:
            robots_url = f"{parsed.scheme}://{domain}/robots.txt"
            resp = await client.get(robots_url, timeout=10)
            if resp.status_code == 200:
                disallowed = set()
                in_our_agent = False
                in_all_agents = False
                for line in resp.text.splitlines():
                    line = line.strip()
                    if line.lower().startswith("user-agent:"):
                        agent = line.split(":", 1)[1].strip().lower()
                        in_our_agent = "phonenum-osint" in agent
                        in_all_agents = agent == "*"
                    elif line.lower().startswith("disallow:") and (in_our_agent or in_all_agents):
                        disallowed_path = line.split(":", 1)[1].strip()
                        if disallowed_path:
                            disallowed.add(disallowed_path)
                _robots_cache[domain] = disallowed
                logger.debug("robots.txt for %s: %d disallowed paths", domain, len(disallowed))
            else:
                _robots_cache[domain] = set()
        except Exception:
            logger.warning("Could not fetch robots.txt for %s, assuming allowed", domain)
            _robots_cache[domain] = set()

    disallowed = _robots_cache.get(domain, set())
    for dp in disallowed:
        if path.startswith(dp):
            logger.warning("BLOCKED by robots.txt: %s (matches disallow %s)", url, dp)
            return False
    return True


def create_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        headers={"User-Agent": _get_user_agent()},
        follow_redirects=True,
        timeout=30.0,
    )


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=10),
    retry=retry_if_exception_type((httpx.TransportError, httpx.TimeoutException)),
)
async def fetch(client: httpx.AsyncClient, url: str, **kwargs) -> httpx.Response:
    domain = urlparse(url).netloc
    await rate_limit(domain)
    resp = await client.get(url, **kwargs)
    resp.raise_for_status()
    return resp


async def fetch_with_robots_check(
    client: httpx.AsyncClient, url: str, **kwargs
) -> httpx.Response | None:
    """Fetch URL, checking robots.txt first. Returns None if disallowed."""
    allowed = await check_robots_txt(client, url)
    if not allowed:
        return None
    return await fetch(client, url, **kwargs)
