# solana-wash12-hourly-20261220

Entry for the **Hourly Solana Trading Bot Sprint** bounty on Make Fun
(slug `u-vinzsenzo-hourly-solana-trading-5475075b`):
https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b

A deterministic `bars-replay/v1` bot in pure Python standard library
(`main.py`, with the vendored SDK shim in `vendor/makefun_bars.py`).
It reads no clock, no environment and no randomness, and makes no network
calls: every decision uses only bars already seen, so the strategy is fully
causal with no lookahead.

## Strategy: Fast Washout Rider

The bot tracks closes per symbol (including warm-up bars, on which it never
trades) and holds at most 4 positions. Exits are evaluated first each bar,
in alphabetical symbol order; buys then fill any free slots. Every order
carries `max_slippage_bps = 300`, and the bot respects the harness caps
(`max_orders_per_bar`, `max_open_positions`), remaining cash, per-symbol
weight room and the minimum notional.

### Entries

- **Washout buy** (while fewer than 68 bars into the scored window): any
  symbol not held, not sold this bar and not in cooldown whose 12-bar
  close-to-close return is at most -5% is a candidate. Candidates are bought
  deepest drop first (symbol name breaks ties), each sized at 25% of equity.
- **Bull rider** (only when completely flat — no positions and no sale this
  bar — and fewer than 64 bars in): if SOL's 24-bar return is at least +4%,
  buy the two strongest 12-bar momentum symbols at 20% of equity each.
- **Filler guardrail** (bars 54-64 of the window): if the projected order
  count (orders already made + open positions + orders this bar) is below 8,
  buy enough of the strongest 12-bar momentum symbols at 3% of equity each
  to close the gap, guaranteeing a minimum number of round trips. Filler
  positions are exited after 2 bars.

### Exits

For each held position, measured from the close at which the buy was
decided, sell the whole position when any of these triggers:

- take-profit: return at least +3%;
- trailing stop: peak return above +2% and price at least 1.5% below the
  peak close since entry;
- time stop: held for 36 bars;
- hard stop: return at most -7%;
- filler positions: held for 2 bars.

After an exit the symbol is in cooldown for 2 bars before it can be bought
again. Tracking for symbols no longer held is dropped once it is more than
2 bars old.

## Local measurement

Parameters come from a sweep in a local causal simulator (decisions on bar
k fill at bar k+1, no lookahead):

- Full dev window: **+460 USDC** over 10 trades.
- Rolling 72-bar windows: average **+119 USDC**, worst window **-6 USDC**.
- Buy-and-hold over the same dev window: **-858 USDC**.
- Official kit grade-local on the dev window: net PnL **+467.92 USDC**,
  12 trades, max drawdown 3.41%, guardrails compliant, 0 rejected.

The final score is decided by the 3 days after the deadline, so these dev
numbers are a sanity check on the strategy shape rather than a promise:
the edge being traded is short-horizon mean reversion after sharp hourly
washouts, with tight profit-taking and a hard stop to cut failed bounces.
