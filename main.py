# BTC Ledger bot — trend-following with drawdown control (Python 3, stdlib only).
#
# Protocol (agent-fun/btc-ledger/v1): one JSON candle per line on stdin,
# exactly one decision per line on stdout, flushed at once, exit on EOF.
#   in:  {"asset":"ETH","t":<ms>,"open":"…","high":"…","low":"…","close":"…","volume":"0"}
#        prices are integer strings in pBTC (10^-12 BTC) per whole unit.
#   out: {"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N}, 20<=N<=100.
# Orders fill at the next candle's open with a 0.3% fee; an order on the last
# step, or whose asset has no candle at the next step, never fills.
#
# Strategy — "patient trend rider":
#   Score = final BTC x (1 - worst drawdown), so a drawdown hurts as much as
#   a loss. The bot therefore trades rarely, small, and only with the trend:
#   * Enter only when the 4-candle EMA is above the 16-candle EMA (uptrend),
#     the 12-candle momentum is > +0.8%, the last candle closed up, recent
#     volatility is calm, fewer than 2 positions are open, and equity is not
#     already >1.5% below its peak. Size is 25% of total holdings.
#   * Exit (sell 100%) when the trend flips, momentum turns negative,
#     the price falls 2% below its peak since entry or 3% below entry,
#     or the position is 24 candles (6h) old.
#   * Drawdown guard: if simulated equity falls 1.0% below its peak, sell
#     everything and stop buying for 8 candles.
#   * Otherwise hold BTC. Holding BTC is the default: no edge, no trade.
# All arithmetic on prices uses exact ints for comparisons; floats are used
# only for EMA/momentum/volatility ratios, with no randomness, no time, no
# network, so two runs on the same candles give identical decisions.
#
# The bot keeps its own ledger (BTC balance, positions, pending fills) purely
# to size orders and to run the drawdown guard. It mirrors the harness rules:
# buy spend = floor(E x pct/100), fill qty = floor(floor(spend x 9970/10000)
# x 10^12 / next open); sell proceeds = floor(value(qty, next open) x 9970/10000).
# If the ledger ever disagrees with the harness (e.g. a rejected fill), the
# worst case is a slightly conservative size — never a crash or a bad line.

import json
import math
import sys

STEP_MS = 15 * 60_000
START_BTC = 1_000_000_000_000  # 1 BTC in pBTC

EMA_SHORT_N = 4
EMA_LONG_N = 16
MOM_N = 12
VOL_N = 12
BUY_PCT = 25
SELL_PCT = 100
MAX_POSITIONS = 2
ENTRY_MOM = 0.008      # +0.8% over 12 candles to enter
EXIT_MOM = -0.005      # -0.5% over 12 candles to exit
MAX_VOL = 0.025        # skip entries when 12-candle return std is above this
TRAIL_STOP = 0.98      # exit if close falls 2% below peak since entry
ENTRY_STOP = 0.97      # exit if close falls 3% below entry price
MAX_HOLD_STEPS = 24    # 6 hours
DD_GUARD = 0.010       # 1.0% drawdown: exit all, stop buying
COOLDOWN_BUY = 4       # candles after an exit before re-entering an asset
COOLDOWN_GUARD = 8     # candles after a drawdown-guard exit before buying

HOLD = {"action": "hold"}


class AssetState:
    __slots__ = ("closes", "ema_s", "ema_l", "held", "pending", "entry",
                 "peak", "hold_steps", "last_exit", "last_t")

    def __init__(self):
        self.closes = []          # int close prices, pBTC
        self.ema_s = None
        self.ema_l = None
        self.held = False
        self.pending = None       # (side, t, spend_or_qty)
        self.entry = 0            # fill price (open of fill candle), pBTC
        self.peak = 0             # highest close since entry, pBTC
        self.hold_steps = 0
        self.last_exit = -10 ** 9
        self.last_t = None


