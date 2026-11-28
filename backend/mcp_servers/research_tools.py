"""Research MCP server: free, keyless scholarly and web research tools.

Gives Kortix agents a research toolkit without paid APIs:

  arxiv_search       arXiv preprints                (export.arxiv.org, no key)
  openalex_search    250M+ scholarly works          (api.openalex.org, no key)
  openalex_work      one work: citations, references, open-access link
  crossref_doi       authoritative metadata for a DOI (api.crossref.org, no key)
  wikipedia_summary  encyclopedic background        (Wikipedia REST API)
  web_search         the web via your SearXNG        (SEARXNG_URL)
  fetch_page         read a web page as markdown    (built-in scraper; refuses
                     private/internal addresses)

    uv run python mcp_servers/research_tools.py      # http://127.0.0.1:8766/mcp
    uv run python scripts/doctor.py --only mcp --mcp-url http://127.0.0.1:8766/mcp

Set OPENALEX_EMAIL / CROSSREF_EMAIL to join those APIs' faster "polite pool"
(still free). The agent template backend/agent_templates/research_assistant.json
uses this server.
"""

import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

USER_AGENT = "KortixResearch/1.0 (+https://github.com/kortix-ai/suna)"
TIMEOUT = 30.0
ATOM = {"a": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}


def _client(transport: Optional[httpx.AsyncBaseTransport] = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=TIMEOUT, headers={"User-Agent": USER_AGENT},
                             transport=transport, follow_redirects=True)


def _clamp(n: int, lo: int = 1, hi: int = 25) -> int:
    return max(lo, min(int(n), hi))


# ------------------------------------------------------------------ arXiv ---

async def arxiv_search_impl(query: str, max_results: int = 5, sort_by: str = "relevance",
                            transport=None) -> List[Dict[str, Any]]:
    sort = {"relevance": "relevance", "date": "submittedDate", "updated": "lastUpdatedDate"}.get(sort_by, "relevance")
    params = {"search_query": f"all:{query}", "start": 0, "max_results": _clamp(max_results),
              "sortBy": sort, "sortOrder": "descending"}
    async with _client(transport) as c:
        r = await c.get("https://export.arxiv.org/api/query", params=params)
        r.raise_for_status()
    root = ET.fromstring(r.text)
    out = []
    for e in root.findall("a:entry", ATOM):
        pdf = next((l.get("href") for l in e.findall("a:link", ATOM) if l.get("title") == "pdf"), None)
        out.append({
            "id": (e.findtext("a:id", "", ATOM) or "").rsplit("/abs/", 1)[-1],
            "title": " ".join((e.findtext("a:title", "", ATOM) or "").split()),
            "authors": [a.findtext("a:name", "", ATOM) for a in e.findall("a:author", ATOM)],
            "published": (e.findtext("a:published", "", ATOM) or "")[:10],
            "summary": " ".join((e.findtext("a:summary", "", ATOM) or "").split()),
            "categories": [c.get("term") for c in e.findall("a:category", ATOM)],
            "pdf_url": pdf,
            "url": e.findtext("a:id", "", ATOM),
        })
    return out


# --------------------------------------------------------------- OpenAlex ---

def _openalex_params() -> Dict[str, str]:
    email = os.getenv("OPENALEX_EMAIL")
    return {"mailto": email} if email else {}


def _abstract_from_index(inv: Optional[Dict[str, List[int]]]) -> str:
    """OpenAlex ships abstracts as an inverted index; rebuild the text."""
    if not inv:
        return ""
    positions = {p: w for w, ps in inv.items() for p in ps}
    return " ".join(positions[i] for i in sorted(positions))


def _summarize_work(w: Dict[str, Any]) -> Dict[str, Any]:
    oa = w.get("open_access") or {}
    loc = w.get("primary_location") or {}
    return {
        "id": (w.get("id") or "").rsplit("/", 1)[-1],
        "title": w.get("display_name") or w.get("title"),
        "year": w.get("publication_year"),
        "doi": w.get("doi"),
        "venue": ((loc.get("source") or {}).get("display_name")),
        "authors": [a.get("author", {}).get("display_name") for a in (w.get("authorships") or [])][:10],
        "cited_by_count": w.get("cited_by_count"),
        "open_access_url": oa.get("oa_url"),
        "abstract": _abstract_from_index(w.get("abstract_inverted_index"))[:2000],
    }


async def openalex_search_impl(query: str, max_results: int = 5, from_year: Optional[int] = None,
                               sort: str = "relevance", transport=None) -> List[Dict[str, Any]]:
    params = {"search": query, "per-page": _clamp(max_results), **_openalex_params()}
    if from_year:
        params["filter"] = f"from_publication_date:{int(from_year)}-01-01"
    if sort == "citations":
        params["sort"] = "cited_by_count:desc"
    async with _client(transport) as c:
        r = await c.get("https://api.openalex.org/works", params=params)
        r.raise_for_status()
    return [_summarize_work(w) for w in r.json().get("results", [])]


