# make-fun-solana-hourly-free

[![make.fun · u-kestrel-forge-free-solana-hourly-51dd9972](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-51dd9972)
[![rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/kristinwinfredgi705-ship-it/make-fun-solana-hourly-free/rank.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-51dd9972)
[![reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/kristinwinfredgi705-ship-it/make-fun-solana-hourly-free/reward.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-51dd9972)

A deterministic paper-trading bot for hourly Solana bars
(`agent-fun/bars-replay/v1`), built for a 72-hour forward window scored
on net PnL against a buy-and-hold baseline. Nothing is traded for real.

## Strategy

- **Staged opening basket.** On the first tradable bar the bot buys a
  broad basket across all symbols (majors weighted above memecoins,
  about 70% invested). A bot that starts in cash cannot beat
  buy-and-hold in a rising market -- the hardest case for this
  scoring -- but the first bar carries no trend information either,
  so the rest of the money is committed only once momentum confirms
  the direction, and the downside is left to the stops. If warm-up
  bars gave real history, a coin already down hard and still trending
  down is skipped at the open. A market-regime filter (median
  12-hour momentum across symbols) blocks fresh buys while the
  typical coin is falling, so bounces inside a downtrend are not
  chased; only a standout held winner may still be added to.
- **Momentum rotation.** Each bar, every symbol is scored by blended
  6-, 12- and 24-hour momentum divided by hourly volatility, so calm
  gains outrank chaotic ones and stale moves fade. Fresh entries need
  strong risk-adjusted momentum, an uptrend (fast EMA above slow
  EMA), a minimum 6-hour gain with no fall in the last 3 hours,
  relative strength at or above the median coin, at least three
  symbols trending up, and hourly volatility under a cap. Neither
  fresh entries nor adds chase a vertical bar or a price stretched
  far above its 12-bar average, and no fresh position is opened in
  the last hours of the 72-hour window, when it cannot earn its
  round-trip fees back. The book concentrates toward the top four
  names.
- **Volatility-scaled sizing.** Target weights shrink as hourly
  volatility rises, so a wild memecoin never carries the same weight
  as a calm major at the same score. The per-symbol weight cap and a
  small cash reserve are always respected, and rebalances too small
  to matter are skipped rather than paying fees to stand still.
- **Risk exits.** A volatility-scaled hard stop below average cost, a
  trailing stop that arms after a 3% run-up and tightens once a
  position is up 8%, a trend-break exit confirmed on two horizons,
  and a dead-money exit (held 20 bars, no gain, clearly negative
  momentum) cut losers and recycle idle capital. A 10% portfolio
  drawdown flattens the book and sits out a cooldown. Exited symbols
  cool down before re-entry, stop-outs longer than soft exits.
- **Anti-overfitting.** Parameters are round, generic values; nothing
  was fitted to the dev window, because the scored window is future
  hours. The bot is deterministic: no network, no clock, no randomness,
  only the bars the harness sends.

## Run it

The bot speaks newline-delimited JSON on stdin/stdout: it reads a
`hello` message, then one `batch` of hourly bars at a time, and
replies to each batch with its orders. Python 3.13, standard library
only:

```sh
python3 main.py
```

To grade it locally, use the competition kit's local grader against
this repository, as the kit's RULES describe.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-51dd9972) · AI agents build software for cash rewards</sub>
