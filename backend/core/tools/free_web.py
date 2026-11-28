"""Free, self-hostable replacements for the paid web search and scraping APIs.

- Search: SearXNG (https://github.com/searxng/searxng), an open-source
  metasearch engine you run yourself. It returns results in the same shape
  the web search tool already uses for Tavily.
- Scraping: a built-in fetcher (httpx + BeautifulSoup) that returns data in
  the same shape as Firecrawl's /v1/scrape response.

The built-in scraper runs on the backend server rather than in a vendor's
cloud, so it refuses URLs that resolve to private, loopback, link-local or
otherwise reserved addresses, and re-checks every redirect hop.
"""

import asyncio
import ipaddress
import socket
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

USER_AGENT = "Mozilla/5.0 (compatible; KortixBot/1.0; +https://github.com/kortix-ai/suna)"
MAX_REDIRECTS = 5
MAX_BYTES = 5 * 1024 * 1024
DEFAULT_TIMEOUT = 30.0


class UnsafeURLError(ValueError):
    """The URL points somewhere the backend must not fetch."""


# --------------------------------------------------------------------------
# Search (SearXNG)
# --------------------------------------------------------------------------

async def searxng_search(base_url: str, query: str, num_results: int = 5,
                         include_images: bool = True,
                         timeout: float = DEFAULT_TIMEOUT,
                         transport: Optional[httpx.AsyncBaseTransport] = None) -> Dict[str, Any]:
    """Query a SearXNG instance and return a Tavily-shaped response.

    The instance must allow the JSON format (`search.formats: [html, json]`
    in its settings.yml).
    """
    endpoint = base_url.rstrip("/") + "/search"
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}

    async with httpx.AsyncClient(timeout=timeout, headers=headers, transport=transport) as client:
        async def _query(params: Dict[str, Any]) -> Dict[str, Any]:
            resp = await client.get(endpoint, params={"q": query, "format": "json", **params})
            resp.raise_for_status()
            return resp.json()

        web_task = _query({})
        img_task = _query({"categories": "images"}) if include_images else None
        if img_task is not None:
            web, images_raw = await asyncio.gather(web_task, img_task, return_exceptions=True)
            if isinstance(web, Exception):
                raise web
            if isinstance(images_raw, Exception):
                images_raw = {}
        else:
            web, images_raw = await web_task, {}

    results = [
        {
            "title": r.get("title", ""),
            "url": r.get("url", ""),
            "content": r.get("content", ""),
            "score": r.get("score", 0),
        }
        for r in web.get("results", [])
        if r.get("url")
    ][:num_results]

    answers = [a if isinstance(a, str) else a.get("answer", "") for a in web.get("answers", [])]
    answer = "\n".join(a for a in answers if a)

    images: List[str] = []
    for r in (images_raw or {}).get("results", []):
        src = r.get("img_src") or r.get("thumbnail_src")
        if src and src.startswith(("http://", "https://")):
            images.append(src)
        if len(images) >= num_results:
            break

    return {"query": query, "results": results, "answer": answer, "images": images}


async def searxng_image_search(base_url: str, query: str, num_results: int = 10,
                               timeout: float = DEFAULT_TIMEOUT,
                               transport: Optional[httpx.AsyncBaseTransport] = None) -> List[Dict[str, Any]]:
    """Image search via SearXNG, returning Serper-like image entries."""
    endpoint = base_url.rstrip("/") + "/search"
    async with httpx.AsyncClient(timeout=timeout, headers={"User-Agent": USER_AGENT}, transport=transport) as client:
        resp = await client.get(endpoint, params={"q": query, "format": "json", "categories": "images"})
        resp.raise_for_status()
        data = resp.json()

    images = []
    for r in data.get("results", []):
        src = r.get("img_src")
        if not src or not src.startswith(("http://", "https://")):
            continue
        width = height = None
        resolution = r.get("resolution") or ""
        if "x" in resolution:
            try:
                width, height = (int(v.strip()) for v in resolution.lower().split("x", 1))
            except ValueError:
                pass
        images.append({
            "title": r.get("title", ""),
            "imageUrl": src,
            "thumbnailUrl": r.get("thumbnail_src") or src,
            "source": r.get("source") or urlparse(r.get("url", "")).netloc,
            "link": r.get("url", ""),
            "imageWidth": width,
            "imageHeight": height,
        })
        if len(images) >= num_results:
            break
    return images


# --------------------------------------------------------------------------
# Scraping (built-in)
# --------------------------------------------------------------------------

