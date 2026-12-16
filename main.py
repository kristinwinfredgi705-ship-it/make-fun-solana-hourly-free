"""Hourly Solana bars bot for the agent-fun/bars-replay/v1 hello/batch protocol.

Paper strategy only: it reads the bars the harness sends, keeps its own
history, and answers every batch with orders. No network, no clock, no
randomness, so two runs on the same bars produce the same orders.

Idea, in one paragraph: the prize bar is beating buy-and-hold over a
72-hour forward window, so the bot first buys a broad basket (it cannot
beat a rising market from cash), then spends the rest of the window
rotating that basket toward whatever is actually trending. Losers are
cut by a volatility-scaled stop, winners are protected by a trailing
stop, and fresh money only chases risk-adjusted momentum that clears a
volatility filter. Position size shrinks as hourly volatility grows,
which keeps any single memecoin from dominating the drawdown.

Revision notes (second pass, still no fitted parameters): the opening
basket and the rotation targets carry a little more beta, because the
hard case for beating buy-and-hold is a rising market, while a falling
one is already handled by the stops. In exchange, entries got pickier
-- relative strength versus the median coin, no buying a vertical
spike or a price stretched far above its average, no fresh entries in
the last hours of the known 72-hour window -- and exits got calmer,
with trend breaks needing confirmation and dead money rotated out
instead of held out of habit. Every threshold stayed round.
"""

import json
import math
import sys

# --------------------------------------------------------------------------
# Tunables. Deliberately round, generic numbers: nothing here was fitted
# to the dev window, because the scored window is 72 future hours and a
# parameter that only works on one past window is worse than a plain one.
# --------------------------------------------------------------------------

# Opening basket weights (share of equity). Majors get more than
# memecoins because their hourly moves are smaller. The basket starts
# about 70% invested: the first bar carries no trend information, so
# the last slice of money is committed later, once momentum confirms
# which way the window is actually going, while the opening stake is
# large enough not to lag a rally that starts immediately. Beating
# buy-and-hold is hardest exactly when the market rises, so the bot
# errs toward owning the market early and lets the stops -- not a
# timid opening -- do the downside work.
OPENING_WEIGHTS = {
    "SOL": 0.14,
    "WETH": 0.12,
    "JITOSOL": 0.11,
    "RAY": 0.095,
    "WIF": 0.08,
    "POPCAT": 0.08,
    "FARTCOIN": 0.075,
}
OPENING_FALLBACK_WEIGHT = 0.08  # any symbol the table above does not name
OPENING_SKIP_MOM12 = -0.03  # with warm-up history, skip a coin already
                            # down 3% over 12 bars and still trending down

MAX_POSITIONS = 4          # after the opening, concentrate on the best few
TARGET_WEIGHTS = (0.25, 0.24, 0.21, 0.18)  # by momentum rank, best first
MIN_TRADE_SHARE = 0.035    # ignore rebalances smaller than 3.5% of equity;
                           # small top-ups mostly pay fees to stand still
CASH_RESERVE_SHARE = 0.02  # never spend the last 2% of equity
BUY_SLIPPAGE_BPS = 80      # refuse a buy that gaps far above the last close
SELL_SLIPPAGE_BPS = 200    # exits should fill even in a fast move

STOP_FLOOR = 0.018         # hard stop is at least 1.8% below average cost
STOP_CAP = 0.045           # ... and at most 4.5%, however wild the coin is
TRAIL_FLOOR = 0.015        # trailing stop at least 1.5% below the peak
TRAIL_CAP = 0.035
TRAIL_ARM_GAIN = 0.03      # trailing stop only arms after a 3% run-up
COOLDOWN_BARS = 10         # bars to sit out after a stop-out
SOFT_EXIT_COOLDOWN_BARS = 8  # trend/time exits may re-enter a bit sooner
MIN_HOLD_BARS = 3          # give a fresh position a few bars before judging
ADD_GAP_BARS = 6           # minimum bars between two buys of one symbol
DEAD_MONEY_BARS = 20       # held this long with no gain and no momentum:
                           # rotate the capital somewhere it can work

ENTRY_SCORE = 1.0          # risk-adjusted momentum a fresh entry must
                           # clear: a round trip costs fees and slippage,
                           # so a marginal signal is a losing trade
ADD_SCORE = 0.5            # ... and the lower bar for adding to a winner
REGIME_ADD_SCORE = 1.2     # in a falling-median regime only a standout
                           # held winner may still be added to
