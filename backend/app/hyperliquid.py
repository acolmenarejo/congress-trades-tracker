"""Hyperliquid whales: Telegram alert when a wallet opens a massive perp position.

The user saw a 1,400 BTC short (~83 M$, 13x) on Hyperdash from a wallet that X
labelled "Trump insider" and asked for an alert like that, but VERY strict:
only extreme positions, no spam.

How it works (public API, no key):
- Hyperliquid has no "list all positions" endpoint, so the candidates are the
  wallets in the public leaderboard (stats-data) with >= MIN_ACCOUNT_VALUE.
  A position >= 20 M$ needs >= 0.5 M$ of margin even at 40x, and in practice
  (measured 2026-12-03) the big ones sit in wallets >= 1 M$. ~2,300 wallets,
  one `clearinghouseState` call each (weight 2 of 1,200/min) -> ~4 min.
- State (`telegram_state` "hyperliquid_positions") keeps every position
  >= TRACK_FRACTION x MIN_NOTIONAL with the size it had when first seen or last
  alerted. A position alerts when it is >= MIN_NOTIONAL and either is new or
  its size (coins, not dollars, so price moves don't count) grew >= GROWTH.
  So a position that crosses the threshold only because the price moved does
  not alert, and a position held for weeks alerts once at most.
- First run (no state row yet) only records: the ~40 existing whales are not news.
- A wallet whose request failed keeps its old entries (a network blip must not
  look like "closed" and then "opened again").
- One message per wallet (all its new positions together), at most
  MAX_PER_RUN wallets per run, biggest first.

Limits: a brand-new wallet only shows up once the leaderboard lists it, and
the "insider" labels seen on X are not verifiable from the API. What the API
does give is how much the wallet traded before (all-time volume): a huge bet
from a wallet with almost no history is the pattern worth flagging.
"""
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from html import escape as e

import requests
from sqlalchemy.orm import Session

from .models import TelegramState, TelegramSubscriber

logger = logging.getLogger(__name__)

API = "https://api.hyperliquid.xyz/info"
LEADERBOARD = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
HYPERDASH = "https://hyperdash.com/address/"
STATE_KEY = "hyperliquid_positions"

MIN_NOTIONAL = 20e6       # alert threshold (env HL_MIN_NOTIONAL overrides)
MIN_ACCOUNT_VALUE = 1e6   # wallets scanned (env HL_MIN_ACCOUNT overrides)
TRACK_FRACTION = 0.5      # positions >= 50% of the threshold are remembered
DROP_FRACTION = 0.3       # ...and forgotten below 30% (hysteresis)
GROWTH = 1.5              # re-alert when the size grows 50% over the last alert
MAX_PER_RUN = 3
WORKERS = 6
FRESH_VOLUME_RATIO = 3    # all-time volume < 3x the position = barely any history

_session = requests.Session()
_session.headers["Content-Type"] = "application/json"


# ---------------------------------------------------------------- fetching

def _post(body: dict, tries: int = 4):
    for i in range(tries):
        try:
            r = _session.post(API, json=body, timeout=20)
            if r.status_code == 429:
                time.sleep(2 + 3 * i)
                continue
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError):
            if i == tries - 1:
                raise
            time.sleep(1 + i)
    raise RuntimeError("hyperliquid: rate limited")


def candidates(min_account: float = MIN_ACCOUNT_VALUE) -> dict[str, dict]:
    """Leaderboard wallets worth scanning, with their history for the message."""
    rows = requests.get(LEADERBOARD, timeout=120).json().get("leaderboardRows", [])
    out = {}
    for r in rows:
        try:
            av = float(r.get("accountValue") or 0)
        except ValueError:
            continue
        if av < min_account:
            continue
        perf = dict(r.get("windowPerformances") or [])
        allt = perf.get("allTime") or {}
        out[r["ethAddress"].lower()] = {
            "account_value": av,
            "pnl_all": float(allt.get("pnl") or 0),
            "vlm_all": float(allt.get("vlm") or 0),
            "name": r.get("displayName"),
        }
    return out


