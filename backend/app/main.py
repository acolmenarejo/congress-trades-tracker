from datetime import date, datetime, timezone
from typing import Optional
from xml.sax.saxutils import escape

import requests
from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from sqlalchemy.orm import Session

from . import crud
from .config import CRON_SECRET, GITHUB_REPO, GITHUB_TOKEN
from .database import get_db, init_db
from .schemas import (
    MemberBestTradeOut,
    MemberOut,
    MemberRankingOut,
    MemberTradeOut,
    PolymarketAlertOut,
    TickerSummaryOut,
    TradeListOut,
    TradeOut,
)

app = FastAPI(title="Congress Trades Tracker API", version="0.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def on_startup():
    init_db()


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/kpis")
def kpis(db: Session = Depends(get_db)):
    return crud.global_kpis(db)


@app.get("/trades", response_model=TradeListOut)
def get_trades(
    member: Optional[str] = None,
    ticker: Optional[str] = None,
    chamber: Optional[str] = Query(None, pattern="^(house|senate)$"),
    party: Optional[str] = Query(None, pattern="^(D|R|I)$"),
    transaction_type: Optional[str] = Query(None, pattern="^(purchase|sale|exchange)$"),
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    limit: int = Query(100, le=500),
    offset: int = 0,
    db: Session = Depends(get_db),
):
    total, items = crud.list_trades(
        db,
        member=member,
        ticker=ticker,
        chamber=chamber,
        party=party,
        transaction_type=transaction_type,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
        offset=offset,
    )
    return {"total": total, "items": items}


@app.get("/feed.rss")
def feed_rss(
    member: Optional[str] = None,
    ticker: Optional[str] = None,
    chamber: Optional[str] = Query(None, pattern="^(house|senate)$"),
    party: Optional[str] = Query(None, pattern="^(D|R|I)$"),
    transaction_type: Optional[str] = Query(None, pattern="^(purchase|sale|exchange)$"),
    limit: int = Query(50, le=200),
    db: Session = Depends(get_db),
):
    """Same filters as /trades, as an RSS 2.0 feed — for subscribing in any
    feed reader instead of polling the API or watching Telegram."""
    _, items = crud.list_trades(
        db, member=member, ticker=ticker, chamber=chamber, party=party, transaction_type=transaction_type, limit=limit
    )

    def item_xml(t) -> str:
        kind = {"purchase": "Compra", "sale": "Venta"}.get(t.transaction_type, t.transaction_type or "Operación")
        amount = (
            f"${t.amount_range_low:,.0f}-${t.amount_range_high:,.0f}"
            if t.amount_range_low and t.amount_range_high
            else "importe desconocido"
        )
        title = f"{kind}: {t.member_name} — ${t.ticker or '?'} ({amount})"
        link = f"https://congress-trades-tracker.netlify.app/tickers/{t.ticker}" if t.ticker else "https://congress-trades-tracker.netlify.app"
        pub_date = (
            datetime.combine(t.disclosure_date, datetime.min.time(), tzinfo=timezone.utc).strftime(
                "%a, %d %b %Y %H:%M:%S %z"
            )
            if t.disclosure_date
            else ""
        )
        description = (
            f"{t.member_name} ({t.chamber or '?'}, {t.party or '?'}) — {kind} de {amount} en ${t.ticker}. "
            f"Operado: {t.transaction_date}. Declarado: {t.disclosure_date}."
        )
        return (
            "<item>"
            f"<title>{escape(title)}</title>"
            f"<link>{escape(link)}</link>"
            f"<guid isPermaLink=\"false\">{escape(t.unique_id)}</guid>"
            f"<pubDate>{pub_date}</pubDate>"
            f"<description>{escape(description)}</description>"
            "</item>"
        )

    body = "".join(item_xml(t) for t in items)
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0"><channel>'
        "<title>Congress Trades Tracker</title>"
        "<link>https://congress-trades-tracker.netlify.app</link>"
        "<description>Últimas transacciones bursátiles declaradas por el Congreso de EEUU</description>"
        f"{body}"
        "</channel></rss>"
    )
    return Response(content=xml, media_type="application/rss+xml")