ENTRY_MOMENTUM_6H = 0.008  # a new entry needs +0.8% over the last 6 bars
ENTRY_MOMENTUM_3H_FLOOR = -0.004  # ... and must not be falling right now
ENTRY_VOL_CAP = 0.02       # ... and hourly volatility under 2%
SPIKE_FLOOR = 0.025        # never buy the bar right after a vertical
SPIKE_VOL_MULT = 3.0       # move: last return above max(2.5%, 3x vol)
EXTENSION_FLOOR = 0.04     # nor a price stretched this far above its
EXTENSION_VOL_MULT = 3.5   # 12-bar average (or 3.5x vol, if larger)
MIN_BREADTH = 3            # fresh entries need at least this many
                           # symbols trending up: one green coin in a
                           # red market is usually a bounce, not a trend
REGIME_MOMENTUM_12H = -0.01  # median 12h momentum below this: no new buys
PORTFOLIO_DRAWDOWN_EXIT = 0.10  # equity 10% off its peak: go to cash
PORTFOLIO_COOLDOWN_BARS = 8
WINDOW_BARS = 72           # the scored window this bot is built for
LATE_FRESH_BAR = 66        # no fresh entries in the last 6 bars: a new
LATE_ADD_BAR = 69          # position cannot earn its round-trip fees back
TRADE_COUNT_FLOOR = 10     # guardrail is 8 trades; aim a little above it
TRADE_COUNT_CHECK_BAR = 40


def mean(values):
    return sum(values) / len(values) if values else 0.0


def stdev(values):
    if len(values) < 2:
        return 0.0
    centre = mean(values)
    return math.sqrt(sum((v - centre) ** 2 for v in values) / (len(values) - 1))


def ema(values, span):
    """Exponential moving average of the tail of values, seeded plainly."""
    if not values:
        return 0.0
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for value in values[1:]:
        out = alpha * value + (1.0 - alpha) * out
    return out