async def openalex_work_impl(work: str, transport=None) -> Dict[str, Any]:
    key = work.strip()
    if key.lower().startswith("10."):
        key = f"doi:{key}"
    elif "doi.org/" in key:
        key = "doi:" + key.split("doi.org/", 1)[1]
    async with _client(transport) as c:
        r = await c.get(f"https://api.openalex.org/works/{quote(key, safe=':/')}", params=_openalex_params())
        r.raise_for_status()
    w = r.json()
    out = _summarize_work(w)
    out["referenced_works"] = [u.rsplit("/", 1)[-1] for u in (w.get("referenced_works") or [])][:50]
    out["concepts"] = [c.get("display_name") for c in (w.get("concepts") or [])][:10]
    return out


# --------------------------------------------------------------- Crossref ---

async def crossref_doi_impl(doi: str, transport=None) -> Dict[str, Any]:
    doi = doi.strip().removeprefix("https://doi.org/").removeprefix("doi:")
    params = {"mailto": os.getenv("CROSSREF_EMAIL")} if os.getenv("CROSSREF_EMAIL") else {}
    async with _client(transport) as c:
        r = await c.get(f"https://api.crossref.org/works/{quote(doi, safe='/')}", params=params)
        r.raise_for_status()
    m = r.json().get("message", {})
    date = (m.get("issued") or {}).get("date-parts", [[None]])[0]
    return {
        "doi": m.get("DOI"),
        "title": (m.get("title") or [None])[0],
        "authors": [" ".join(filter(None, [a.get("given"), a.get("family")])) for a in m.get("author", [])][:15],
        "container": (m.get("container-title") or [None])[0],
        "publisher": m.get("publisher"),
        "type": m.get("type"),
        "issued": "-".join(str(p) for p in date if p),
        "references_count": m.get("references-count"),
        "cited_by_count": m.get("is-referenced-by-count"),
        "url": m.get("URL"),
    }


# -------------------------------------------------------------- Wikipedia ---

async def wikipedia_summary_impl(title: str, lang: str = "en", transport=None) -> Dict[str, Any]:
    lang = lang if lang.isalpha() and len(lang) <= 3 else "en"
    async with _client(transport) as c:
        r = await c.get(f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/{quote(title.replace(' ', '_'))}")
        if r.status_code == 404:
            return {"title": title, "found": False}
        r.raise_for_status()
    d = r.json()
    return {
        "title": d.get("title"), "found": True, "description": d.get("description"),
        "extract": d.get("extract"),
        "url": ((d.get("content_urls") or {}).get("desktop") or {}).get("page"),
    }


# ------------------------------------------------------------- MCP server ---

def build_server():
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("kortix-research-tools", host=os.getenv("MCP_HOST", "127.0.0.1"),
                  port=int(os.getenv("MCP_PORT", "8766")))

    @mcp.tool()
    async def arxiv_search(query: str, max_results: int = 5, sort_by: str = "relevance") -> List[Dict[str, Any]]:
        """Search arXiv preprints. sort_by: relevance, date (newest first) or updated.
        Returns id, title, authors, published date, abstract, categories and PDF link."""
        return await arxiv_search_impl(query, max_results, sort_by)

    @mcp.tool()
    async def openalex_search(query: str, max_results: int = 5, from_year: Optional[int] = None,
                              sort: str = "relevance") -> List[Dict[str, Any]]:
        """Search 250M+ scholarly works across all fields (OpenAlex). sort: relevance or citations.
        from_year limits to works published that year or later. Returns title, year, DOI, venue,
        authors, citation count, open-access URL and abstract."""
        return await openalex_search_impl(query, max_results, from_year, sort)

    @mcp.tool()
    async def openalex_work(work: str) -> Dict[str, Any]:
        """Details for one work by OpenAlex ID (e.g. W2741809807) or DOI: citations,
        referenced works (to follow the citation graph), concepts and open-access link."""
        return await openalex_work_impl(work)

    @mcp.tool()
    async def crossref_doi(doi: str) -> Dict[str, Any]:
        """Authoritative publisher metadata for a DOI (Crossref): title, authors, journal,
        publisher, date, reference and citation counts. Use it to verify citations."""
        return await crossref_doi_impl(doi)

    @mcp.tool()
    async def wikipedia_summary(title: str, lang: str = "en") -> Dict[str, Any]:
        """Short encyclopedic summary of a topic from Wikipedia, for background and definitions."""
        return await wikipedia_summary_impl(title, lang)

    @mcp.tool()
    async def web_search(query: str, max_results: int = 8) -> Dict[str, Any]:
        """Search the web through the self-hosted SearXNG instance (SEARXNG_URL)."""
        from core.tools.free_web import searxng_search
        base = os.getenv("SEARXNG_URL")
        if not base:
            return {"error": "SEARXNG_URL is not set for the research server"}
        return await searxng_search(base, query, _clamp(max_results), include_images=False)

    @mcp.tool()
    async def fetch_page(url: str, max_chars: int = 20000) -> Dict[str, Any]:
        """Read a public web page as markdown (title, text). Private and internal
        addresses are refused."""
        from core.tools.free_web import local_scrape
        data = (await local_scrape(url))["data"]
        text = data["markdown"]
        limit = _clamp(max_chars, 500, 100000)
        return {"title": data["metadata"].get("title"), "url": data["metadata"].get("url"),
                "text": text[:limit], "truncated": len(text) > limit}

    return mcp


if __name__ == "__main__":
    build_server().run(transport="streamable-http")
