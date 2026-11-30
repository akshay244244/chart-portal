"""
Chart Portal - upload an Excel/CSV of OHLC + indicator values and view it
as an interactive TradingView-style chart in the browser.

Run:  uvicorn server:app --host 0.0.0.0 --port 8000
"""
import io
import math
import os
from pathlib import Path

import numpy as np
import pandas as pd
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

BASE_DIR = Path(__file__).resolve().parent
MAX_ROWS = int(os.getenv("MAX_ROWS", "20000"))          # candle limit per upload
MAX_FILE_MB = int(os.getenv("MAX_FILE_MB", "25"))

app = FastAPI(title="Chart Portal")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

# ---------------------------------------------------------------------------
# Indicator knowledge: which columns go on the price chart (overlay) and
# which go in their own pane below (subplot). Columns sharing a "group"
# are drawn in the same pane. Anything not listed here is auto-classified.
# ---------------------------------------------------------------------------
KNOWN = {
    # overlays (drawn on top of candles)
    "EMA": ("overlay", "EMA", True),
    "SMA": ("overlay", "SMA", True),
    "MA": ("overlay", "MA", True),
    "BB_UPPER": ("overlay", "Bollinger", True),
    "BB_MIDDLE": ("overlay", "Bollinger", True),
    "BB_LOWER": ("overlay", "Bollinger", True),
    "ST_VALUE": ("overlay", "Supertrend", True),
    "VWAP": ("overlay", "VWAP", True),
    # sub-plots (own pane)
    "RSI": ("pane", "RSI", True),
    "ADX": ("pane", "ADX", True),
    "P_DI": ("pane", "ADX", True),
    "N_DI": ("pane", "ADX", True),
    "+DI": ("pane", "ADX", True),
    "-DI": ("pane", "ADX", True),
    "MACD": ("pane", "MACD", True),
    "MACD_SIGNAL": ("pane", "MACD", True),
    "MACD_HIST": ("pane", "MACD", True),
    "ATR": ("pane", "ATR", False),
    "ST_IND": ("pane", "ST_Ind", False),
    # Supertrend helper bands: available but hidden by default
    "ST_BLB": ("overlay", "ST bands", False),
    "ST_BUB": ("overlay", "ST bands", False),
    "ST_FLB": ("overlay", "ST bands", False),
    "ST_FUB": ("overlay", "ST bands", False),
}

# Columns that are not plotted as lines
NON_PLOT = {"TIMESTAMP", "TIME", "DATE", "DATETIME", "OPEN", "HIGH", "LOW",
            "CLOSE", "VOLUME", "DIRECTION", "BRICK_SIZE", "ST_TREND",
            "BUY", "SELL", "SIGNAL", "BUY_SIGNAL", "SELL_SIGNAL"}

BUY_NAMES = {"BUY", "BUY_SIGNAL", "LONG", "ENTRY_LONG"}
SELL_NAMES = {"SELL", "SELL_SIGNAL", "SHORT", "ENTRY_SHORT"}
SIGNAL_NAMES = {"SIGNAL", "TRADE_SIGNAL"}          # 1 = buy, -1 = sell
TREND_NAMES = {"ST_TREND", "SUPERTREND_DIRECTION", "ST_DIRECTION"}



def _clean(values):
    """Series -> list of floats with NaN/inf replaced by None (valid JSON)."""
    out = []
    for v in values:
        try:
            f = float(v)
        except (TypeError, ValueError):
            out.append(None)
            continue
        out.append(None if (math.isnan(f) or math.isinf(f)) else round(f, 6))
    return out


def _read_file(name: str, raw: bytes) -> pd.DataFrame:
    ext = name.lower().rsplit(".", 1)[-1]
    if ext in ("xlsx", "xlsm", "xls"):
        return pd.read_excel(io.BytesIO(raw))
    if ext in ("csv", "txt"):
        return pd.read_csv(io.BytesIO(raw))
    raise HTTPException(400, "Only .xlsx / .xls / .csv files are supported")


def _find(cols_upper: dict, names: set):
    for up, orig in cols_upper.items():
        if up in names:
            return orig
    return None