def _positions(addr: str) -> list[dict] | None:
    try:
        s = _post({"type": "clearinghouseState", "user": addr})
    except Exception:
        logger.warning("hyperliquid: clearinghouseState failed for %s", addr)
        return None
    out = []
    for ap in s.get("assetPositions") or []:
        p = ap.get("position") or {}
        try:
            szi = float(p["szi"])
            ntl = float(p["positionValue"])
        except (KeyError, TypeError, ValueError):
            continue
        if not szi:
            continue
        lev = p.get("leverage") or {}
        out.append({
            "coin": p.get("coin"),
            "szi": szi,
            "ntl": ntl,
            "entry": float(p.get("entryPx") or 0),
            "liq": float(p["liquidationPx"]) if p.get("liquidationPx") else None,
            "lev": lev.get("value"),
            "cross": lev.get("type") == "cross",
            "upnl": float(p.get("unrealizedPnl") or 0),
        })
    return out


def scan_positions(addrs: list[str]) -> dict[str, list[dict] | None]:
    with ThreadPoolExecutor(WORKERS) as ex:
        return dict(zip(addrs, ex.map(_positions, addrs)))


# ---------------------------------------------------------------- detection

def _key(addr: str, coin: str, szi: float) -> str:
    return f"{addr}|{coin}|{'long' if szi > 0 else 'short'}"


def detect(state: dict, scanned: dict[str, list[dict] | None], min_notional: float,
           seeding: bool = False) -> tuple[dict, list[dict]]:
    """Returns (new_state, alerts). Pure: no network, no DB.

    state: {key: {"size": abs coins at first sight / last alert, "alerted": bool}}
    """
    new_state = {k: v for k, v in state.items() if scanned.get(k.split("|")[0]) is None}  # failed/unscanned
    alerts = []
    for addr, positions in scanned.items():
        if positions is None:
            continue
        for p in positions:
            k = _key(addr, p["coin"], p["szi"])
            size = abs(p["szi"])
            prev = state.get(k)
            if p["ntl"] < min_notional * (DROP_FRACTION if prev else TRACK_FRACTION):
                continue
            entry = dict(prev) if prev else {"size": size, "alerted": False}
            if p["ntl"] >= min_notional and not seeding:
                if prev is None:
                    alerts.append({**p, "addr": addr, "prev_size": None})
                    entry = {"size": size, "alerted": True}
                elif size >= prev["size"] * GROWTH:
                    alerts.append({**p, "addr": addr, "prev_size": prev["size"] if prev.get("alerted") else None})
                    entry = {"size": size, "alerted": True}
            new_state[k] = entry
    return new_state, alerts


# ---------------------------------------------------------------- message

def _num(x: float, dec: int = 0) -> str:
    s = f"{x:,.{dec}f}"
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def _usd(x: float) -> str:
    a = abs(x)
    sign = "-" if x < 0 else ""
    if a >= 1e9:
        return f"{sign}{_num(a / 1e9, 1)} mil M$"
    if a >= 1e6:
        return f"{sign}{_num(a / 1e6, 0 if a >= 1e8 else 1)} M$"
    if a >= 1e3:
        return f"{sign}{_num(a / 1e3, 0)} k$"
    return f"{sign}{_num(a, 0)} $"


def _px(x: float) -> str:
    return _num(x, 0 if x >= 1000 else 2 if x >= 1 else 5) + " $"


def _qty(x: float) -> str:
    return _num(x, 0 if x >= 100 else 2)


def _fresh(info: dict | None, ntl: float) -> bool:
    return bool(info) and info["vlm_all"] < FRESH_VOLUME_RATIO * ntl


def impact(ntl: float, fresh: bool) -> str:
    if ntl >= 75e6 or (fresh and ntl >= 40e6):
        return "alto"
    if ntl >= 40e6 or fresh:
        return "medio"
    return "bajo"


IMPACT_ICON = {"alto": "🔴", "medio": "🟠", "bajo": "🟢"}


def _side(p: dict) -> str:
    return "LONG" if p["szi"] > 0 else "SHORT"


