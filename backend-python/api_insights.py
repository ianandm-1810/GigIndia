from __future__ import annotations

import asyncio
import os
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter()
CACHE_TTL = 300
cache = None
cached_until = 0.0
last_refresh = 0.0
inflight = None
linkedin_inflight = None


async def fetch_json(url, headers=None):
    async with httpx.AsyncClient(timeout=8, follow_redirects=True) as client:
        result = await client.get(url, headers={"Accept": "application/json", **(headers or {})})
        result.raise_for_status()
        return result.json()


def is_web(url):
    return isinstance(url, str) and url.startswith(("https://", "http://"))


async def hacker_news():
    ids = await fetch_json("https://hacker-news.firebaseio.com/v0/topstories.json")
    async def one(item_id):
        try: return await fetch_json(f"https://hacker-news.firebaseio.com/v0/item/{item_id}.json")
        except Exception: return None
    rows = await asyncio.gather(*(one(x) for x in (ids or [])[:8]))
    return [{"id": f"hn-{row['id']}", "title": row["title"], "url": row["url"], "source": "Hacker News", "publishedAt": datetime.fromtimestamp(row["time"], timezone.utc).isoformat().replace("+00:00", "Z") if row.get("time") else None, "commentsUrl": f"https://news.ycombinator.com/item?id={row['id']}", "points": int(row.get("score") or 0)} for row in rows if row and row.get("type") == "story" and row.get("title") and is_web(row.get("url"))]


async def dev_articles(tag):
    params = urlencode({"tag": tag, "per_page": 8, "top": 7})
    rows = await fetch_json(f"https://dev.to/api/articles?{params}", {"Accept": "application/vnd.forem.api-v1+json", "User-Agent": "GIG-INDIA-Tech-Pulse/1.0"})
    return [{"id": f"devto-{tag}-{x.get('id')}", "title": x.get("title"), "description": x.get("description") or "", "url": x.get("url"), "source": "DEV Community", "publishedAt": x.get("published_at") or x.get("edited_at"), "author": (x.get("user") or {}).get("name") or "", "reactions": int(x.get("public_reactions_count") or 0), "commentsUrl": x.get("url")} for x in (rows or []) if x.get("title") and is_web(x.get("url"))]


async def luma_events():
    key = os.getenv("LUMA_API_KEY", "").strip()
    if not key: return {"configured": False, "available": False, "events": []}
    now = datetime.now(timezone.utc); params = {"after": now.isoformat(), "before": (now + timedelta(days=120)).isoformat(), "pagination_limit": 50, "sort_column": "start_at", "sort_direction": "asc", "status": "approved", "platforms": ["luma", "external"], "access": ["manage", "view"]}
    query = urlencode(params, doseq=True)
    payload = await fetch_json(f"https://public-api.luma.com/v1/calendars/events/list?{query}", {"x-luma-api-key": key})
    data = payload.get("data", payload) if isinstance(payload, dict) else {}; entries = data.get("entries", data.get("events", data.get("items", []))) or []
    output = []
    for row in entries:
        event = row.get("event", row) if isinstance(row, dict) else {}; ident = event.get("api_id") or event.get("id") or event.get("event_id") or event.get("url_slug")
        url = event.get("url") or event.get("event_url") or event.get("external_url") or event.get("luma_url") or (f"https://luma.com/{event['url_slug']}" if event.get("url_slug") else f"https://luma.com/event/{ident}" if ident else "")
        start = event.get("start_at") or event.get("startAt") or event.get("start_time")
        if not is_web(url) or not start: continue
        loc = event.get("geo_address_info") or event.get("location") or {}; location = loc if isinstance(loc, str) else ", ".join(str(loc.get(k)) for k in ("venue", "city", "region", "country") if loc.get(k)) or ("Online" if event.get("meeting_url") else "")
        output.append({"id": f"luma-{ident or url}", "title": event.get("name") or event.get("title") or "Upcoming tech event", "description": " ".join(str(event.get("description") or event.get("description_md") or "").split())[:240], "url": url, "source": "Devpost" if "devpost.com" in url else "Luma", "startsAt": start, "location": location[:100], "publishedAt": None})
    return {"configured": True, "available": True, "events": output[:15]}


