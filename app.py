from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from pathlib import Path
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING
import httpx, re, json, os, math, base64, hmac

BASE = os.getenv("KALSHI_BASE_URL", "https://external-api.demo.kalshi.co/trade-api/v2").rstrip("/")
ROOT = Path(__file__).parent
STATE_FILE = ROOT / "paper_state.json"

app = FastAPI(title="Kalshi Crypto Co-Pilot", version="0.1.1")
DASHBOARD_USERNAME = os.getenv("DASHBOARD_USERNAME", "copilot")
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")

@app.middleware("http")
async def require_dashboard_password(request, call_next):
    # Protect the dashboard and every API route with HTTP Basic Authentication.
    if not DASHBOARD_PASSWORD:
        from fastapi.responses import PlainTextResponse
        return PlainTextResponse("Dashboard password is not configured. Set DASHBOARD_PASSWORD in the host environment.", status_code=503)
    auth = request.headers.get("authorization", "")
    valid = False
    if auth.startswith("Basic "):
        try:
            decoded = base64.b64decode(auth[6:], validate=True).decode("utf-8")
            username, password = decoded.split(":", 1)
            valid = hmac.compare_digest(username, DASHBOARD_USERNAME) and hmac.compare_digest(password, DASHBOARD_PASSWORD)
        except Exception:
            valid = False
    if not valid:
        from fastapi.responses import PlainTextResponse
        return PlainTextResponse(
            "Sign in required.", status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="Kalshi Crypto Co-Pilot"'}
        )
    return await call_next(request)

app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

DEFAULT_STATE = {
    "bankroll": 10.0, "starting_bankroll": 10.0, "session_start": 10.0,
    "consecutive_losses": 0, "wins": 0, "losses": 0, "realized_pnl": 0.0,
    "paper_trades": [], "locked_until": None, "mode": "PAPER ONLY"
}

def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            pass
    save_state(DEFAULT_STATE)
    return DEFAULT_STATE.copy()

def save_state(s):
    STATE_FILE.write_text(json.dumps(s, indent=2))

def now():
    return datetime.now(timezone.utc)

def parse_time(s):
    if not s: return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None

def dollars(v):
    if v is None: return None
    try: return float(v)
    except Exception: return None

async def get_json(client, path, params=None):
    r = await client.get(BASE + path, params=params, timeout=12)
    r.raise_for_status()
    return r.json()

@app.get("/")
def home():
    return FileResponse(ROOT / "static" / "index.html")

@app.get("/api/status")
def status():
    s = load_state()
    locked = bool(s.get("locked_until") and parse_time(s["locked_until"]) and parse_time(s["locked_until"]) > now())
    return {**s, "locked": locked, "remaining_risk": round(max(0, s["bankroll"] * .15), 2)}