def message(addr: str, ps: list[dict], info: dict | None) -> str:
    ps = sorted(ps, key=lambda p: -p["ntl"])
    p = ps[0]
    fresh = _fresh(info, p["ntl"])
    mark = p["ntl"] / abs(p["szi"])
    verb = "amplía" if p["prev_size"] else "abre"
    lines = [
        f"🐋 <b>Ballena en Hyperliquid {verb} {_side(p)} {e(p['coin'])} {'a' if p['prev_size'] else 'de'} {_usd(p['ntl'])}</b>",
        f"{IMPACT_ICON[impact(p['ntl'], fresh)]} Impacto {impact(p['ntl'], fresh)}"
        + (f" · {p['lev']}x {'cruzado' if p['cross'] else 'aislado'}" if p["lev"] else ""),
        f"{'📈' if p['szi'] > 0 else '📉'} {_qty(abs(p['szi']))} {e(p['coin'])}"
        f" · entrada {_px(p['entry'])} · ahora {_px(mark)}",
    ]
    if p["prev_size"]:
        lines.append(f"➕ Antes tenía {_qty(p['prev_size'])} {e(p['coin'])}"
                     f" (+{_num((abs(p['szi']) / p['prev_size'] - 1) * 100)}%)")
    if p["liq"]:
        dist = (p["liq"] / mark - 1) * 100
        lines.append(f"💥 Liquidación: {_px(p['liq'])} ({'+' if dist >= 0 else ''}{_num(dist, 1)}%)")
    who = f"{addr[:6]}…{addr[-4:]}"
    if info and info.get("name"):
        who = f"{e(info['name'])} ({who})"
    if info:
        lines.append(f"👛 {who} · cartera {_usd(info['account_value'])} · PnL histórico "
                     f"{'+' if info['pnl_all'] >= 0 else ''}{_usd(info['pnl_all'])}")
    else:
        lines.append(f"👛 {who}")
    if fresh:
        lines.append("🆕 Casi sin historial: ha operado muy poco antes de esta apuesta (patrón de posible info privilegiada).")
    for q in ps[1:]:
        lines.append(f"➕ También {_side(q)} {e(q['coin'])} de {_usd(q['ntl'])}"
                     + (f" ({q['lev']}x)" if q["lev"] else ""))
    lines += [
        "",
        f'🔗 <a href="{HYPERDASH}{addr}">Hyperdash</a>',
        "<i>Pista, no recomendación: una ballena también se equivoca o cubre otra posición.</i>",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------- run

def _load(db: Session) -> dict | None:
    """None = never run (first run only records)."""
    st = db.get(TelegramState, STATE_KEY)
    if st is None:
        return None
    try:
        return json.loads(st.value) if st.value else {}
    except ValueError:
        return {}


def run(db: Session, min_notional: float = MIN_NOTIONAL, min_account: float = MIN_ACCOUNT_VALUE,
        send: bool = True) -> int:
    from .config import TELEGRAM_BOT_TOKEN
    from .telegram_api import send_message

    state = _load(db)
    seeding = state is None
    state = state or {}
    info = candidates(min_account)
    addrs = sorted(set(info) | {k.split("|")[0] for k in state})
    t0 = time.time()
    scanned = scan_positions(addrs)
    failed = sum(v is None for v in scanned.values())
    logger.info("hyperliquid: %d wallets in %.0fs (%d failed)", len(addrs), time.time() - t0, failed)
    if failed > len(addrs) / 2:
        logger.warning("hyperliquid: too many failures, keeping old state")
        return 0

    new_state, alerts = detect(state, scanned, min_notional, seeding)
    by_wallet: dict[str, list[dict]] = {}
    for a in alerts:
        by_wallet.setdefault(a["addr"], []).append(a)
    ranked = sorted(by_wallet.items(), key=lambda kv: -max(p["ntl"] for p in kv[1]))
    skipped = ranked[MAX_PER_RUN:]
    for addr, ps in skipped:  # over the cap: don't alert later either
        logger.info("hyperliquid: over cap, not sent: %s %s", addr, [(p["coin"], round(p["ntl"])) for p in ps])
    picked = ranked[:MAX_PER_RUN]

    if seeding or json.dumps(new_state, sort_keys=True) != json.dumps(state, sort_keys=True):
        db.merge(TelegramState(key=STATE_KEY, value=json.dumps(new_state, sort_keys=True)))
        db.commit()
    if seeding:
        logger.info("hyperliquid: first run, recorded %d positions without alerting", len(new_state))
    chats = [s.chat_id for s in db.query(TelegramSubscriber).all()] if (send and TELEGRAM_BOT_TOKEN) else []
    n = 0
    for addr, ps in picked:
        text = message(addr, ps, info.get(addr))
        logger.info("hyperliquid alert:\n%s", text)
        n += sum(send_message(c, text) for c in chats)
    return n