async def linkedin_posts():
    token = os.getenv("LINKEDIN_ACCESS_TOKEN", "").strip(); version = os.getenv("LINKEDIN_API_VERSION", "").strip(); orgs = [x.strip() for x in os.getenv("LINKEDIN_ORGANIZATION_URNS", "").split(",") if x.strip()][:3]
    if not token or not version or not orgs: return {"configured": False, "available": False, "posts": []}
    async def one(org):
        url = "https://api.linkedin.com/rest/posts?" + urlencode({"q": "author", "author": org, "count": 10, "sortBy": "LAST_MODIFIED"})
        return await fetch_json(url, {"Authorization": f"Bearer {token}", "X-Restli-Protocol-Version": "2.0.0", "Linkedin-Version": version})
    results = await asyncio.gather(*(one(org) for org in orgs), return_exceptions=True)
    posts = []
    for value in results:
        if isinstance(value, Exception): continue
        for post in value.get("elements", []):
            text = " ".join(str(post.get("commentary") or (post.get("content") or {}).get("article", {}).get("title") or (post.get("content") or {}).get("media", {}).get("title") or "").split())[:420]
            ident = post.get("id") or post.get("urn"); url = post.get("permalink") or post.get("shareUrl") or post.get("url") or (f"https://www.linkedin.com/feed/update/{ident}" if ident else "")
            if is_web(url): posts.append({"id": f"linkedin-{ident or post.get('createdAt') or text}", "title": text[:150] or "LinkedIn technology update", "description": text if len(text) > 150 else "", "url": url, "source": "LinkedIn", "author": "Authorized LinkedIn organization", "publishedAt": post.get("createdAt") or post.get("lastModifiedAt"), "commentsUrl": ""})
    posts.sort(key=lambda item: str(item.get("publishedAt") or ""), reverse=True)
    return {"configured": True, "available": bool(results and any(not isinstance(x, Exception) for x in results)), "posts": posts[:15]}


async def tech_trends():
    today = datetime.now(timezone.utc); start = (today - timedelta(days=30)).date().isoformat(); prev = (today - timedelta(days=60)).date().isoformat()
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "GIG-INDIA-Tech-Pulse/1.0"}
    async def search(query):
        return await fetch_json("https://api.github.com/search/repositories?" + urlencode({"q": query, "sort": "stars", "order": "desc", "per_page": 30}), headers)
    current, previous = await asyncio.gather(search(f"created:>{start}"), search(f"created:>{prev} created:<{start}"))
    repos, old = current.get("items", []), previous.get("items", [])
    fields = [("AI & machine learning", ["ai", "machine-learning", "deep-learning", "llm", "generative-ai"]), ("Web & apps", ["web", "web-development", "react", "nextjs", "frontend", "javascript", "typescript"]), ("Cloud & developer tools", ["cloud", "devops", "kubernetes", "docker", "developer-tools", "cli"]), ("Cybersecurity", ["security", "cybersecurity", "infosec"]), ("Data & databases", ["data-science", "data-engineering", "database", "analytics"])]
    def count(rows, terms):
        return sum(any(t in " ".join(str(x or "") for x in [r.get("name"), r.get("description"), r.get("language"), *(r.get("topics") or [])]).lower() for t in terms) for r in rows)
    categories = [{"name": name, "count": count(repos, terms), "previousCount": count(old, terms), "change": count(repos, terms)-count(old, terms)} for name, terms in fields]
    langs = {}
    for repo in repos:
        if repo.get("language"): langs[repo["language"]] = langs.get(repo["language"], 0)+1
    return {"windowDays": 30, "sampleSize": len(repos), "previousSampleSize": len(old), "categories": categories, "languages": [{"name": name, "count": value} for name, value in sorted(langs.items(), key=lambda item: -item[1])[:5]], "repositories": [{"id": r.get("id"), "name": r.get("full_name"), "description": r.get("description") or "No description provided", "language": r.get("language") or "Not specified", "stars": int(r.get("stargazers_count") or 0), "url": r.get("html_url"), "createdAt": r.get("created_at")} for r in repos[:20] if is_web(r.get("html_url"))]}


