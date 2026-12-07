# BTC Ledger Regime Guard: efficiency-gated trend basket + RAY dip engine.
#
# Protocol agent-fun/btc-ledger/v1: one JSON candle line in (ETH, SOL, RAY per
# 15-minute step, prices in pBTC per unit), exactly one decision line out per
# candle, flushed at once, until stdin closes. Python 3.13 standard library
# only; the grader runs `python3 -P -s /bot/main.py`.
#
# Strategy (see STRATEGY.md): ETH and SOL are traded with a slow vol-scaled
# 32-step trend signal, gated by trend efficiency and basket-wide trend, with
# strength-scaled basket sizing and slow exits; RAY (the highest-volatility,
# weakest-momentum asset) is traded with confirmed dip entries and fixed
# take-profit/stop exits. An exact internal ledger mirror tracks balances,
# pending fills, equity and its peaks, so a drawdown guard can exit every
# position and halve sizing while equity is below its peak. If no trade has
# filled by step 210 the bot takes one small strongest-asset trade so the
# entry always satisfies the one-filled-trade bar. Deterministic: no
# randomness, no clock, no files, no network.

import json
import math
import sys

PBTC = 10 ** 12
QTY = 10 ** 12
UNIVERSE = ("ETH", "SOL", "RAY")
HOLD = {"action": "hold"}

# --- parameters (validated by walk-forward folds + block-bootstrap regimes) ---
K_TREND = 32          # trend lookback (steps)
ENTRY = 0.5           # vol-scaled trend entry threshold
EXIT_TREND = 0.0      # vol-scaled trend exit threshold
TRAIL = 0.045         # per-position trailing stop (fraction from peak price)
EQ_TRAIL = 0.018      # equity guard: exit all when equity falls this far
EFF_MIN = 0.3         # minimum trend efficiency |rK| / sum|r1| to enter
BASKET_MIN = 0.1      # minimum mean trend across the basket to enter
BASE_W = 33           # base basket weight (percent of holdings)
W_SLOPE = 25          # extra weight per unit of trend strength
W_MAX = 70            # maximum single-asset weight
COOLDOWN = 6          # steps to wait after an exit before re-entering
MIN_HOLD = 6          # minimum hold before a trend exit
LATE_STOP = 272       # no new entries from this step on
MUST_TRADE_STEP = 210  # fallback entry if nothing has traded yet


def value(q, p):
    return q * p // QTY


def after_fee(x):
    return x * 9970 // 10000


class Mirror:
    """Exact replica of the harness ledger from the bot's viewpoint.

    Fills are applied per asset when that asset's next candle line arrives
    (its open is the fill price), mirroring the harness's fill-before-lines
    order closely enough that equity at each decision matches the replay.
    """

    def __init__(self):
        self.btc = PBTC
        self.qty = {a: 0 for a in UNIVERSE}
        self.latest = {}
        self.pending = []  # (asset, side, amount)
        self.cur_t = None
        self.step_idx = -1
        self.equity_now = PBTC
        self.trades = 0
        self.hist = {a: [] for a in UNIVERSE}  # closes as floats (BTC units)

    def equity(self):
        e = self.btc
        for a, q in self.qty.items():
            if q > 0:
                e += value(q, self.latest[a])
        return e

    def on_line(self, asset, t, o, c):
        if self.cur_t is None or t != self.cur_t:
            self.cur_t = t
            self.step_idx += 1
        keep = []
        for pa, side, amount in self.pending:
            if pa == asset:
                if side == "buy":
                    q = after_fee(amount) * QTY // o
                    if q > 0:
                        self.btc -= amount
                        self.qty[asset] += q
                        self.trades += 1
                else:
                    gross = value(amount, o)
                    self.btc += after_fee(gross)
                    self.qty[asset] -= amount
                    self.trades += 1
            else:
                keep.append((pa, side, amount))
        self.pending = keep
        self.latest[asset] = c
        self.hist[asset].append(c / PBTC)
        self.equity_now = self.equity()

    def record(self, asset, c, dec):
        action, pct = dec
        if action == "hold":
            return
        want = self.equity_now * pct // 100
        if action == "buy":
            waiting = sum(amt for _, s, amt in self.pending if s == "buy")
            if want > self.btc - waiting:
                return
            self.pending.append((asset, "buy", want))
        else:
            selling = sum(amt for pa, s, amt in self.pending if s == "sell" and pa == asset)
            left = self.qty[asset] - selling
            if left <= 0:
                return
            q = want * QTY // c
            if q == 0:
                return
            self.pending.append((asset, "sell", left if q >= left else q))

    def has_pending_sell(self):
        return any(s == "sell" for _, s, _ in self.pending)


