# Muara Defined Risk

[![predicted-options-all-week-01](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounty/predicted-options-all-week-01)
[![rank](https://make.fun/badge/predicted-options-all-week-01/Buruhcrypto777/predicted-options-all-week-01/rank.svg)](https://make.fun/bounty/predicted-options-all-week-01)
[![reward](https://make.fun/badge/predicted-options-all-week-01/Buruhcrypto777/predicted-options-all-week-01/reward.svg)](https://make.fun/bounty/predicted-options-all-week-01)

A paper-trading options bot for the make.fun race
[predicted-options-all-week-01](https://make.fun/bounty/predicted-options-all-week-01)
on predicted.gg. New here? Start from the
[make.fun referral link](https://make.fun/r/1dmvtzwc).

The name is the strategy: *muara* is where a river widens and slows, and
defined risk is the whole point. This bot only ever **buys** options. It
never sells naked, never hedges with spot (a BTC-USD or ETH-USD fill would
break the options-only gate), and never lets one contract decide the week.

## Why long premium, and why so small

The race scores MPPM at gamma 10 over five NYSE sessions. That risk
aversion punishes variance roughly in proportion to gamma/2 times the
variance, so a lottery-style book — far out-of-the-money contracts, one big
directional bet — is scored harshly even when it happens to win. A long
option has a floored payoff: the most a contract can lose is the premium
paid, while the upside stays open. That asymmetry is worth having, but only
if the premium at risk is a small slice of equity, because most long
options still decay.

So the budget is deliberately modest:

- **Total open premium cap: 6% of equity**, marked at bid/mark.
- **Per-position cap: 1.5% of equity** of premium.
- **About ten Deribit positions** (five BTC, five ETH) plus one US listed
  contract, so no single expiry, strike, or underlying dominates.
- Entries are staggered, at most four new contracts per tick, so the book
  is not all bought at one moment's implied volatility. Near the deadline,
  if the minimum-fill gate (10 option fills) is at risk, the per-tick limit
  rises; on the final day, with fills already healthy, no fresh premium is
  bought at all — it would mostly purchase spread and theta.

## What it buys on Deribit

Near-the-money calls **and** puts on BTC_USDC and ETH_USDC, expiring
roughly one to four weeks out (7–32 days). Near-the-money keeps delta
moderate — these contracts actually respond to the underlying — while
avoiding both far-OTM lottery tickets and deep-ITM contracts whose premium
is mostly intrinsic value. The one-to-four-week tenor dodges the steepest
theta decay of expiry week while still reacting within a five-session race.

Each (underlying, call/put) group fills a small ladder: strike offsets of
roughly 0%, ±2%, ∓1.5% and ±4% from spot, alternating expiry buckets
around 10/14/24/28 days, so positions do not share one strike or one expiry
cliff. A candidate must also pass hard filters before it can be ordered:

- It must appear in predicted.gg's own instrument catalog for BTC-USD or
  ETH-USD, be tradable, and not be close-only. The bot never invents a
  symbol.
- Bid/ask spread at most 8% of mid (the venue refuses fills beyond 10%,
  and fills beyond 5% pay a spread penalty, so wide books are skipped).
- The premium must be sane against intrinsic value. This matters because
  of units: Deribit's classic BTC/ETH option book quotes premium **in the
  coin** (0.05 means 0.05 BTC), while the USDC book that predicted.gg
  mirrors quotes **USDC per coin** (2,400 means $2,400 for one coin of
  cover). The bot reads the USDC book first, so premiums arrive in dollars;
  the classic book is only a fallback and is converted explicitly
  (premium × spot). Either way, a quote priced below intrinsic value or
  with implausible time value is rejected, so a unit mix-up cannot silently
  size a trade.

Direction comes from a simple, measurable signal: the rate of change of
each perpetual over the last few daily closes (a blend of 2-day and 5-day
ROC). Momentum tilts the call/put mix between 30/70 and 70/30 — it never
empties one side. In a flat market the book is roughly balanced and earns
or loses mostly on realised volatility versus the premium paid; in a trend
it leans with the trend while keeping the other side as insurance that is
already paid for.

## Exits

Long premium still needs an exit rule, because a contract that doubles can
decay back to zero. Each tick, every Deribit position is sold back at the
bid when any of these triggers:

- **Take profit:** bid at least +80% over the entry premium.
- **Stop loss:** bid at most −60% under the entry premium — the remaining
  premium is usually better spent on a fresher contract than on hoping.
- **Expiry near:** fewer than 2 days to expiry.

An exited contract is not rebought for 12 hours. Entry premiums come from
the bot's state file, cross-checked against the venue's average price when
the state file has no record.

## The US listed leg, and an honest limitation

The scoring window is signed on the NYSE trading-day grid (252/year, which
the scorer assumes) only if it contains at least one US listed option fill;
a Deribit-only window is signed on a 365-day UTC grid that does not match.
So during a regular NYSE session (09:30–16:00 New York, with a five-minute
buffer at each end) the bot buys **exactly one** SPY or QQQ contract,
near-the-money, expiring 7–21 days out, at most one attempt per session
until a fill is confirmed in the order list. It is a call unless crypto
momentum is strongly negative, in which case a put.

The limitation, stated plainly: predicted.gg serves no quotes, and there
is no dependable free US option quote feed, so **the premium of this
contract cannot be verified before the order**. Spot itself is estimated —
from the catalog row if the venue publishes an underlying price, otherwise
from the median listed strike of the chosen expiry, since chains are
listed around the underlying. That is why the leg is one contract, why it
requires a minimum equity/cash floor before attempting, and why its job is
the grid requirement plus a little equity diversification rather than a
sized bet. An at-the-money SPY/QQQ contract a couple of weeks out typically
costs a few hundred dollars of premium; against a paper equity account
that is a defined, bounded cost, but it is not a verified one.

## Safety rails

- Options only, single-leg, market orders, `asset_class: "option"` on every
  order. No spot, crypto, forex, or prediction orders, ever.
- Every order is tagged `mf1.<commit8>.<n>` with a monotone counter that
  is persisted **before** the POST, so a crash cannot reuse an ID.
- Order POSTs are never retried automatically — a lost response may still
  have filled, and the next tick reconciles from the venue's order list.
  Read-only GETs retry transient failures only.
- No orders before the window opens or after it closes; pre-window fills
  would break the genesis gate.
- One order never opens more than the venue's 25%-of-equity limit (the
  1.5% premium cap is far below it), and a buying-power guard stops
  entries before cash runs short.
- Each tick re-reads account, positions, and orders and treats the venue
  as truth; the state file only supplies entry premiums and the counter.
  Re-running a tick does not double-buy contracts already held.
- The API key is read from `PREDICTED_API_KEY` and never printed or
  committed. This is paper trading only: no fees are paid to enter, no
  real assets move.

## Running it

The sandbox entrypoint `main.py` is offline: it copies `PREDICTED.json`
(the bind receipt) to the output directory byte for byte. The live bot is
`python/bot.py`, pure standard library, Python 3.13:

```sh
# Read-only: equity, positions, candidate contracts. Places nothing.
PREDICTED_API_KEY=... python3 python/bot.py --check

# Plan a tick and log the orders it would place. Places nothing.
PREDICTED_API_KEY=... python3 python/bot.py --dry-run --commit8 <8hex> --state state.json

# One live tick. <8hex> is the first 8 hex chars of the submitted commit.
PREDICTED_API_KEY=... python3 python/bot.py --once --commit8 <8hex> --state state.json
```

Run `--once` on a schedule (for example hourly, and at least once inside
each NYSE session so the US listed leg can fill). Each run logs one line
per order with its tag, size, premium, and reason, plus a tick summary with
equity, exposure versus cap, momentum, and fill count.

## Files

- `main.py` — offline sandbox entrypoint; copies the bind file unchanged.
- `python/bot.py` — the live tick bot described above.
- `PREDICTED.json` — bind receipt tying this entry to its predicted.gg agent.
- `.makefun/owner.json` — wallet claim file for the entry.
- `LICENSE` — MIT.