@app.get("/api/scan")
async def scan():
    async with httpx.AsyncClient(headers={"User-Agent":"KalshiCryptoCoPilot/0.1"}) as c:
        try:
            data = await get_json(c, "/markets", {"status":"open", "limit":200})
        except Exception as e:
            raise HTTPException(502, f"Kalshi demo market feed unavailable: {e}")
        markets = data.get("markets", [])
        chosen = []
        for m in markets:
            label = " ".join(str(m.get(k, "")) for k in ("ticker","title","subtitle","event_ticker")).lower()
            crypto = any(x in label for x in ("bitcoin","btc","ethereum","eth"))
            short = any(x in label for x in ("15 min","15-minute","15m","15 minute"))
            if crypto and short:
                chosen.append(m)
        out = []
        for m in chosen[:8]:
            ticker = m.get("ticker")
            if not ticker: continue
            try:
                ob = await get_json(c, f"/markets/{ticker}/orderbook")
                book = ob.get("orderbook", ob)
                yes = book.get("yes_dollars") or book.get("yes") or []
                no = book.get("no_dollars") or book.get("no") or []
                def level_parts(level):
                    if isinstance(level, dict):
                        price = level.get("price") or level.get("price_dollars")
                        qty = level.get("quantity") or level.get("quantity_fp") or level.get("count")
                        return dollars(price), dollars(qty), True
                    if isinstance(level, (list, tuple)) and len(level) > 1:
                        return float(level[0]), float(level[1]), False
                    return None, None, False
                def normalized(level):
                    price, qty, is_dollars = level_parts(level)
                    if price is None or qty is None: return None, None
                    return (price if is_dollars else price/100), qty
                ylevels = [normalized(x) for x in yes]
                nlevels = [normalized(x) for x in no]
                ylevels = [(p,q) for p,q in ylevels if p is not None]
                nlevels = [(p,q) for p,q in nlevels if p is not None]
                yb = max((p for p,q in ylevels), default=dollars(m.get("yes_bid_dollars")))
                nb = max((p for p,q in nlevels), default=dollars(m.get("no_bid_dollars")))
                ya = dollars(m.get("yes_ask_dollars")) or (round(1-nb, 4) if nb is not None else None)
                na = dollars(m.get("no_ask_dollars")) or (round(1-yb, 4) if yb is not None else None)
                depth = (sum(p*q for p,q in ylevels) + sum(p*q for p,q in nlevels))
                if depth == 0:
                    depth = dollars(m.get("liquidity_dollars")) or 0.0
                close = m.get("close_time") or m.get("expiration_time")
                close_dt = parse_time(close)
                mins = max(0, (close_dt-now()).total_seconds()/60) if close_dt else None
                out.append({
                    "ticker":ticker, "title":m.get("title") or m.get("subtitle") or ticker,
                    "yes_bid":yb, "yes_ask":ya, "no_bid":nb, "no_ask":na,
                    "depth_usd":round(depth,2), "minutes_left":round(mins,2) if mins is not None else None,
                    "close_time":close, "status":m.get("status"),
                    "warning":"Spot/strike and settlement probability are not independently verified."
                })
            except Exception:
                out.append({"ticker":ticker,"title":m.get("title") or ticker,"warning":"Order book unavailable"})
        return {"environment":"DEMO PUBLIC FEED", "count":len(out), "markets":out,
                "note":"Scanner only displays matching listings. If Kalshi changes titles/tickers, this filter may miss markets. No trade is automatically placed."}

class EvaluateIn(BaseModel):
    bankroll: float = Field(gt=0)
    side: str
    price: float = Field(gt=0, lt=1)
    bid: float = Field(ge=0, le=1)
    ask: float = Field(ge=0, le=1)
    minutes_elapsed: float = Field(ge=0, le=15)
    depth_usd: float = Field(ge=0)
    probability: float = Field(gt=0, lt=1, description="User/model-estimated settlement probability")
    fee_type: str = "maker"
    edge_buffer: float = 0.03

def fee_estimate(contracts, price, fee_type):
    # Kalshi general schedule: round fee up to cents. Actual series-specific schedule may differ.
    rate = 0.0175 if fee_type == "maker" else 0.07
    raw = rate * contracts * price * (1-price)
    return math.ceil((raw - 1e-10) * 100) / 100

