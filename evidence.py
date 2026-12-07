"""
Evidence gathered by code (not by the model) before research:
- AskNews: latest news articles (1 API call per question, free tier allows 1 call per 10s).
- Prediction markets: Kalshi, Polymarket and Manifold prices for matching markets.

Every source is optional and failures are swallowed (each question's log records what
every source returned): missing evidence must never stop a forecast. Using public forecasts
from other platforms is explicitly allowed by the FutureEval rules. There is no Metaculus
lookup: the API showed this account no community predictions, so it never found anything
(removed 7 Dec 2026).
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from datetime import datetime, timezone

import requests
from forecasting_tools import MetaculusQuestion, clean_indents

from claude_code_llm import ClaudeCodeLlm

logger = logging.getLogger(__name__)

HTTP_TIMEOUT = 20
_asknews_lock = asyncio.Lock()
_asknews_last_call = 0.0


async def make_search_queries(question: MetaculusQuestion) -> list[str]:
    """Two or three short keyword queries for market and news search."""
    llm = ClaudeCodeLlm(model="haiku", effort=None, purpose="queries", allowed_tries=1)
    prompt = clean_indents(
        f"""
        Write 3 short search queries (2 to 5 words each) that would find prediction markets
        or news about this forecasting question. Use the key entities and the measured quantity.
        Output one query per line and nothing else.

        Question: {question.question_text}
        """
    )
    try:
        text = await llm.invoke(prompt)
        queries = [q.strip(" -*\"'") for q in text.splitlines() if q.strip()]
        return [q for q in queries if 1 <= len(q.split()) <= 8][:3]
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Query generation failed, using title words: {e}")
        words = re.findall(r"[A-Za-z0-9$%.]+", question.question_text)
        return [" ".join(words[:6])]


ASKNEWS_TIMEOUT_SECONDS = 90  # includes waiting up to 11 seconds for the rate limit


async def asknews_articles(question: MetaculusQuestion) -> str:
    if not asknews_configured():
        return ""
    from asknews_sdk import AsyncAskNewsSDK

    global _asknews_last_call
    async with _asknews_lock:
        wait = 11 - (time.time() - _asknews_last_call)
        if wait > 0:
            await asyncio.sleep(wait)
        _asknews_last_call = time.time()
        async with AsyncAskNewsSDK(
            api_key=os.getenv("ASKNEWS_API_KEY"),
            client_id=os.getenv("ASKNEWS_CLIENT_ID"),
            client_secret=os.getenv("ASKNEWS_SECRET"),
            scopes={"news"},
        ) as ask:
            response = await ask.news.search_news(
                query=question.question_text,
                n_articles=8,
                return_type="dicts",
                strategy="latest news",
            )
    articles = sorted(response.as_dicts, key=lambda a: a.pub_date, reverse=True)
    lines = [
        f"- {a.pub_date:%Y-%m-%d}: {a.eng_title}. {a.summary[:400]} [source]({a.article_url})"
        for a in articles
    ]
    return "\n".join(lines)


_STOPWORDS = {"will", "what", "when", "price", "2026", "2027", "the", "and", "for", "news", "forecast"}


def _relevant(query: str, title: str) -> bool:
    """Polymarket and Manifold return trending markets when nothing matches."""
    words = {w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) > 3}
    words -= _STOPWORDS
    title = title.lower()
    return any(w in title for w in words)


def _kalshi_price(m: dict) -> str:
    bid, ask = m.get("yes_bid"), m.get("yes_ask")
    if bid and ask:
        return f"{(bid + ask) / 200:.2f}"
    return str(m.get("last_price_dollars") or "n/a")


def _kalshi(query: str) -> list[str]:
    r = requests.get(
        "https://api.elections.kalshi.com/v1/search/series",
        params={"query": query},
        timeout=HTTP_TIMEOUT,
    )
    r.raise_for_status()
    out = []
    for event in r.json().get("current_page", [])[:3]:
        markets = []
        for m in (event.get("markets") or [])[:10]:
            markets.append(f"{m.get('yes_subtitle') or m.get('title')}: {_kalshi_price(m)}")
        feed = (event.get("product_metadata") or {}).get("pyth_symbol")
        settles = f" Settles on the Pyth feed {feed}, which can differ from exchange settlement prices." if feed else ""
        out.append(
            f"- Kalshi: {event.get('event_title')} ({event.get('event_subtitle')}). "
            f"Yes prices: {'; '.join(markets)}.{settles}"
        )
    return out


def _polymarket(query: str) -> list[str]:
    r = requests.get(
        "https://gamma-api.polymarket.com/public-search",
        params={"q": query, "limit_per_type": 3, "events_status": "active"},
        timeout=HTTP_TIMEOUT,
    )
    r.raise_for_status()
    out = []
    for event in r.json().get("events", [])[:3]:
        if not _relevant(query, str(event.get("title"))):
            continue
        markets = []
        for m in (event.get("markets") or [])[:6]:
            markets.append(f"{m.get('groupItemTitle') or m.get('question')}: {m.get('outcomePrices')}")
        out.append(
            f"- Polymarket: {event.get('title')} (ends {str(event.get('endDate'))[:10]}). "
            f"[Yes, No] prices: {'; '.join(markets)}"
        )
    return out


def _manifold(query: str) -> list[str]:
    r = requests.get(
        "https://api.manifold.markets/v0/search-markets",
        params={"term": query, "limit": 4, "filter": "open"},
        timeout=HTTP_TIMEOUT,
    )
    r.raise_for_status()
    out = []
    for m in r.json()[:4]:
        if not _relevant(query, str(m.get("question"))):
            continue
        prob = m.get("probability")
        prob_text = f"{prob:.0%}" if isinstance(prob, (int, float)) else m.get("outcomeType")
        out.append(f"- Manifold: {m.get('question')} ({prob_text}) {m.get('url')}")
    return out


def failure(e: BaseException) -> str:
    """How a source that raised is recorded in the question's log."""
    return f"failed: {type(e).__name__}: {str(e)[:150]}"