@app.get("/members/ranking", response_model=list[MemberRankingOut])
def members_ranking(
    sort_by: str = Query("total_return_pct"),
    limit: int = Query(100, le=500),
    min_trades: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    # min_trades: a +114% "return" over 2 trades is luck, not skill — the
    # Ranking page asks for >= 10 by default.
    return crud.get_rankings(db, sort_by=sort_by, limit=limit, min_trades=min_trades)


@app.get("/members/{match_key}", response_model=MemberOut)
def get_member(match_key: str, db: Session = Depends(get_db)):
    member = crud.get_member(db, match_key)
    if member is None:
        raise HTTPException(status_code=404, detail="Member not found")
    return member


@app.get("/members/{match_key}/trades", response_model=list[MemberTradeOut])
def get_member_trades(match_key: str, limit: int = Query(500, le=2000), db: Session = Depends(get_db)):
    return crud.get_member_trades(db, match_key, limit=limit)


@app.get("/members/{match_key}/best-trades", response_model=list[MemberBestTradeOut])
def get_member_best_trades(
    match_key: str,
    limit: int = Query(5, le=20),
    worst: bool = False,
    db: Session = Depends(get_db),
):
    return crud.get_member_best_trades(db, match_key, limit=limit, worst=worst)


@app.get("/tickers/{ticker}", response_model=TickerSummaryOut)
def get_ticker(ticker: str, db: Session = Depends(get_db)):
    summary = crud.get_ticker_summary(db, ticker)
    if summary["trade_count"] == 0:
        raise HTTPException(status_code=404, detail="No trades found for ticker")
    return summary


@app.get("/tickers/{ticker}/prices")
def get_ticker_prices(ticker: str, days: int = Query(180, le=1825), db: Session = Depends(get_db)):
    return crud.get_ticker_prices(db, ticker, days=days)


@app.get("/tickers/{ticker}/earnings")
def get_ticker_earnings(ticker: str, db: Session = Depends(get_db)):
    """Cached earnings dates for a ticker (see app/earnings.py) — the
    frontend computes "days to nearest earnings" per trade client-side."""
    return crud.get_earnings_dates(db, ticker)


@app.get("/tickers/{ticker}/kalshi")
def get_ticker_kalshi(ticker: str, db: Session = Depends(get_db)):
    """Kalshi markets on this company's next KPIs and earnings call (see
    app/kalshi_company.py). Refreshed hourly by polymarket.yml; [] if none."""
    from .kalshi_company import load

    return load(db).get(ticker.upper(), [])


@app.get("/macro")
def get_macro(db: Session = Depends(get_db)):
    """Rates, bond volatility, credit and liquidity plumbing with a reading
    and what it implies per indicator — see app/macro.py. Data refreshed
    daily by macro.yml; this only reads."""
    from . import macro

    return macro.snapshot(db)


@app.get("/polymarket/whale-bets", response_model=list[PolymarketAlertOut])
def get_polymarket_whale_bets(
    limit: int = Query(50, le=200),
    days: int = Query(7, ge=1, le=90),
    category: Optional[str] = Query(None, pattern="^(mercados|geopolitica|otros)$"),
    db: Session = Depends(get_db),
):
    """Suspicious Polymarket bets (big, long-shot, short-dated, fresh wallet),
    most suspicious first — see app/polymarket.py. Populated by a scheduled
    scan (backend/polymarket/scan_whale_bets.py via GitHub Actions)."""
    return crud.get_polymarket_alerts(db, limit=limit, days=days, category=category)


@app.get("/insiders")
def get_insiders(days: int = Query(60, le=365), only_relevant: bool = Query(True), db: Session = Depends(get_db)):
    """Open-market insider purchases (SEC Form 4, app/insiders.py), grouped by
    ticker. only_relevant applies the same filter as the Telegram alerts."""
    import math
    from datetime import timedelta

    from . import insiders
    from .models import InsiderTrade

    since = date.today() - timedelta(days=days)
    rows = (
        db.query(InsiderTrade)
        .filter(InsiderTrade.transaction_date >= since)
        .order_by(InsiderTrade.transaction_date.desc())
        .all()
    )
    groups: dict[str, dict] = {}
    for t in rows:
        company = insiders.is_company_insider(t)
        alert, _ = insiders.should_alert(db, t) if company else (False, [])
        if only_relevant and not alert:
            continue
        inc = insiders.position_increase(t)
        g = groups.setdefault(t.ticker, {
            "ticker": t.ticker, "company": insiders._pretty(t.issuer_name) or t.ticker,
            "total_usd": 0.0, "last_date": None, "insiders": set(), "buys": [],
        })
        g["total_usd"] += t.value_usd
        g["insiders"].add(t.insider_cik or t.insider_name)
        g["last_date"] = max(filter(None, [g["last_date"], t.transaction_date]), default=None)
        g["buys"].append({
            "insider": insiders._pretty(t.insider_name),
            "role": insiders._role_es(t.role),
            "date": t.transaction_date,
            "filed_at": t.filed_at,
            "value_usd": t.value_usd,
            "shares": t.shares,
            "avg_price": t.avg_price,
            "position_increase_pct": None if inc is None else (-1 if inc == math.inf else inc * 100),
            "company_insider": company,
            "alerted": alert,
        })
    out = []
    for g in groups.values():
        g["n_insiders"] = len(g.pop("insiders"))
        out.append(g)
    out.sort(key=lambda g: (g["last_date"] or date.min), reverse=True)
    return out


@app.get("/setups/signals")
def get_setup_signals(db: Session = Depends(get_db)):
    """Technical setup alerts that were sent (app/setups.py) with their live
    result: hit target, hit stop, closed by time, or still open with the
    return so far. Prices come from the shared cache/Yahoo per request —
    there are only a handful of signals."""
    from datetime import timedelta

    from . import prices, setups
    from .models import SetupSignal

    out = []
    for sig in db.query(SetupSignal).order_by(SetupSignal.signal_date.desc()).limit(100):
        if sig.outcome and sig.exit_price:
            # Resolved by setups.yml: stored, so no price fetch per request
            # (keeps this inside Vercel's function time limit as signals pile up).
            res = {"status": sig.outcome, "exit_date": sig.exit_date, "exit_price": sig.exit_price, "bars": None,
                   "last_close": None, "return_pct": (sig.exit_price / sig.entry - 1) * 100}
        else:
            bars = prices.get_price_series(db, sig.ticker, sig.signal_date - timedelta(days=5), date.today())
            res = setups.evaluate_signal(bars, sig)
        out.append({
            "ticker": sig.ticker,
            "kind": sig.direction,  # long (score >= 70) | breakout
            "signal_date": sig.signal_date,
            "score": sig.score,
            "entry": sig.entry,
            "stop": sig.stop,
            "target": sig.target,
            "reasons": sig.reasons.split(" | ") if sig.reasons else [],
            "context": setups.signal_context(db, sig.ticker, sig.signal_date),
            **res,
        })
    return out


def _dispatch_workflow(workflow_file: str) -> int:
    resp = requests.post(
        f"https://api.github.com/repos/{GITHUB_REPO}/actions/workflows/{workflow_file}/dispatches",
        headers={
            "Authorization": f"Bearer {GITHUB_TOKEN}",
            "Accept": "application/vnd.github+json",
        },
        json={"ref": "master"},
        timeout=10,
    )
    return resp.status_code


@app.api_route("/internal/trigger-poll", methods=["GET", "POST"])
def trigger_poll(secret: str = Query(...)):
    """Called by an external free pinger (e.g. cron-job.org) every 1-2 minutes.
    Relays into a GitHub Actions workflow_dispatch for bot-poll.yml, which is
    where the actual Telegram polling + durable state write happens (this
    process can't write the read-only-in-prod SQLite file itself)."""
    if not CRON_SECRET or secret != CRON_SECRET:
        raise HTTPException(status_code=403, detail="Forbidden")
    if not GITHUB_TOKEN:
        raise HTTPException(status_code=500, detail="GITHUB_TOKEN not configured")
    status_code = _dispatch_workflow("bot-poll.yml")
    if status_code >= 300:
        raise HTTPException(status_code=502, detail=f"GitHub dispatch failed: {status_code}")
    # GitHub's hourly schedule for polymarket.yml arrives hours late, so this
    # pinger also starts it once an hour. Two minutes wide because pings come
    # every 1-2 min; a double start queues behind the workflow's concurrency and
    # checks out master's tip, so it doesn't resend what the first run sent.
    if datetime.utcnow().minute in (25, 26):
        try:
            _dispatch_workflow("polymarket.yml")
        except requests.RequestException:
            pass  # bot-poll already started; the scan catches up next hour
    # Hyperliquid whales: every 10 minutes (a scan takes ~4 min). Same
    # two-minute window trick; a double start waits on concurrency.
    if datetime.utcnow().minute % 10 in (5, 6):
        try:
            _dispatch_workflow("hyperliquid.yml")
        except requests.RequestException:
            pass
    return {"status": "dispatched"}