class SymbolTrack:
    """Everything the bot remembers about one symbol's bars."""

    def __init__(self, symbol, price_scale, qty_scale):
        self.symbol = symbol
        self.price_scale = price_scale
        self.qty_scale = qty_scale
        self.closes = []        # float closes, oldest first
        self.peak_close = 0.0   # highest close since the position opened
        self.opened_bar = -1    # seq when the current position first appeared
        self.last_buy_bar = -99
        self.cooldown_until = -1

    def add_bar(self, bar):
        close = int(bar["c"]) / (10 ** self.price_scale)
        if close > 0:
            self.closes.append(close)
        return close

    @property
    def close(self):
        return self.closes[-1] if self.closes else 0.0

    def momentum(self, bars_back):
        """Return over the last bars_back bars, or None without history."""
        if len(self.closes) <= bars_back or self.closes[-1 - bars_back] <= 0:
            return None
        return self.closes[-1] / self.closes[-1 - bars_back] - 1.0

    def hourly_vol(self, window=12):
        """Stdev of the last `window` hourly log returns."""
        closes = self.closes[-(window + 1):]
        if len(closes) < 4:
            return 0.008  # neutral prior until a few bars exist
        returns = [
            math.log(closes[i] / closes[i - 1])
            for i in range(1, len(closes))
            if closes[i] > 0 and closes[i - 1] > 0
        ]
        return stdev(returns) if returns else 0.008

    def last_return(self):
        """Return of the most recent bar, or 0.0 without two closes."""
        if len(self.closes) < 2 or self.closes[-2] <= 0:
            return 0.0
        return self.closes[-1] / self.closes[-2] - 1.0

    def extension(self):
        """How far the close sits above its 12-bar EMA, as a fraction.

        A large positive value means the move already happened; buying
        there pays the spike and inherits the pullback.
        """
        if len(self.closes) < 8:
            return 0.0
        average = ema(self.closes[-24:], 12)
        return self.closes[-1] / average - 1.0 if average > 0 else 0.0

    def trend_up(self):
        """Fast EMA above slow EMA, or price above its short average early on."""
        closes = self.closes
        if len(closes) >= 12:
            return ema(closes[-24:], 4) > ema(closes[-24:], 12)
        if len(closes) >= 4:
            return closes[-1] > mean(closes[-4:])
        return True

    def score(self):
        """Risk-adjusted momentum: recent return per unit of hourly noise.

        Blends 6-, 12- and (once it exists) 24-bar lookbacks so one
        loud hour cannot dominate and a move that is only old news
        fades, and divides by volatility so a calm +2% outranks a
        chaotic +2%. Returns None when there is too little history.
        """
        mom6 = self.momentum(6)
        if mom6 is None:
            mom3 = self.momentum(3)
            if mom3 is None:
                return None
            blended = mom3
            horizon = 3.0
        else:
            mom12 = self.momentum(12)
            mom24 = self.momentum(24)
            if mom12 is not None and mom24 is not None:
                blended = 0.5 * mom6 + 0.3 * mom12 + 0.2 * mom24
                horizon = 10.0
            elif mom12 is not None:
                blended = 0.65 * mom6 + 0.35 * mom12
                horizon = 8.0
            else:
                blended = mom6
                horizon = 6.0
        vol = max(self.hourly_vol(), 0.002)
        return blended / (vol * math.sqrt(horizon))


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.quote_scale = hello["capital"]["quote_scale"]
        self.max_weight = hello["caps"]["max_weight_bps"] / 10000.0
        self.max_orders = hello["caps"]["max_orders_per_bar"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup_bars = hello.get("warmup_bars", 0)
        self.tracks = {
            entry["symbol"]: SymbolTrack(
                entry["symbol"], entry["price_scale"], entry["qty_scale"]
            )
            for entry in hello["symbols"]
        }
        self.seq = -1
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}     # symbol -> (qty int, cost quote units int)
        self.filled_trades = 0
        self.equity_peak = self.equity
        self.flat_until = -1    # portfolio-level cooldown after a big drawdown
        self.opened = False     # opening basket already sent
        self.order_counter = 0

    # -- account helpers ---------------------------------------------------

    def position_value(self, symbol):
        """Quote units the held quantity is worth at the latest close."""
        held = self.positions.get(symbol)
        track = self.tracks.get(symbol)
        if not held or track is None or track.close <= 0:
            return 0
        qty, _cost = held
        tokens = qty / (10 ** track.qty_scale)
        return int(tokens * track.close * (10 ** self.quote_scale))

    def average_cost_price(self, symbol):
        held = self.positions.get(symbol)
        track = self.tracks.get(symbol)
        if not held or track is None or held[0] <= 0:
            return 0.0
        qty, cost = held
        tokens = qty / (10 ** track.qty_scale)
        spent = cost / (10 ** self.quote_scale)
        return spent / tokens if tokens > 0 else 0.0

    def next_client_id(self):
        self.order_counter += 1
        return "b%d" % self.order_counter

    def buy_order(self, symbol, notional):
        return {
            "side": "buy",
            "client_id": self.next_client_id(),
            "symbol": symbol,
            "notional_quote_units": str(int(notional)),
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        }

    def sell_order(self, symbol, qty):
        return {
            "side": "sell",
            "client_id": self.next_client_id(),
            "symbol": symbol,
            "qty": str(int(qty)),
            "max_slippage_bps": SELL_SLIPPAGE_BPS,
        }

    # -- per-batch decision -------------------------------------------------

    def on_batch(self, batch):
        self.seq = batch["seq"]
        for bar in batch["bars"]:
            track = self.tracks.get(bar["symbol"])
            if track is not None:
                track.add_bar(bar)
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled_trades += 1
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            pos["symbol"]: (int(pos["qty"]), int(pos["cost_quote_units"]))
            for pos in account["positions"]
            if int(pos["qty"]) > 0
        }
        self.equity_peak = max(self.equity_peak, self.equity)
        for symbol, track in self.tracks.items():
            if symbol in self.positions:
                if track.opened_bar < 0:
                    track.opened_bar = self.seq
                    track.peak_close = track.close
                track.peak_close = max(track.peak_close, track.close)
            else:
                track.opened_bar = -1
                track.peak_close = 0.0

        if self.seq < self.warmup_bars:
            return []  # orders on warm-up bars are rejected; just learn
        if not self.opened:
            return self.opening_basket()
        orders = self.risk_exits()
        if len(orders) < self.max_orders:
            orders.extend(self.entries(exclude={o["symbol"] for o in orders}))
        return orders[: self.max_orders]

    def opening_basket(self):
        """First tradable bar: buy the broad basket, majors first."""
        self.opened = True
        orders = []
        spendable = self.cash - int(self.equity * CASH_RESERVE_SHARE)
        for symbol in sorted(self.tracks, key=lambda s: -OPENING_WEIGHTS.get(s, 0)):
            track = self.tracks[symbol]
            if track.close <= 0 or len(orders) >= self.max_orders:
                continue
            # Only when warm-up bars gave real history: a coin already
            # down hard and still trending down is left for the
            # momentum entries to judge later, not bought blind.
            mom12 = track.momentum(12)
            if mom12 is not None and mom12 < OPENING_SKIP_MOM12 \
                    and not track.trend_up():
                continue
            weight = min(
                OPENING_WEIGHTS.get(symbol, OPENING_FALLBACK_WEIGHT),
                self.max_weight * 0.98,
            )
            notional = min(int(self.equity * weight), spendable)
            if notional < max(self.min_notional, int(self.equity * MIN_TRADE_SHARE)):
                continue
            orders.append(self.buy_order(symbol, notional))
            spendable -= notional
            # Deliberately no last_buy_bar stamp: the opening basket is
            # stage one of a staged deployment, and the add-gap clock
            # should not delay stage two once momentum confirms.
        return orders

    def risk_exits(self):
        """Stops first: hard stop, trailing stop, broken trend, big drawdown."""
        orders = []
        drawdown = 0.0
        if self.equity_peak > 0:
            drawdown = 1.0 - self.equity / self.equity_peak
        panic = drawdown >= PORTFOLIO_DRAWDOWN_EXIT and self.seq > self.flat_until
        if panic:
            self.flat_until = self.seq + PORTFOLIO_COOLDOWN_BARS
        for symbol in sorted(self.positions):
            track = self.tracks[symbol]
            qty, _cost = self.positions[symbol]
            if track.close <= 0 or qty <= 0:
                continue
            held_bars = self.seq - track.opened_bar if track.opened_bar >= 0 else 99
            vol = track.hourly_vol()
            cost_price = self.average_cost_price(symbol)
            reason = None
            if panic:
                reason = "portfolio drawdown"
            elif cost_price > 0:
                stop = min(max(2.5 * vol, STOP_FLOOR), STOP_CAP)
                if track.close <= cost_price * (1.0 - stop):
                    reason = "hard stop"
            if reason is None and track.peak_close > 0 and cost_price > 0:
                run_up = track.peak_close / cost_price - 1.0
                trail = min(max(2.0 * vol, TRAIL_FLOOR), TRAIL_CAP)
                if run_up >= 0.08:
                    # A position already up 8% has something worth
                    # keeping: tighten the trail so a reversal gives
                    # back less of it.
                    trail = min(trail, max(0.012, 1.5 * vol))
                if run_up >= TRAIL_ARM_GAIN and track.close <= track.peak_close * (1.0 - trail):
                    reason = "trailing stop"
            if reason is None and held_bars >= MIN_HOLD_BARS:
                # Trend break needs confirmation on two horizons, so a
                # single soft patch inside an intact move does not
                # churn the book and pay fees both ways.
                mom6 = track.momentum(6)
                mom3 = track.momentum(3)
                if mom6 is not None and mom6 < -0.008 \
                        and mom3 is not None and mom3 < 0 \
                        and not track.trend_up():
                    reason = "trend break"
            if reason is None and held_bars >= DEAD_MONEY_BARS \
                    and cost_price > 0 \
                    and track.close < cost_price * 1.005:
                score = track.score()
                if score is not None and score < -0.5:
                    # Clearly negative, not merely below zero: in a
                    # flat market half of all scores are below zero,
                    # and rotating on that alone just pays fees.
                    reason = "dead money"
            if reason is not None and len(orders) < self.max_orders:
                orders.append(self.sell_order(symbol, qty))
                if reason in ("trend break", "dead money"):
                    track.cooldown_until = self.seq + SOFT_EXIT_COOLDOWN_BARS
                else:
                    track.cooldown_until = self.seq + COOLDOWN_BARS
        return orders

    def market_regime_down(self):
        """True when the median symbol is falling over 12 bars.

        These coins share one market factor; when the typical coin is
        down over half a day, a single coin's green hours are usually
        a bounce inside a downtrend, and buying bounces is how a
        momentum bot bleeds fees and stop-outs. New buys wait for the
        median to stop falling. Held winners are unaffected: exits
        are handled by the stops, adds by their own score bar.
        """
        momenta = []
        for track in self.tracks.values():
            mom12 = track.momentum(12)
            if mom12 is not None:
                momenta.append(mom12)
        if len(momenta) < 3:
            return False
        momenta.sort()
        median = momenta[len(momenta) // 2]
        return median < REGIME_MOMENTUM_12H

    def entries(self, exclude):
        """Rotate toward risk-adjusted momentum, sized down by volatility."""
        if self.seq <= self.flat_until:
            return []
        regime_down = self.market_regime_down()
        traded_bar = self.seq - self.warmup_bars
        # Relative strength and breadth, from the same bars: a fresh
        # entry should be beating the typical coin, in a market where
        # more than a lone coin is trending up.
        mom6_all = sorted(
            m for m in (t.momentum(6) for t in self.tracks.values())
            if m is not None
        )
        median_mom6 = mom6_all[len(mom6_all) // 2] if mom6_all else None
        breadth = sum(1 for t in self.tracks.values()
                      if t.close > 0 and t.trend_up())
        held = [s for s in self.positions if s not in exclude]
        ranked = []
        for symbol, track in self.tracks.items():
            if symbol in exclude or track.close <= 0:
                continue
            score = track.score()
            if score is not None:
                ranked.append((score, symbol))
        ranked.sort(reverse=True)
        orders = []
        spendable = self.cash - int(self.equity * CASH_RESERVE_SHARE)
        # A sell in this same reply does not fund a buy, so spendable is
        # only the cash already in hand; rotation money arrives next bar.
        for rank, (score, symbol) in enumerate(ranked):
            if len(orders) >= self.max_orders - len(exclude):
                break
            track = self.tracks[symbol]
            is_held = symbol in held
            # Fresh money concentrates on the top few, but a held winner
            # may be topped up at any rank: in a broad rally every name
            # is rising, and refusing to add past fourth place would
            # leave cash idle while buy-and-hold stays fully invested.
            if rank >= MAX_POSITIONS and not is_held:
                continue
            if not is_held and len(held) + len([o for o in orders if o["side"] == "buy" and o["symbol"] not in held]) >= MAX_POSITIONS:
                continue
            if self.seq - track.last_buy_bar < ADD_GAP_BARS and is_held:
                continue
            mom3 = track.momentum(3)
            mom6 = track.momentum(6)
            mom12 = track.momentum(12)
            vol = track.hourly_vol()
            # No chasing a vertical bar or a price stretched far above
            # its average, for fresh entries or adds alike: the next
            # bar after a spike is where momentum entries go to die.
            chasing = (
                track.last_return() > max(SPIKE_FLOOR, SPIKE_VOL_MULT * vol)
                or track.extension()
                > max(EXTENSION_FLOOR, EXTENSION_VOL_MULT * vol)
            )
            fresh_ok = (
                score > ENTRY_SCORE
                and track.trend_up()
                and vol <= ENTRY_VOL_CAP
                and (mom6 is None or mom6 > ENTRY_MOMENTUM_6H)
                and (mom3 is None or mom3 > ENTRY_MOMENTUM_3H_FLOOR)
                and (mom12 is None or mom12 > 0)
                and (median_mom6 is None or mom6 is None
                     or mom6 >= median_mom6)
                and breadth >= MIN_BREADTH
                and not chasing
                and traded_bar < LATE_FRESH_BAR
                and self.seq > track.cooldown_until
                and not regime_down
            )
            if not is_held and not fresh_ok:
                continue
            if is_held:
                # Never add to a position momentum has abandoned, never
                # chase a spike, and stop adding near the window's end.
                # In a falling-median regime only a standout winner
                # still earns an add.
                add_bar = REGIME_ADD_SCORE if regime_down else ADD_SCORE
                if score <= add_bar or chasing \
                        or traded_bar >= LATE_ADD_BAR:
                    continue
            if rank < len(TARGET_WEIGHTS):
                target = TARGET_WEIGHTS[rank]
            else:
                target = 0.12  # held names past the top four: modest top-up
            # Calmer coins may carry the full target; wild ones get
            # scaled down toward two-fifths of it, so equal scores
            # risk roughly equally.
            vol_scale = min(1.0, max(0.4, 0.008 / max(vol, 0.004)))
            target = min(target * vol_scale, self.max_weight * 0.98)
            want = int(self.equity * target) - self.position_value(symbol)
            notional = min(want, spendable)
            if notional < max(self.min_notional, int(self.equity * MIN_TRADE_SHARE)):
                continue
            orders.append(self.buy_order(symbol, notional))
            spendable -= notional
            track.last_buy_bar = self.seq

        # Guardrail insurance: if fills are somehow still short of the
        # minimum trade count late in the window, top up the strongest
        # held name in small pieces rather than failing the guardrail.
        if (
            not orders
            and self.seq >= TRADE_COUNT_CHECK_BAR
            and self.filled_trades < TRADE_COUNT_FLOOR
            and ranked
            and spendable > self.min_notional
        ):
            for _score, symbol in ranked:
                track = self.tracks[symbol]
                room = int(self.equity * self.max_weight * 0.98) - self.position_value(symbol)
                notional = min(int(self.equity * 0.02), spendable, room)
                if notional >= max(self.min_notional, int(self.equity * 0.01)):
                    orders.append(self.buy_order(symbol, notional))
                    track.last_buy_bar = self.seq
                    break
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            bot = Bot(message)
        elif kind == "batch" and bot is not None:
            orders = bot.on_batch(message)
            reply = {"type": "reply", "seq": message["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