async def market_evidence(queries: list[str], sites: dict | None = None) -> str:
    """Matching prediction markets. Each site's errors are swallowed so one site
    cannot stop the others; if sites is given, it gets each site's result ("ok", "empty", or
    "failed: ..." when every query to it failed), so a site that has stopped answering shows."""
    lines: list[str] = []
    seen: set[str] = set()
    for fetch in (_kalshi, _polymarket, _manifold):
        found, answered, error = 0, False, None
        for query in queries:
            try:
                for line in await asyncio.to_thread(fetch, query):
                    found += 1
                    if line not in seen:
                        seen.add(line)
                        lines.append(line)
                answered = True
            except Exception as e:  # noqa: BLE001
                error = error or e
                logger.info(f"{fetch.__name__} lookup failed for '{query}': {e}")
        if sites is not None:
            name = fetch.__name__.lstrip("_")
            sites[name] = "ok" if found else "empty" if answered else failure(error) if error else "no queries"
    return "\n".join(lines)


def asknews_configured() -> bool:
    return bool(os.getenv("ASKNEWS_API_KEY") or os.getenv("ASKNEWS_CLIENT_ID"))


async def gather_evidence(question: MetaculusQuestion, sources: dict | None = None) -> tuple[str, str]:
    """Returns (news, markets). Either may be empty. If sources is given, it gets what each source
    returned, for the question's log: news "ok", "empty", "off" (no key) or "failed: ...", the
    number of articles, and each market site's result."""
    queries = await make_search_queries(question)
    sites: dict = {}
    news, markets = await asyncio.gather(
        # The SDK has no timeout of its own and ignores one passed to it, and a stalled call
        # would hold the lock above and the research lock, stopping every other question.
        asyncio.wait_for(asknews_articles(question), ASKNEWS_TIMEOUT_SECONDS),
        market_evidence(queries, sites),
        return_exceptions=True,
    )
    if sources is not None:
        if isinstance(news, BaseException):
            sources["news"] = failure(news)
        else:
            sources["news"] = "ok" if news else "empty" if asknews_configured() else "off"
        sources["news_articles"] = 0 if isinstance(news, BaseException) else len(news.splitlines())
        sources["markets"] = {"lookup": failure(markets)} if isinstance(markets, BaseException) else sites
    if isinstance(news, BaseException):
        logger.warning(f"AskNews failed: {news}")
        news = ""
    if isinstance(markets, BaseException):
        logger.warning(f"Market lookup failed: {markets}")
        markets = ""
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    if markets:
        markets = f"(prices fetched {stamp}; check each market really matches the question)\n{markets}"
    return news, markets
