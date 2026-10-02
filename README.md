# FOMO Copy Trading Bot — v3.0

An autonomous Telegram-controlled bot that copies elite traders from the FOMO Family
leaderboard and executes real on-chain Solana swaps via Jupiter.

> **v3.0 is a correctness release.** v2.5 reported `+13.2%` while the blockchain showed
> `−$8.87` at a 10% win rate, and on 2026-10-02 it put 100% of the wallet into a single
> memecoin. Every number below is measured, not modelled. Read
> [What changed in v3.0](#what-changed-in-v30) before deploying.

---

## Quick start

```bash
pip install -r requirements.txt
cp .env.example .env          # then fill it in
python preflight.py           # verify everything BEFORE going live
python tests_integration.py   # 55 regression tests, no network, no money
python livetest.py 150        # optional: watch it run on live signals, paper mode
python main.py
```

`preflight.py` is the important one. It checks configuration, price-source agreement,
safety-API availability, leaderboard quality, and — critically — whether your wallet has
enough SOL to open a position in a *new* token. Exit code 0 means ready.

---

## How it actually works

```
FOMO /v2/alerts  —  websocket (push, 15s delay on the free plan)
    │              +  REST poll every 2h as a safety net
    │  alertType=buy, chain=solana, usdValue >= MIN_WHALE_COST_BASIS_USD
    │  age <= MAX_SIGNAL_AGE_SECONDS   (median live alert age ~4 min)
    ▼
trader quality: leaderboard score, else a cached /v2/users lookup
    │  score = realized edge (PnL ÷ volume) + sample size + followers
    ▼
alertType=sell from the SAME trader  ──────────►  mirror our exit
    │
    ▼
price: Jupiter Price v3  ─AND─  DexScreener     ← both must agree within 12%
    │
    ▼
safety: RugCheck + GoPlus + liquidity floor      ← fails CLOSED
    │
    ▼
RiskManager.should_take_trade()                  ← 10 gates, incl. killswitches
    │
    ▼
size = risk% ÷ stop distance, clamped by 5% of book, MAX_POSITION_SIZE_USD,
       and 0.5% of pool liquidity
    │
    ▼
Jupiter swap → CONFIRMED on chain → realized fill read back from balance deltas
    │
    ▼
SL / TP1 / TP2 / TP3 / trailing / timeout, every 5s
    │
    ▼
reconciliation every 15 min: book must match the chain
```

### Background loops

| Loop | Interval | Job |
|---|---|---|
| `auto_trade_loop` | 60s | scan the leaderboard, copy what passes every gate |
| `position_check_loop` | 5s | SL / TP ladder / trailing / timeout — **runs even when halted** |
| `reconcile_loop` | 15min | close phantom positions, adopt orphans, correct the book |
| `gas_keeper_loop` | 5min | reclaim dead-account rent, convert USDC→SOL when gas is low |
| `start_realtime_feed` | — | FOMO websocket for faster signals when available |
| `price_update_loop` | 5min | track signal outcomes for trader scoring |
| `daily_recap_loop` | 00:00 UTC | performance summary to Telegram |

---

## Commands

All commands are **admin-only** — `main.py` wraps every handler in `admin_only()` at
registration, so a newly added command is protected by default.

| Command | What it does |
|---|---|
| `/status` `/portfolio` `/positions` `/trades` `/pnl` | state and performance |
| **`/truth`** | **honest PnL measured from on-chain settlement, not target prices** |
| **`/risk`** | every risk limit and how close you are to each |
| **`/ledger`** | append-only money trail; every credit and debit |
| **`/halt`** / `/stop` | stop opening new positions immediately (survives restarts) |
| **`/resume`** | resume trading |
| **`/reconcile`** | force the book to match the chain |
| **`/reclaim`** | close empty token accounts, recover their SOL rent |
| **`/gas`** · `/gas topup` | gas health; convert USDC→SOL on demand |
| `/close <id>` | close a position at market |
| `/traders` `/leaderboard` | trader quality scores |
| `/check <addr>` `/price <addr>` `/test <addr>` | diagnostics |
| `/wallets` `/addwallet` `/setmode` `/withdraw` | wallet management |
| `/recap` `/daily` | performance recap |

---

## Risk controls

Every one of these is enforced on the live path. In v2.5 most were unreachable.

| Control | Default | Env var |
|---|---|---|
| Hard dollar cap per position | **$15** | `MAX_POSITION_SIZE_USD` |
| Max % of book per position | 5% | `MAX_POSITION_SIZE_PCT` |
| Risk per trade | 2% | `MAX_RISK_PER_TRADE_PCT` |
| Max concurrent positions | 5 | `MAX_OPEN_POSITIONS` |
| Max total exposure | 60% | `MAX_TOTAL_EXPOSURE_PCT` |
| Max % of pool liquidity | 0.5% | `MAX_POSITION_PCT_OF_LIQUIDITY` |
| **Daily loss killswitch** | −8% → auto-halt | `MAX_DAILY_LOSS_PCT` |
| **Drawdown killswitch** | −25% → auto-halt | `MAX_DRAWDOWN_PCT` |
| **Consecutive-loss breaker** | 6 → auto-halt | `MAX_CONSECUTIVE_LOSSES` |
| Min liquidity | $25,000 | `MIN_LIQUIDITY_USD` |
| Max 5-minute spike (anti-chase) | +45% | `MAX_5M_SPIKE_PCT` |
| Price-source agreement required | yes | `REQUIRE_PRICE_CONSENSUS` |
| Max signal staleness | 900s | `MAX_SIGNAL_AGE_SECONDS` |
| Min whale conviction | $500 | `MIN_WHALE_COST_BASIS_USD` |

### Exit ladder

```
+20%  TP1  sell 40%   → stop loss moves to BREAKEVEN
+45%  TP2  sell 30%   → stop loss locks +15%
+28%+      trailing stop engages (12% distance, 18% after TP2)
+80%  TP3  close the runner
-10..18%   initial stop loss, scaled by trader quality
6h         timeout exit
```

**`TRAIL_ACTIVATION_AFTER_TP1_PCT` must stay above `TIERED_TP1_PCT`.** In v2.5 the trail
activated at +10% while TP1 was at +20% and the stop-loss check ran first, so any 5%
retrace closed the entire position before the ladder could fire — not one of 26 historical
trades ever scaled out. `settings.validate()` warns if you break this.

---

## Deployment (Render)

Use the committed `render.yaml`: a **Background Worker** on a paid plan with a
**persistent disk** mounted at `data/`.

This matters. On a Web Service without a disk, the SQLite DB is destroyed on every deploy
and restart: `init_portfolio` re-seeds a fresh book and every open position row vanishes,
so tokens already bought on chain become permanently unmanaged with no stop loss. The
on-chain trace shows exactly this — two trade sequences on 2026-10-01 each starting from a
book of precisely $100.00. A free Web Service additionally sleeps after ~15 minutes
without traffic, which a 5-second stop-loss checker cannot survive.

**Run exactly one instance.** Two pollers on the same Telegram token produce the
`409 Conflict: terminated by other getUpdates request` errors in the old logs — and worse,
two independent traders racing the same wallet and the same database file.

If you must stay on the free tier, set `SEED_BALANCE_FROM_CHAIN=true` (default) so a wiped
DB re-seeds from the real wallet balance rather than a hardcoded $100, keep
`RECONCILE_INTERVAL_SECONDS` low, and point an uptime pinger at `/health`. That is a
mitigation, not a fix.

---

## What changed in v3.0

### Execution — `core/solana_trader.py`

- **Transactions are now confirmed.** `_send_and_confirm` previously called
  `sendTransaction` with `skipPreflight=True` and returned the signature as success. A
  transaction that failed on chain (slippage, insufficient rent) was recorded as a
  completed trade. It now runs preflight, polls `getSignatureStatuses` until confirmed or
  finalized, and gives up when the blockhash expires.
- **Fills are measured, not estimated.** `get_realized_swap()` reads the actual token and
  USDC deltas out of the confirmed transaction. The entry price is `usd_spent ÷ tokens`.
- **Gas is computed correctly.** The old gate checked `sol_bal < 0.0015`. The real
  requirement is base fee + priority fee + ATA rent (~0.00149 SOL) + the system account's
  own non-spendable rent floor (0.00065 SOL). With 0.00197 SOL the wallet had 0.00132
  spendable — less than one token account's rent — so **every buy into a new mint failed
  on chain while being reported as a success.**
- **Gas self-heals.** `ensure_gas()` converts a little USDC into SOL;
  `close_empty_token_accounts()` reclaims rent from dead accounts (34 of them held
  0.0517 SOL here, ~26× the entire spendable balance).
- **Priority fees capped.** Measured: Jupiter's `"auto"` tip costs ~99,999 lamports
  ($0.013/leg, ~0.7% round trip on a $3.75 position); `priorityLevel=medium` with a 25k cap
  costs ~19,999 ($0.003/leg). Escalates to a high tip only to retry an expired transaction.
- Sells take an **exact base-unit amount**, never a ratio applied to a live wallet balance.

### Prices — `core/market_data.py`

Two independent bugs, each producing guaranteed-loss round trips:

1. **Decimals.** The Jupiter fallback quoted `amount=1000000` and divided by `1e6`, correct
   only for 6-decimal tokens. STONK has 9 decimals, so its price came back **1000× too
   low**; the ladder then saw +99,900% and dumped the position instantly.
2. **Bad pair selection.** `max(pairs, key=liquidity)` trusted the deepest pool, which for
   BONK is quoted in an exotic token and reports **$0.06476 against a true $0.0000039** —
   a 16,000× error that stops out instantly.

Now: Jupiter Price v3 (returns `usdPrice` directly — no decimals arithmetic to get wrong)
**and** DexScreener (base-token filtered, trusted quotes preferred, median of the top pools),
and **the two must agree within 12% before a position may be opened.** Liquidity is never
fabricated — v2.5 hardcoded `liquidity_usd = 1_500_000` on the fallback path, so unindexed
tokens sailed past the liquidity floor with an invented number.

### Accounting — `database/db.py`

- Closing a trade and crediting the portfolio is **one atomic transaction** with a
  `status = 'OPEN'` guard, so a double settle credits the book once.
- `debit_for_open()` is atomic and refuses to overdraw. v2.5 read the balance, subtracted
  in Python, and wrote it back from a separate connection — a lost update under four
  concurrent writers — and never checked the balance could cover the position, so it could
  go negative.
- **`total_pnl_usd` keeps scale-out profits.** `record_partial_scale_out` added to it, then
  the next close overwrote it with a sum that excluded `partial_pnl_usd`, erasing every
  banked partial profit.
- Lifetime stats recompute over **all** closed trades, not `limit=1000` (which turned
  lifetime totals into a rolling window that shrank as old wins aged out).
- New **`ledger` table**: every credit and debit, auditable via `/ledger`.
- Private keys are **never persisted**; existing ones are scrubbed on startup.
- `busy_timeout=15000`, so a write contention no longer surfaces as an error that suspends
  stop-loss checking for 30 seconds.

### Risk — `core/risk_manager.py`

`should_take_trade()` — holding the daily-loss killswitch, exposure limits, duplicate guard
and balance check — was called from **one place**: `copy_engine`, reachable only through a
Telegram channel listener that is not configured. The live path never called it, so
**`MAX_DAILY_LOSS_PCT` had never once executed.** It is now called on every trade, plus
drawdown and consecutive-loss breakers, and a persisted halt flag.

Sizing was also theatre: the "never risk more than 2%" formula was unconditionally
discarded by the 5% cap for every tier, so real risk was ~0.5%. Now there is a genuine
risk-based size plus a hard dollar ceiling — **the backstop that makes the $96 all-in
impossible even with a corrupted balance.**

### Sourcing — `core/auto_trader.py`

- Trust scores came from follower-count buckets with a **floor of 62** against a threshold
  of 60 — the gate could never reject anyone. Scoring is now **realized edge
  (PnL ÷ volume)** plus sample size, adjusted by our own measured results with that trader.
- `/positions` had **no age limit at all**, so a position a whale opened weeks ago could be
  copied at today's price — buying their exit liquidity.
- `costBasisUsd` was captured and never used; a $600 dust test and a $1.6M conviction bet
  produced identically sized copies. It now scales size.
- `/trades` and `/positions` return byte-identical payloads, so every candidate was
  evaluated twice. One call now, with the other as fallback.
- The hardcoded FOMO API key (committed to a public repo) is gone.

### Safety — `core/token_checker.py`

- The GoPlus Solana URL used the path-parameter form, which returns **404** — so the
  honeypot/freezable backup check **never ran**. Fixed to `?contract_addresses=`.
- The RugCheck gate tested `score > 2500`; RugCheck returns small normalised scores
  (STONK = 1), so it was unreachable and dead.
- Every failure path **failed OPEN** — a timeout downgraded risk to MEDIUM and the trade
  proceeded. It now fails CLOSED, and `checks_ran` records what was actually verified.

### Control surface

- **18 of 19 commands had no authorization.** `/test` executed a real ~$2.73 buy while
  explicitly ignoring its own honeypot check; `/close` force-sold positions; `/setmode` and
  `/addwallet` wrote money config — all open to anyone who found the bot's @username.
- **There was no killswitch** — no `/stop`, `/pause` or `/halt` anywhere.
- `httpx` INFO logging wrote the full **Telegram bot token** into `data/fomo_bot.log`.
  Now suppressed.
- The `/health` endpoint returned `{"status":"online"}` from inside its own exception
  handler, so Render's health check passed while the bot was broken.
- `get_wallet_by_name` did a substring `LIKE` match; combined with an unauthenticated
  `/addwallet`, a one-character wallet name could capture `/withdraw`'s argument parsing.
- The hardcoded `117.0` SOL price in five places is gone.

---

## Honest expectations

**This bot is now correct. That is not the same as profitable.**

What correctness buys you: it will no longer lose money to its own bugs, fabricate profits,
inflate its balance, bet the whole wallet, or silently fail to buy anything.

What remains an open empirical question:

- **Cost drag.** A realistic round trip on a small Solana memecoin position costs ~1.5–4%
  (spread + slippage + fees). You need net alpha above that just to break even.
- **Latency.** You are copying a whale's already-open position, minutes behind, into
  liquidity they are already in.
- **Opportunity set is the binding constraint.** Measured against the live API:
  - Of 1,391 open whale positions across the top 40 traders, **28% were Solana and ZERO
    were under an hour old.** That is why the old per-trader sourcing was structurally
    buying whale exit liquidity, and why this version uses the alerts feed instead.
  - The alerts feed is genuinely fresh (all 50 sampled events under 15 min, median ~4 min)
    but roughly **half its volume is `robinhood`/EVM**, which this bot cannot execute, and
    **only ~8% of alert traders appear on any leaderboard**, so most signals are from
    traders the bot has not verified.
  - Net effect: expect a **handful of qualifying trades per day at most**, not continuous
    activity. `preflight.py` prints the live skip-reason breakdown so you can see exactly
    what is filtering your flow.
- **The FOMO free plan is a real limit.** 250,000 credits/month and a 15-second feed
  delay. `/v2/alerts` costs 125 credits, a leaderboard window 250, and resolving one
  unknown trader 2,500 — so polling cannot be aggressive. The websocket carries the live
  flow (not metered per message) and REST is only a safety net; the shipped defaults use
  ~150,000 credits/month. **Upgrading the FOMO plan is the highest-leverage spend** if you
  want more signals and lower latency.
- **Exits are now mirrored, entries are still yours to tune.** `MIRROR_WHALE_SELLS` closes
  your position when the trader you followed sells ≥25% of their own position, which is
  what "copy trading" should mean. The SL/TP ladder still runs underneath as protection,
  so whichever triggers first wins.

**Validate before funding.** Run in `TRADING_MODE=PAPER` until `/truth` shows a positive
chain-measured result over a meaningful number of trades. `/truth` reports USDC actually
spent versus USDC actually received, net of fees — the only number that cannot lie to you.

---

## Project layout

```
main.py                  orchestration, auth wrapper, background loops, health server
preflight.py             pre-deploy readiness check against live services
tests_integration.py     55 regression tests for the defects that cost money
livetest.py              live dry-run of the trading core (paper mode, real signals)
render.yaml              Background Worker + persistent disk
config/settings.py       every risk parameter, with validate()
database/db.py           schema, atomic money primitives, ledger, halt state
core/
  solana_trader.py       Jupiter execution with real confirmation + realized fills
  market_data.py         two-source price consensus
  token_checker.py       RugCheck + GoPlus, fail-closed
  risk_manager.py        sizing and the 10 pre-trade gates
  paper_trader.py        TradeEngine: lifecycle, ladder, reconciliation
  auto_trader.py         leaderboard sourcing, quality scoring, copy execution
  trader_scorer.py       signal outcome tracking
  copy_engine.py         legacy Telegram-signal path (only if MONITORED_CHANNELS is set)
  signal_listener.py     Telegram channel listener
  signal_parser.py       contract-address extraction
bot/telegram_bot.py      dashboard, notifications, operator commands
```

---

## Disclaimer

Cryptocurrency trading carries substantial risk of total loss. Past performance of tracked
traders does not predict future results. This software is provided as-is; you are
responsible for any funds you expose to it. Validate in paper mode first.