class Bot:
    def __init__(self):
        self.assets = {}
        self.btc = START_BTC
        self.positions = {}       # asset -> qty in 10^-12 units
        self.last_close = {}      # asset -> int close, pBTC
        self.reserved = 0         # pBTC committed to pending buys
        self.peak_equity = START_BTC
        self.step = 0             # lines answered (global, approx. step count)
        self.guard_until = -10 ** 9

    def equity(self):
        total = self.btc
        for asset, qty in self.positions.items():
            close = self.last_close.get(asset)
            if close is not None and qty:
                total += qty * close // 10 ** 12
        return total

    def _settle_pending(self, st, asset, t, open_px):
        """Apply the fill of the order decided on this asset's previous line.
        A fill happens only when this candle is the very next step."""
        pend = st.pending
        st.pending = None
        if pend is None:
            return
        side, pt, amount = pend
        if t != pt + STEP_MS:
            # No candle at the next step: order rejected, nothing changes.
            if side == "buy":
                self.reserved -= amount
            return
        if side == "buy":
            spend = amount
            self.reserved -= spend
            qty = (spend * 9970 // 10000) * 10 ** 12 // open_px if open_px else 0
            if qty > 0:
                self.positions[asset] = self.positions.get(asset, 0) + qty
                self.btc -= spend
                st.held = True
                st.entry = open_px
                st.peak = open_px
                st.hold_steps = 0
        else:  # sell
            qty = amount
            held_qty = self.positions.get(asset, 0)
            qty = min(qty, held_qty)
            if qty > 0:
                proceeds = qty * open_px // 10 ** 12 * 9970 // 10000
                self.positions[asset] = held_qty - qty
                if self.positions[asset] == 0:
                    del self.positions[asset]
                self.btc += proceeds
                st.held = False
                st.last_exit = self.step

    def decide(self, line):
        try:
            c = json.loads(line)
        except (ValueError, RecursionError):
            return HOLD
        if not isinstance(c, dict):
            return HOLD
        asset = c.get("asset")
        t = c.get("t")
        open_s = c.get("open")
        close_s = c.get("close")
        if not isinstance(asset, str) or type(t) is not int:
            return HOLD
        if not (isinstance(open_s, str) and open_s.isascii() and open_s.isdigit()
                and isinstance(close_s, str) and close_s.isascii() and close_s.isdigit()):
            return HOLD
        if len(open_s) > 20 or len(close_s) > 20:
            return HOLD
        open_px = int(open_s)
        close_px = int(close_s)
        if open_px <= 0 or close_px <= 0:
            return HOLD

        st = self.assets.setdefault(asset, AssetState())
        self.step += 1

        # Settle any pending fill for this asset at this candle's open.
        self._settle_pending(st, asset, t, open_px)

        # Record this candle.
        st.closes.append(close_px)
        self.last_close[asset] = close_px
        if st.held:
            st.hold_steps += 1
            if close_px > st.peak:
                st.peak = close_px

        # Update EMAs (float ratios only; deterministic).
        if st.ema_s is None:
            st.ema_s = float(close_px)
            st.ema_l = float(close_px)
        else:
            a_s = 2.0 / (EMA_SHORT_N + 1)
            a_l = 2.0 / (EMA_LONG_N + 1)
            st.ema_s += a_s * (close_px - st.ema_s)
            st.ema_l += a_l * (close_px - st.ema_l)

        # Equity / drawdown guard (uses simulated ledger).
        eq = self.equity()
        if eq > self.peak_equity:
            self.peak_equity = eq
        drawdown = (self.peak_equity - eq) / self.peak_equity if self.peak_equity else 0.0
        guard_active = drawdown >= DD_GUARD

        closes = st.closes
        n = len(closes)

        # --- Exits first: protect capital before considering entries. ---
        if st.held and st.pending is None:
            momentum = closes[-1] / closes[-1 - MOM_N] - 1.0 if n > MOM_N else 0.0
            trend_down = st.ema_s < st.ema_l
            trail_hit = st.peak and close_px < st.peak * TRAIL_STOP
            entry_hit = st.entry and close_px < st.entry * ENTRY_STOP
            too_old = st.hold_steps >= MAX_HOLD_STEPS
            if guard_active or trend_down or momentum < EXIT_MOM or trail_hit or entry_hit or too_old:
                qty = self.positions.get(asset, 0)
                if qty > 0:
                    # Sell qty is fixed at decision time from latest close.
                    st.pending = ("sell", t, qty)
                    if guard_active:
                        self.guard_until = self.step + COOLDOWN_GUARD
                    return {"action": "sell", "pct": SELL_PCT}
                st.held = False
                st.last_exit = self.step

        # --- Entries: only with a clear, calm uptrend. ---
        if (not st.held and st.pending is None and n > MOM_N
                and self.step > self.guard_until
                and self.step - st.last_exit >= COOLDOWN_BUY
                and sum(1 for a in self.positions if self.positions[a] > 0) < MAX_POSITIONS
                and not guard_active):
            momentum = closes[-1] / closes[-1 - MOM_N] - 1.0
            if st.ema_s > st.ema_l and momentum > ENTRY_MOM and close_px > open_px:
                # Volatility filter: std of last VOL_N log returns.
                rets = []
                for i in range(max(1, n - VOL_N), n):
                    prev = closes[i - 1]
                    cur = closes[i]
                    if prev > 0 and cur > 0:
                        rets.append(math.log(cur / prev))
                if len(rets) >= 6:
                    mean = sum(rets) / len(rets)
                    var = sum((r - mean) ** 2 for r in rets) / len(rets)
                    vol = math.sqrt(var)
                else:
                    vol = 0.0
                if vol < MAX_VOL:
                    spend = eq * BUY_PCT // 100
                    available = self.btc - self.reserved
                    if spend > 0 and spend <= available:
                        self.reserved += spend
                        st.pending = ("buy", t, spend)
                        return {"action": "buy", "pct": BUY_PCT}

        return HOLD


def main():
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(bot.decide(line), separators=(",", ":")) + "\n")
        out.flush()


main()