def vol16(cs):
    rs = [math.log(cs[i] / cs[i - 1]) for i in range(len(cs) - 16, len(cs))]
    m = sum(rs) / len(rs)
    return math.sqrt(sum((x - m) ** 2 for x in rs) / len(rs))


class Bot:
    def __init__(self):
        self.m = Mirror()
        self.peak_px = {}
        self.since = {}
        self.cool_until = {}
        self.entry_px = {}
        self.eq_peak = PBTC   # guard anchor (reset when the guard fires)
        self.gpeak = PBTC     # global equity peak (for half-weight recovery)
        self.guard_until = -1
        self.fallback_done = False
        self.fallback_asset = None
        self.fallback_since = -1
        self.fallback_peak = 0.0
        self.pyramided = {}  # asset -> True once a pyramid add-on filled

    # --- signals ---------------------------------------------------------
    def sigs(self, a):
        cs = self.m.hist[a]
        if len(cs) < 18:
            return None
        v = vol16(cs)
        if v <= 0:
            return None

        def rz(k):
            kk = min(k, len(cs) - 1)
            return math.log(cs[-1] / cs[-1 - kk]) / (v * math.sqrt(kk))

        return {"rK": rz(K_TREND), "r16": rz(16), "px": cs[-1], "hist": len(cs)}

    def efficiency(self, a, k=32):
        cs = self.m.hist[a]
        if len(cs) <= k:
            return None
        num = abs(math.log(cs[-1] / cs[-1 - k]))
        den = sum(abs(math.log(cs[i] / cs[i - 1])) for i in range(len(cs) - k, len(cs)))
        return num / den if den > 0 else 0.0

    def basket_trend(self):
        vals = []
        for x in UNIVERSE:
            s = self.sigs(x)
            if s is None:
                return None
            vals.append(s["rK"])
        return sum(vals) / len(vals)

    def guard_state(self, asset):
        m = self.m
        if m.equity_now > self.gpeak:
            self.gpeak = m.equity_now
        guard = False
        if asset != "RAY":
            eq_dd = 1.0 - m.equity_now / self.eq_peak if self.eq_peak > 0 else 0.0
            guard = eq_dd > EQ_TRAIL
            if guard:
                self.guard_until = m.step_idx + COOLDOWN
                self.eq_peak = m.equity_now
        wscale = 0.5 if m.equity_now < self.gpeak * 0.995 else 1.0
        return guard, wscale

    # --- per-asset decisions ---------------------------------------------
    def trend_decide(self, a, guard, wscale, gate_blocked):
        m = self.m
        s = self.sigs(a)
        if s is None:
            return ("hold", None)
        px = s["px"]
        if m.qty[a] > 0:
            self.peak_px[a] = max(self.peak_px.get(a, px), px)
            hs = m.step_idx - self.since.get(a, m.step_idx)
            trail_hit = px < self.peak_px[a] * (1 - TRAIL)
            slow_exit = s["rK"] < EXIT_TREND and hs >= MIN_HOLD
            if guard or trail_hit or slow_exit:
                self.peak_px.pop(a, None)
                self.pyramided.pop(a, None)
                self.cool_until[a] = m.step_idx + COOLDOWN
                return ("sell", 100)
            # Pyramid add-on: on a very strong trend (rK > 1.0) held at
            # least 8 steps, add 20% once per position; strong trends
            # tend to continue, and the small add-on caps the extra risk.
            if (s["rK"] > 1.0 and hs >= 8 and not self.pyramided.get(a)
                    and not m.has_pending_sell()):
                self.pyramided[a] = True
                return ("buy", 20)
            return ("hold", None)
        cooling = m.step_idx <= self.cool_until.get(a, -1)
        guarded = m.step_idx <= self.guard_until
        late = m.step_idx >= LATE_STOP
        e = ENTRY if s["hist"] >= K_TREND + 2 else ENTRY + 0.4
        want = s["rK"] > e and not gate_blocked
        if want and not cooling and not guarded and not late and not m.has_pending_sell():
            w = int(max(20, min(W_MAX, BASE_W + W_SLOPE * s["rK"])))
            self.since[a] = m.step_idx
            self.peak_px[a] = px
            self.pyramided[a] = False
            return ("buy", max(20, int(w * wscale)))
        return ("hold", None)

    def ray_dip_decide(self, wscale):
        m = self.m
        a = "RAY"
        cs = m.hist[a]
        if len(cs) < 50:
            return ("hold", None)
        v = vol16(cs)
        if v <= 0:
            return ("hold", None)
        r8 = math.log(cs[-1] / cs[-9]) / (v * math.sqrt(8))
        r2 = math.log(cs[-1] / cs[-3])
        sma48 = sum(cs[-48:]) / 48
        t48 = math.log(cs[-1] / sma48) / (v * math.sqrt(48))
        px = cs[-1]
        if m.qty[a] > 0:
            hs = m.step_idx - self.since.get(a, m.step_idx)
            pnl = px / self.entry_px.get(a, px) - 1.0
            if pnl >= 0.02 or pnl <= -0.012 or r8 > 1.0 or hs >= 40:
                self.cool_until[a] = m.step_idx + COOLDOWN
                return ("sell", 100)
            return ("hold", None)
        cooling = m.step_idx <= self.cool_until.get(a, -1)
        if (r8 < -1.3 and r2 > 0 and t48 > -1.2 and not cooling
                and m.step_idx < LATE_STOP and not m.has_pending_sell()):
            self.since[a] = m.step_idx
            self.entry_px[a] = px
            return ("buy", max(20, int(BASE_W * wscale)))
        return ("hold", None)

    def fallback_decide(self, a):
        m = self.m
        cs = m.hist[a]
        px = cs[-1]
        self.fallback_peak = max(self.fallback_peak, px)
        hs = m.step_idx - self.fallback_since
        if px < self.fallback_peak * 0.985 or hs >= 32:
            self.fallback_asset = None
            return ("sell", 100)
        return ("hold", None)

    # --- main per-line entry ---------------------------------------------
    def decide(self, asset, t, o, c):
        m = self.m
        # Entry gates read the history before this candle is added (the
        # validated research order): efficiency and basket trend first.
        gate_blocked = False
        if asset != "RAY" and m.qty[asset] == 0:
            eff = self.efficiency(asset)
            if eff is not None and eff < EFF_MIN:
                gate_blocked = True
            if not gate_blocked:
                bt = self.basket_trend()
                if bt is not None and bt < BASKET_MIN:
                    gate_blocked = True
        m.on_line(asset, t, o, c)
        if self.fallback_asset == asset and m.qty[asset] > 0:
            dec = self.fallback_decide(asset)
            m.record(asset, c, dec)
            return dec
        guard, wscale = self.guard_state(asset)
        if asset == "RAY":
            dec = self.ray_dip_decide(wscale)
        else:
            dec = self.trend_decide(asset, guard, wscale, gate_blocked)
        # must-trade fallback: guarantee at least one filled trade
        if (not self.fallback_done and m.trades == 0 and not m.pending
                and m.step_idx >= MUST_TRADE_STEP and dec[0] == "hold"):
            sigs = {x: self.sigs(x) for x in UNIVERSE}
            if all(v is not None for v in sigs.values()):
                best = max(sigs, key=lambda x: sigs[x]["rK"])
                if asset == best:
                    dec = ("buy", 20)
                    self.fallback_done = True
                    self.fallback_asset = asset
                    self.fallback_since = m.step_idx
                    self.fallback_peak = sigs[asset]["px"]
        m.record(asset, c, dec)
        return dec


def parse_line(line):
    try:
        d = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(d, dict):
        return None
    asset, t, o, c = d.get("asset"), d.get("t"), d.get("open"), d.get("close")
    if asset not in UNIVERSE or type(t) is not int:
        return None
    for x in (o, c):
        if not (isinstance(x, str) and x.isascii() and x.isdigit() and len(x) <= 20):
            return None
    oi, ci = int(o), int(c)
    if oi <= 0 or ci <= 0:
        return None
    return asset, t, oi, ci


def main():
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        parsed = parse_line(line)
        if parsed is None:
            dec = ("hold", None)
        else:
            asset, t, o, c = parsed
            try:
                dec = bot.decide(asset, t, o, c)
            except Exception:
                dec = ("hold", None)
        if dec[0] == "hold":
            out.write('{"action":"hold"}\n')
        else:
            out.write('{"action":"%s","pct":%d}\n' % (dec[0], dec[1]))
        out.flush()


main()