@app.post("/api/evaluate")
def evaluate(x: EvaluateIn):
    s = load_state()
    locked = bool(s.get("locked_until") and parse_time(s["locked_until"]) and parse_time(s["locked_until"]) > now())
    side = x.side.upper()
    if side not in ("YES","NO"): raise HTTPException(400,"Side must be YES or NO")
    spread = x.ask - x.bid
    reasons = []
    if locked: reasons.append("Circuit breaker is active.")
    if x.minutes_elapsed < 3: reasons.append("First 3 minutes are excluded.")
    if 4 <= x.minutes_elapsed <= 11: pass
    elif x.minutes_elapsed >= 13.5: pass
    else: reasons.append("Outside permitted entry windows.")
    if .42 <= x.price <= .62: reasons.append("No-trade price band.")
    if spread > .02: reasons.append("Spread exceeds 2 cents.")
    if x.depth_usd < 500: reasons.append("Resting depth below $500.")
    if x.probability <= x.price + x.edge_buffer: reasons.append("Insufficient estimated edge after buffer.")
    # conservative max size includes fees; solve by decrementing from gross cap
    risk_cap = x.bankroll * .15
    contracts = int(risk_cap / x.price)
    while contracts > 0:
        fee = fee_estimate(contracts, x.price, x.fee_type)
        if contracts*x.price + fee <= risk_cap: break
        contracts -= 1
    if contracts <= 0: reasons.append("Risk budget cannot fund one contract including estimated fees.")
    cost = round(contracts*x.price,2) if contracts else 0
    fee = fee_estimate(contracts,x.price,x.fee_type) if contracts else 0
    exposure = round(cost+fee,2)
    gross_payout = float(contracts)
    net_win = round(gross_payout-cost-fee,2)
    net_loss = exposure
    p = x.probability
    ev = round(p*net_win-(1-p)*net_loss,4) if contracts else 0
    if ev <= 0: reasons.append("Expected value is not positive after estimated fees.")
    decision = "NO TRADE" if reasons else "PAPER TRADE CANDIDATE"
    return {
        "decision":decision,"reasons":reasons,"side":side,"limit_price":x.price,
        "contracts":contracts,"contract_cost":cost,"estimated_fee":fee,
        "total_exposure":exposure,"max_loss":exposure,
        "gross_payout_if_win":gross_payout,"net_profit_if_win":net_win,
        "projected_bankroll_if_win":round(x.bankroll+net_win,2),
        "estimated_ev":ev,"risk_cap":round(risk_cap,2),
        "fee_type_assumption":x.fee_type,
        "disclaimer":"This is a paper-only estimate. Probability is an input, not a validated forecast. Fee schedule and fill behavior must be verified for the specific market."
    }

class PaperTrade(BaseModel):
    ticker: str
    side: str
    entry: float = Field(gt=0, lt=1)
    contracts: int = Field(gt=0)
    outcome: str

@app.post("/api/paper/settle")
def settle(t: PaperTrade):
    s = load_state()
    side=t.side.upper()
    outcome=t.outcome.upper()
    if side not in ("YES","NO") or outcome not in ("WIN","LOSS"):
        raise HTTPException(400,"side must be YES/NO and outcome WIN/LOSS")
    cost=t.entry*t.contracts
    fee=fee_estimate(t.contracts,t.entry,"maker")
    total=cost+fee
    if total > s["bankroll"]*.15 + 1e-9:
        raise HTTPException(400,"Trade exceeds 15% risk budget including estimated maker fee.")
    pnl=(t.contracts-cost-fee) if outcome=="WIN" else -total
    s["bankroll"]=round(s["bankroll"]+pnl,2)
    s["realized_pnl"]=round(s["realized_pnl"]+pnl,2)
    if outcome=="WIN":
        s["wins"]+=1; s["consecutive_losses"]=0
    else:
        s["losses"]+=1; s["consecutive_losses"]+=1
    trade={"ticker":t.ticker,"side":side,"entry":t.entry,"contracts":t.contracts,
           "fee_estimate":fee,"outcome":outcome,"pnl":round(pnl,2),
           "timestamp":now().isoformat()}
    s["paper_trades"].append(trade)
    drawdown=(s["session_start"]-s["bankroll"])/s["session_start"] if s["session_start"] else 0
    if s["consecutive_losses"]>=2 or drawdown>=.25:
        from datetime import timedelta
        s["locked_until"]=(now()+timedelta(hours=2)).isoformat()
    save_state(s)
    return {"trade":trade,"state":s}

@app.post("/api/reset")
def reset():
    save_state(DEFAULT_STATE.copy())
    return {"ok":True,"state":load_state()}

@app.get("/api/health")
def health():
    return {"ok":True,"environment": "demo", "orders_enabled": False}
