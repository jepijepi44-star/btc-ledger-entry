# Strategy — patient trend rider

## The scoring insight

Score = final BTC × (1 − worst drawdown). A drawdown hurts exactly as
much as a loss of the same size, so the bot is built to protect the
drawdown first and to chase gains second. Holding BTC is the default:
no edge, no trade.

## Entry — only with a clear, calm uptrend

For each asset (ETH, SOL, RAY vs BTC) the bot keeps the close history and:

1. Trend: the 4-candle EMA must be above the 16-candle EMA.
2. Momentum: the 12-candle (3-hour) return must be above +0.8%.
3. Confirmation: the latest candle closed up (close > open).
4. Calm: the standard deviation of the last 12 log returns must be
   below 0.025 — no entries into wild chop.
5. Capacity: fewer than 2 positions open, no pending order on the
   asset, at least 4 candles since its last exit, and no drawdown
   guard active.

When all five hold it buys **25% of total holdings** — small enough
that one bad entry cannot sink the score, large enough to matter.

## Exit — fast, mechanical, no hope

Sell 100% when any of these fires:

- the 4-candle EMA falls below the 16-candle EMA, or the 12-candle
  momentum turns below −0.5%;
- the price falls 2% below its peak since entry (trailing stop) or
  3% below the entry price;
- the position is 24 candles (6 hours) old.

## Drawdown guard

The bot simulates its own ledger (BTC balance, positions, pending
fills, using the exact fill rules: next open, 0.3% fee) and tracks
equity against its peak. If equity falls **1.0% below its peak** it
sells everything and refuses new buys for 8 candles.

## Why this beats the naive momentum baseline

The baseline buys 20% on every up candle and sells everything on
every down candle: on the practice window (1–4 Dec 2026) it made
440 trades, finished at 0.788 BTC with a 21.2% drawdown
(score 0.621). This bot made 8 trades, finished at 0.989 BTC
with a 1.09% drawdown (score 0.978) on the same window, in a local
replay that mirrors the grader's fill, fee and scoring rules.
Fewer, better trades — and a hard cap on how far equity may fall —
is the whole edge.

## Determinism

No randomness, no clock, no network. All state comes from the
candle lines themselves; two runs on the same candles produce
identical decisions.
