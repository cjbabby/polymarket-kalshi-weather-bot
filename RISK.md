# Risk controls (paper trading)

The bot only paper-trades. It has no code that places real orders, and every
trade is refused if `SIMULATION_MODE` is false. All limits are enforced in
`backend/core/risk.py`, which every way of opening a trade goes through: the
BTC job, the weather job, and `POST /api/simulate-trade`.
`GET /api/risk` shows the current state.

| Limit | Default | Behaviour |
|---|---|---|
| Daily risk cap | $5 | **Hard cap.** An order that doesn't fit is rejected |
| Max per trade | $2 | Order reduced to fit |
| Max total open exposure | $20 | Order reduced to fit. A separate ceiling: the $5 cap always applies first, so this can't bind with the defaults |
| Bankroll | $20 for a new or reset account | A trade can't stake more than the cash not already in open trades |

## The $5 daily risk cap

```
daily risk used = realized net loss today (UTC)
                + maximum possible loss of every open position
remaining       = $5 - daily risk used
```

- **Realized net loss today:** losses on trades settled since midnight UTC,
  minus gains settled since then, never below zero. Gains can cancel out
  today's losses, but they never raise the budget above $5.
- **Maximum possible loss of an open position:** its whole stake. A paper
  trade buys contracts at its entry price, and a losing contract pays
  nothing, so a losing trade loses exactly its stake. The bot never adds to
  or exits a position, so nothing can lose more than that. Every open
  position counts in full, whatever day it was opened, and whatever its
  current price says.
- **Every order:** checked against `remaining`. If its stake would push
  daily risk above $5 it is rejected, not made smaller. When `remaining` is
  below the minimum trade size, new trading stops until the budget frees up
  (a position wins, or a new UTC day starts).
- **Orders in flight:** paper orders fill when they are approved. The trade
  is saved inside the same locked step, so it counts against the budget
  before the next order is checked, even one in the same scan.
- **Duplicates:** an order on a market that already has an open trade is
  rejected, whichever job or endpoint sends it.
- **Concurrency:** an in-process lock plus a database write lock, held from
  the check until the trade is committed. Approvals are serialized across
  threads, async jobs, and separate processes that share the database. If
  the database lock can't be taken, the trade is refused.

**Why this caps the day's realized loss.** After every approval,
realized loss today + all open stakes is at most $5. Settling a trade can
only turn its reserved stake into a realized loss of at most that stake
(or a gain). At midnight UTC the realized part starts again from zero while
open stakes stay counted. So, within the conditions below, the loss booked
on any UTC day cannot exceed $5. Randomized multi-day tests check this,
including the worst case where every open position loses.

## When the $5 holds, and when it doesn't

### Conditions the paper-trading guarantee depends on

1. **All trades go through the risk module.** Rows written to `trades` by
   other code, by hand, or by another tool are not checked.
2. **Positions already over the cap.** A database that already has more
   than $5 at risk (for example older trades placed under the old limits)
   can lose more than $5. The cap blocks new trades but can't undo existing
   ones.
3. **The limit isn't changed mid-day.** `DAILY_LOSS_LIMIT` and the other
   limits can be overridden by environment variables or `.env`. Lowering
   the cap while positions are open can leave more at risk than the new cap.
4. **"Today" means the UTC day the bot records a settlement.** A loss is
   counted on the day the settlement job records it, which can be later
   than the day the market resolved. The cap holds for each booking day.
   It also depends on the server clock being right.
5. **One shared database.** The lock serializes processes that use the
   same database. Two deployments with separate databases each get their
   own $5.
6. **Resets and edits change history.** Resetting the account, or editing
   settled trades, changes the figures the cap is calculated from.

### Why this is not a guarantee for real-money trading

The paper model assumes every order fills instantly, completely, at the
scanned price, with no fees. Real execution breaks those assumptions, and
the current code doesn't handle any of the following:

- **Slippage and price changes.** The price can move between the scan and
  the order. A market order, or a limit set too loosely, can cost more per
  contract than planned, so the money at risk exceeds the reserved stake.
- **Fees.** Exchange trading fees (Kalshi charges them) are paid on top of
  the stake and are not modelled. Real loss = stake + fees.
- **Resting and partially filled orders.** A real limit order can sit
  unfilled, fill in parts, or fill after the bot thinks it was cancelled.
  Until it is filled or confirmed cancelled, its full possible cost would
  need reserving. There is no order-book handling here.
- **Unknown order state.** Timeouts, API errors, a dropped connection, or a
  crash between sending an order and saving it can leave an order on the
  exchange that the bot doesn't know about. Live trading would need to
  reconcile positions and orders with the exchange before every decision.
- **Activity outside the bot.** Manual trades or other bots on the same
  account use the same money but aren't counted.
- **Exchange behaviour.** Voided or corrected markets, disputed or delayed
  settlements, and venue-specific rules can change outcomes or timing.
- **No exits.** The bot can't sell a position or stop a loss. Risk only
  goes down when markets settle.

Real-money trading would need at least: limit orders whose worst-case cost
(price × quantity + fees) is reserved against the cap, reservations for
resting orders until filled or cancelled, reconciliation with exchange
positions before each decision, and handling for failed or ambiguous order
responses. None of that exists yet.