def build_payload(df: pd.DataFrame, filename: str) -> dict:
    df = df.dropna(how="all")
    df.columns = [str(c).strip() for c in df.columns]
    upper = {c.upper(): c for c in df.columns}

    missing = [c for c in ("OPEN", "HIGH", "LOW", "CLOSE") if c not in upper]
    if missing:
        raise HTTPException(400, f"Missing required column(s): {', '.join(missing).lower()}")

    if len(df) > MAX_ROWS:
        raise HTTPException(400, f"File has {len(df)} rows; limit is {MAX_ROWS} candles.")

    # timestamps (shown in tooltip only; x-axis is bar number)
    ts_col = _find(upper, {"TIMESTAMP", "TIME", "DATE", "DATETIME"})
    if ts_col is not None:
        parsed = pd.to_datetime(df[ts_col], dayfirst=True, errors="coerce")
        if parsed.notna().all():
            timestamps = parsed.dt.strftime("%d-%m-%Y %H:%M:%S").str.replace(r":00$", "", regex=True).tolist()
        else:
            timestamps = df[ts_col].astype(str).tolist()
    else:
        timestamps = [str(i) for i in range(len(df))]

    ohlc = {k.lower(): _clean(df[upper[k]]) for k in ("OPEN", "HIGH", "LOW", "CLOSE")}
    price_lo = np.nanmin(pd.to_numeric(df[upper["LOW"]], errors="coerce"))
    price_hi = np.nanmax(pd.to_numeric(df[upper["HIGH"]], errors="coerce"))
    span = max(price_hi - price_lo, 1e-9)

    # indicators
    indicators = []
    for col in df.columns:
        up = col.upper()
        if up in NON_PLOT:
            continue
        num = pd.to_numeric(df[col], errors="coerce")
        if num.notna().sum() == 0:
            continue
        if up in KNOWN:
            kind, group, visible = KNOWN[up]
        else:
            # unknown column: overlay if its values live in the price range
            med = num.median()
            in_price = (price_lo - span) <= med <= (price_hi + span)
            kind, group, visible = ("overlay" if in_price else "pane"), col, True
        indicators.append({"name": col, "kind": kind, "group": group,
                           "visible": visible, "values": _clean(num)})

    # trade signals
    signals = {"buy": [], "sell": [], "source": None}
    buy_c, sell_c = _find(upper, BUY_NAMES), _find(upper, SELL_NAMES)
    sig_c = _find(upper, SIGNAL_NAMES)
    if buy_c or sell_c:
        if buy_c:
            signals["buy"] = [int(i) for i in np.flatnonzero(pd.to_numeric(df[buy_c], errors="coerce").fillna(0).to_numpy() == 1)]
        if sell_c:
            signals["sell"] = [int(i) for i in np.flatnonzero(pd.to_numeric(df[sell_c], errors="coerce").fillna(0).to_numpy() == 1)]
        signals["source"] = "columns"
    elif sig_c:
        s = pd.to_numeric(df[sig_c], errors="coerce").fillna(0).to_numpy()
        signals["buy"] = [int(i) for i in np.flatnonzero(s == 1)]
        signals["sell"] = [int(i) for i in np.flatnonzero(s == -1)]
        signals["source"] = "columns"

    trend_c = _find(upper, TREND_NAMES)
    trend = _clean(pd.to_numeric(df[trend_c], errors="coerce")) if trend_c else None

    vol_c = _find(upper, {"VOLUME", "VOL"})
    volume = _clean(pd.to_numeric(df[vol_c], errors="coerce")) if vol_c else None

    # every other column, shown as-is in the Data Window
    plotted = {i["name"] for i in indicators}
    skip = {upper[k] for k in ("OPEN", "HIGH", "LOW", "CLOSE")} | {ts_col, vol_c}
    extras = []
    for col in df.columns:
        if col in plotted or col in skip:
            continue
        num = pd.to_numeric(df[col], errors="coerce")
        vals = _clean(num) if num.notna().any() else df[col].astype(str).tolist()
        extras.append({"name": col, "values": vals})

    return {
        "filename": filename,
        "rows": len(df),
        "timestamps": timestamps,
        "ohlc": ohlc,
        "volume": volume,
        "indicators": indicators,
        "extras": extras,
        "signals": signals,
        "trend": trend,          # used to draw Supertrend green/red + flip arrows
    }


@app.get("/")
def index():
    return FileResponse(BASE_DIR / "static" / "index.html")


@app.post("/api/upload")
async def upload(file: UploadFile = File(...)):
    raw = await file.read()
    if len(raw) > MAX_FILE_MB * 1024 * 1024:
        raise HTTPException(400, f"File too large (limit {MAX_FILE_MB} MB)")
    try:
        df = _read_file(file.filename or "", raw)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"Could not read file: {e}")
    return build_payload(df, file.filename)


@app.get("/api/health")
def health():
    return {"status": "ok", "max_rows": MAX_ROWS}
