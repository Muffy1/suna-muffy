"""Tests for the free (SearXNG / built-in scraper) web search backends."""

import ipaddress

import httpx
import pytest

from core.tools import free_web
from core.tools.free_web import (
    UnsafeURLError,
    assert_public_url,
    firecrawl_configured,
    html_to_markdown,
    local_scrape,
    searxng_image_search,
    searxng_search,
)


SEARXNG_WEB = {
    "results": [
        {"title": "Kortix", "url": "https://kortix.com/", "content": "AI agents", "score": 2.5},
        {"title": "No URL entry", "content": "dropped"},
        {"title": "Suna", "url": "https://github.com/kortix-ai/suna", "content": "Open source", "score": 1.0},
    ],
    "answers": ["Kortix builds AI agents"],
}
SEARXNG_IMAGES = {
    "results": [
        {"title": "logo", "url": "https://kortix.com/", "img_src": "https://kortix.com/logo.png",
         "thumbnail_src": "https://kortix.com/logo_t.png", "resolution": "640 x 480"},
        {"title": "bad", "img_src": "data:image/png;base64,AAAA"},
    ]
}


def searxng_transport(requests: list) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.url.path == "/search"
        assert request.url.params["format"] == "json"
        if request.url.params.get("categories") == "images":
            return httpx.Response(200, json=SEARXNG_IMAGES)
        return httpx.Response(200, json=SEARXNG_WEB)
    return httpx.MockTransport(handler)


async def test_searxng_search_returns_tavily_shape():
    seen = []
    out = await searxng_search("http://searxng:8080/", "kortix", num_results=5,
                               transport=searxng_transport(seen))
    assert [r["url"] for r in out["results"]] == ["https://kortix.com/", "https://github.com/kortix-ai/suna"]
    assert out["results"][0] == {"title": "Kortix", "url": "https://kortix.com/", "content": "AI agents", "score": 2.5}
    assert out["answer"] == "Kortix builds AI agents"
    assert out["images"] == ["https://kortix.com/logo.png"]  # data: URIs are dropped
    assert {r.url.params.get("q") for r in seen} == {"kortix"}
    assert str(seen[0].url).startswith("http://searxng:8080/search")


async def test_searxng_search_respects_num_results():
    out = await searxng_search("http://s", "q", num_results=1, include_images=False,
                               transport=searxng_transport([]))
    assert len(out["results"]) == 1
    assert out["images"] == []


async def test_searxng_image_search_returns_serper_shape():
    imgs = await searxng_image_search("http://s", "logo", transport=searxng_transport([]))
    assert imgs == [{
        "title": "logo",
        "imageUrl": "https://kortix.com/logo.png",
        "thumbnailUrl": "https://kortix.com/logo_t.png",
        "source": "kortix.com",
        "link": "https://kortix.com/",
        "imageWidth": 640,
        "imageHeight": 480,
    }]


def test_html_to_markdown_extracts_content_and_drops_chrome():
    html = """<html><head><title>Hello Page</title><script>var x=1</script></head>
    <body><nav>Menu stuff</nav><main>
      <h1>Main Title</h1><p>First <a href="/docs">docs link</a> here.</p>
      <ul><li>one</li><li>two</li></ul><pre>code  block</pre>
    </main><footer>Footer text</footer></body></html>"""
    out = html_to_markdown(html, "https://example.com/page")
    assert out["title"] == "Hello Page"
    md = out["markdown"]
    assert "# Main Title" in md
    assert "[docs link](https://example.com/docs)" in md
    assert "- one" in md and "- two" in md
    assert "```\ncode  block\n```" in md
    assert "Menu stuff" not in md and "Footer text" not in md and "var x" not in md


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/",
    "http://localhost:6379/",
    "http://10.0.0.5/admin",
    "http://192.168.1.1/",
    "http://169.254.169.254/latest/meta-data/",  # cloud metadata
    "http://[::1]/",
    "http://0.0.0.0/",
    "file:///etc/passwd",
    "ftp://example.com/x",
])
async def test_assert_public_url_rejects_internal_targets(url):
    with pytest.raises(UnsafeURLError):
        await assert_public_url(url)


async def test_assert_public_url_allows_public_ip():
    await assert_public_url("http://93.184.215.14/")  # literal public IP, no DNS needed


async def test_local_scrape_converts_page(monkeypatch):
    async def allow(url):  # skip DNS in tests; the guard itself is tested above
        return None
    monkeypatch.setattr(free_web, "assert_public_url", allow)

    def handler(request):
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"},
                              text="<html><head><title>T</title></head><body><p>Body text</p></body></html>")
    out = await local_scrape("https://example.com/", include_html=True, transport=httpx.MockTransport(handler))
    assert out["success"] is True
    assert out["data"]["markdown"] == "Body text"
    assert out["data"]["metadata"]["title"] == "T"
    assert out["data"]["metadata"]["statusCode"] == 200
    assert "<p>Body text</p>" in out["data"]["html"]


async def test_local_scrape_rechecks_every_redirect(monkeypatch):
    checked = []

    async def guard(url):
        checked.append(url)
        if "169.254.169.254" in url:
            raise UnsafeURLError("blocked")
    monkeypatch.setattr(free_web, "assert_public_url", guard)

    def handler(request):
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})
    with pytest.raises(UnsafeURLError):
        await local_scrape("https://example.com/redirect", transport=httpx.MockTransport(handler))
    assert checked == ["https://example.com/redirect", "http://169.254.169.254/latest/meta-data/"]


async def test_local_scrape_stops_redirect_loops(monkeypatch):
    async def allow(url):
        return None
    monkeypatch.setattr(free_web, "assert_public_url", allow)

    def handler(request):
        return httpx.Response(302, headers={"location": "https://example.com/loop"})
    with pytest.raises(UnsafeURLError, match="Too many redirects"):
        await local_scrape("https://example.com/loop", transport=httpx.MockTransport(handler))


def test_firecrawl_configured():
    assert firecrawl_configured("fc-key", "https://api.firecrawl.dev")
    assert not firecrawl_configured(None, "https://api.firecrawl.dev")
    assert firecrawl_configured(None, "http://firecrawl:3002")  # self-hosted, no key
    assert not firecrawl_configured(None, None)


def test_private_ip_detection():
    assert not free_web._ip_is_public(ipaddress.ip_address("172.17.0.1"))
    assert free_web._ip_is_public(ipaddress.ip_address("1.1.1.1"))
