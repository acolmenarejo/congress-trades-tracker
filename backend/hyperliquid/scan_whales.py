"""Thin entrypoint — real logic lives in app/hyperliquid.py (see its docstring).

Usage:
    python scan_whales.py              # scan and alert by Telegram
    python scan_whales.py --dry-run    # scan and print, no Telegram, no state saved

Env: HL_MIN_NOTIONAL (default 20000000 $), HL_MIN_ACCOUNT (default 1000000 $).
"""
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from dotenv import load_dotenv

    load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))
except ImportError:
    pass

from app.database import SessionLocal, init_db  # noqa: E402
from app import hyperliquid  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

if __name__ == "__main__":
    init_db()
    db = SessionLocal()
    try:
        min_ntl = float(os.environ.get("HL_MIN_NOTIONAL") or hyperliquid.MIN_NOTIONAL)
        min_acc = float(os.environ.get("HL_MIN_ACCOUNT") or hyperliquid.MIN_ACCOUNT_VALUE)
        if "--dry-run" in sys.argv:
            info = hyperliquid.candidates(min_acc)
            scanned = hyperliquid.scan_positions(sorted(info))
            for addr, ps in scanned.items():
                big = [p for p in ps or [] if p["ntl"] >= min_ntl]
                if big:
                    print(hyperliquid.message(addr, [{**p, "prev_size": None} for p in big], info.get(addr)), "\n")
        else:
            hyperliquid.run(db, min_notional=min_ntl, min_account=min_acc)
    finally:
        db.close()