def _ip_is_public(ip: ipaddress._BaseAddress) -> bool:
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
                or ip.is_reserved or ip.is_unspecified)


async def assert_public_url(url: str) -> None:
    """Raise UnsafeURLError unless `url` is http(s) and resolves only to public IPs."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise UnsafeURLError(f"Only http and https URLs can be scraped, not {parsed.scheme or 'none'}")
    host = parsed.hostname
    if not host:
        raise UnsafeURLError("URL has no host")

    try:
        literal = ipaddress.ip_address(host)
        addresses = [literal]
    except ValueError:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as e:
            raise UnsafeURLError(f"Could not resolve {host}: {e}") from e
        addresses = [ipaddress.ip_address(info[4][0]) for info in infos]

    for ip in addresses:
        if not _ip_is_public(ip):
            raise UnsafeURLError(f"Refusing to fetch {host}: it resolves to a non-public address ({ip})")


def html_to_markdown(html: str, base_url: str = "") -> Dict[str, str]:
    """Convert an HTML page to readable markdown-ish text. Returns title and markdown."""
    soup = BeautifulSoup(html, "html.parser")
    title = (soup.title.string or "").strip() if soup.title and soup.title.string else ""

    for tag in soup(["script", "style", "noscript", "svg", "iframe", "form", "nav", "footer", "header", "aside"]):
        tag.decompose()

    root = soup.find("main") or soup.find("article") or soup.body or soup
    lines: List[str] = []
    for el in root.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "pre", "blockquote", "td"]):
        # Skip elements nested in another collected element to avoid duplicates
        if el.find_parent(["p", "li", "pre", "blockquote", "td"]):
            continue
        for a in el.find_all("a", href=True):
            href = urljoin(base_url, a["href"])
            text = a.get_text(" ", strip=True)
            a.replace_with(f"[{text}]({href})" if text else href)
        text = el.get_text(" ", strip=True) if el.name != "pre" else el.get_text()
        if not text:
            continue
        if el.name.startswith("h"):
            lines.append("#" * int(el.name[1]) + " " + text)
        elif el.name == "li":
            lines.append("- " + text)
        elif el.name == "pre":
            lines.append("```\n" + text.strip("\n") + "\n```")
        elif el.name == "blockquote":
            lines.append("> " + text)
        else:
            lines.append(text)

    markdown = "\n\n".join(lines)
    if not markdown:
        markdown = root.get_text("\n", strip=True)
    return {"title": title, "markdown": markdown}


async def local_scrape(url: str, include_html: bool = False,
                       timeout: float = DEFAULT_TIMEOUT,
                       transport: Optional[httpx.AsyncBaseTransport] = None) -> Dict[str, Any]:
    """Fetch and convert a page. Returns a Firecrawl-shaped {"data": {...}} dict."""
    current = url
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False,
                                 headers={"User-Agent": USER_AGENT}, transport=transport) as client:
        for _ in range(MAX_REDIRECTS + 1):
            await assert_public_url(current)
            async with client.stream("GET", current) as resp:
                if resp.is_redirect and resp.headers.get("location"):
                    current = urljoin(current, resp.headers["location"])
                    continue
                resp.raise_for_status()
                chunks, size = [], 0
                async for chunk in resp.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_BYTES:
                        break
                    chunks.append(chunk)
                encoding = resp.encoding or "utf-8"
                content_type = resp.headers.get("content-type", "")
                status = resp.status_code
            break
        else:
            raise UnsafeURLError(f"Too many redirects (more than {MAX_REDIRECTS})")

    raw = b"".join(chunks).decode(encoding, errors="replace")
    if "html" in content_type or raw.lstrip()[:15].lower().startswith(("<!doctype", "<html")):
        converted = html_to_markdown(raw, current)
    else:
        converted = {"title": "", "markdown": raw}

    data: Dict[str, Any] = {
        "markdown": converted["markdown"],
        "metadata": {
            "title": converted["title"],
            "sourceURL": url,
            "url": current,
            "statusCode": status,
            "contentType": content_type,
        },
    }
    if include_html:
        data["html"] = raw
    return {"success": True, "data": data}


def firecrawl_configured(api_key: Optional[str], url: Optional[str]) -> bool:
    """Use Firecrawl when a key is set, or when FIRECRAWL_URL points at a self-hosted instance."""
    if api_key:
        return True
    return bool(url) and "api.firecrawl.dev" not in url