async def build_feed():
    hn, tech, hack, luma, trends = await asyncio.gather(hacker_news(), dev_articles("technology"), dev_articles("hackathon"), luma_events(), tech_trends(), return_exceptions=True)
    val = lambda item, fallback: item if not isinstance(item, Exception) else fallback
    articles = sorted([*val(hn, []), *val(tech, [])], key=lambda x: x.get("publishedAt") or "", reverse=True)[:15]
    luma_data = val(luma, {"configured": bool(os.getenv("LUMA_API_KEY")), "available": False, "events": []})
    hacks = sorted(val(hack, []), key=lambda x: x.get("publishedAt") or "", reverse=True)
    hackathons = [*luma_data.get("events", []), *hacks][:15]
    trend_data = val(trends, None)
    return {"generatedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"), "refreshIntervalMs": CACHE_TTL*1000, "articles": articles, "hackathons": hackathons, "trends": trend_data,
        "sources": [{"key": "hacker-news", "name": "Hacker News", "url": "https://news.ycombinator.com/", "available": not isinstance(hn, Exception)}, {"key": "devto", "name": "DEV Community", "url": "https://dev.to/", "available": not isinstance(tech, Exception)}, {"key": "devto-hackathons", "name": "DEV Community · Hackathon", "url": "https://dev.to/t/hackathon", "available": not isinstance(hack, Exception)}, {"key": "luma", "name": "Luma calendar", "url": "https://luma.com/discover", "configured": luma_data.get("configured", False), "available": luma_data.get("available", False)}, {"key": "github", "name": "GitHub public repositories", "url": "https://github.com/trending", "available": not isinstance(trends, Exception)}, {"key": "devpost", "name": "Devpost hackathons", "url": "https://devpost.com/hackathons", "available": True}]}


@router.get("/insights")
async def get_insights(request: Request):
    global cache, cached_until, last_refresh, inflight, linkedin_inflight
    manual = request.query_params.get("refresh") == "1"; now = time.monotonic()
    refresh_due = cache is None or (manual and now - last_refresh >= 60) or (now >= cached_until and not manual)
    if refresh_due:
        if inflight is None:
            last_refresh = now
            async def refresh():
                global cache, cached_until
                previous = cache
                value = await build_feed(); fresh = bool(value["articles"] or value["hackathons"] or (value.get("trends") or {}).get("sampleSize"))
                if fresh or cache is None: cache = value
                cached_until = time.monotonic() + (CACHE_TTL if fresh else 60)
                return value if fresh or previous is None else {**previous, "sources": value["sources"], "isStale": True}
            inflight = asyncio.create_task(refresh())
        try: feed = await inflight
        finally:
            if inflight and inflight.done(): inflight = None
    else: feed = cache
    if linkedin_inflight is None: linkedin_inflight = asyncio.create_task(linkedin_posts())
    try: linked = await linkedin_inflight
    except Exception: linked = {"configured": bool(os.getenv("LINKEDIN_ACCESS_TOKEN") and os.getenv("LINKEDIN_API_VERSION") and os.getenv("LINKEDIN_ORGANIZATION_URNS")), "available": False, "posts": []}
    finally:
        if linkedin_inflight and linkedin_inflight.done(): linkedin_inflight = None
    value = {**feed, "linkedinPosts": linked["posts"], "sources": [*feed["sources"], {"key": "linkedin", "name": "LinkedIn organization posts", "url": "https://www.linkedin.com/search/results/content/?keywords=technology", "configured": linked["configured"], "available": linked["available"]}]}
    headers = {"Cache-Control": "no-store" if manual or linked["configured"] else "public, max-age=60" if feed.get("isStale") else "public, max-age=300"}
    return JSONResponse(value, headers=headers)

