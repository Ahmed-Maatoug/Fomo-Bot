"""
FOMO Copy Trading Bot — Configuration

Every risk parameter the bot obeys is here. Where a value matters for safety the
comment says what happens if you change it.
"""

import os

from dotenv import load_dotenv

load_dotenv()


def _f(name: str, default: str) -> float:
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return float(default)


def _i(name: str, default: str) -> int:
    try:
        return int(float(os.getenv(name, default)))
    except (TypeError, ValueError):
        return int(float(default))


def _b(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


# ──────────────────────────────────────────────
#  Telegram
# ──────────────────────────────────────────────
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_ADMIN_CHAT_ID = _i("TELEGRAM_ADMIN_CHAT_ID", "0")
VIP_CHANNEL_ID = os.getenv("VIP_CHANNEL_ID", "").strip()

# Extra user IDs allowed to run commands (comma separated). The admin is always allowed.
EXTRA_ADMIN_IDS = [
    int(x) for x in os.getenv("EXTRA_ADMIN_IDS", "").replace(" ", "").split(",")
    if x.strip().lstrip("-").isdigit()
]

# ──────────────────────────────────────────────
#  Wallet & execution mode
# ──────────────────────────────────────────────
TRADING_MODE = os.getenv("TRADING_MODE", "PAPER").upper()
SOLANA_WALLET_ADDRESS = os.getenv("SOLANA_WALLET_ADDRESS", "")
SOLANA_PRIVATE_KEY = os.getenv("SOLANA_PRIVATE_KEY", "")
SOLANA_RPC_URL = os.getenv("SOLANA_RPC_URL", "")
EVM_WALLET_ADDRESS = os.getenv("EVM_WALLET_ADDRESS", "")
EVM_PRIVATE_KEY = os.getenv("EVM_PRIVATE_KEY", "")

MONITORED_CHANNELS = [ch.strip() for ch in os.getenv("MONITORED_CHANNELS", "").split(",") if ch.strip()]

# ──────────────────────────────────────────────
#  Capital & position sizing
# ──────────────────────────────────────────────
PAPER_TRADING_BALANCE = _f("PAPER_TRADING_BALANCE", "100")

# In LIVE mode the book is seeded from the real on-chain USDC balance instead of the
# paper figure. Leaving this on is strongly recommended: a fresh DB on an ephemeral
# disk would otherwise seed $100 against whatever the wallet really holds, and position
# sizing is a percentage of that number.
SEED_BALANCE_FROM_CHAIN = _b("SEED_BALANCE_FROM_CHAIN", "true")

# 5% truncated every position below its risk-implied size (so real risk per trade was
# ~1%, not 2%) and pushed the lower quality tiers under MIN_POSITION_SIZE_USD, which
# locked the trader-scout path out entirely after its first trade. Measured 2026-10-03.
MAX_POSITION_SIZE_PCT = _f("MAX_POSITION_SIZE_PCT", "10")
MAX_RISK_PER_TRADE_PCT = _f("MAX_RISK_PER_TRADE_PCT", "2")
MAX_OPEN_POSITIONS = _i("MAX_OPEN_POSITIONS", "5")

# Hard dollar ceiling per position, independent of any percentage maths. This is the
# backstop that would have prevented the $96 all-in trade: even with a corrupted book
# balance, no single position can exceed this.
# Start small and scale deliberately. This is the HARD dollar ceiling on any one
# position, applied after the tier and conviction multipliers, so it is the single knob
# that controls "how much can one trade ever risk".
#
# Measured on an $88.64 book, 2026-10-04:
#     $15 (old) -> up to $13.30 on a high-conviction elite signal, 5 slots ~= $44 deployed
#     $5        -> up to  $5.00,                                   5 slots ~= $25 deployed
#
# $5 keeps every quality tier tradeable at normal conviction and only skips the weakest
# combination (a low-conviction signal from a thin-record trader), which is the one least
# worth taking anyway. Going to $4 starts blocking the scout tier at normal conviction and
# chokes supply, which is what made the bot unable to trade at all before.
#
# To scale up later, raise this alone — MAX_POSITION_SIZE_PCT already grows the position
# with the book, this is the ceiling that holds it back on purpose.
MAX_POSITION_SIZE_USD = _f("MAX_POSITION_SIZE_USD", "5")

# Position size grows with the account, in discrete steps. "book_threshold:max_position",
# ascending. The ceiling is the last milestone the book has passed.
#
#     book >= $0     ->  $5     starting size
#     book >= $200   ->  $8
#     book >= $400   ->  $12
#     book >= $800   ->  $18
#
# Deliberately a TABLE and not a percentage of the balance. A percentage scales the
# ceiling off current_balance, so a corrupted book scales it too — tried first, and
# test_position_cap_blocks_all_in immediately produced an $85 position from the $2,566
# book that the original $96 all-in bug created. The top of this table is the hard
# maximum no matter what the book claims.
#
# Steps are far apart on purpose: doubling the account moves a tier, a good afternoon does
# not. And the first entry acts as a FLOOR, keeping the smaller quality tiers above
# MIN_POSITION_SIZE_USD while the book is small — a pure percentage blocks the scout tier
# below roughly an $89 book, and that lockout once stopped the bot trading at all.
_MILESTONES_DEFAULT = "0:5,200:8,400:12,800:18"


def _parse_milestones(raw: str):
    out = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        a, b = part.split(":")
        out.append((float(a), float(b)))
    if not out:
        raise ValueError("empty milestone table")
    out.sort(key=lambda x: x[0])
    return out


try:
    POSITION_SIZE_MILESTONES = _parse_milestones(
        os.getenv("POSITION_SIZE_MILESTONES", _MILESTONES_DEFAULT))
    MILESTONES_ERROR = None
except Exception as _e:      # noqa: BLE001 - reported by validate(), never fatal
    POSITION_SIZE_MILESTONES = _parse_milestones(_MILESTONES_DEFAULT)
    MILESTONES_ERROR = str(_e)

# Absolute backstop, never exceeded however large or corrupted the book looks.
MAX_POSITION_SIZE_USD_CEILING = _f(
    "MAX_POSITION_SIZE_USD_CEILING",
    str(max(m[1] for m in POSITION_SIZE_MILESTONES)))
MIN_POSITION_SIZE_USD = _f("MIN_POSITION_SIZE_USD", "2")

# Never deploy more than this share of the book at once.
MAX_TOTAL_EXPOSURE_PCT = _f("MAX_TOTAL_EXPOSURE_PCT", "60")

# ──────────────────────────────────────────────
#  Stops, targets & the scale-out ladder
# ──────────────────────────────────────────────
# Stop distances by trader quality. Widened in v3.1 — see RiskManager._sl_percentage.
# Median absolute move on these tokens is 11.1% (6h) / 23.4% (24h), so a 10-18% stop was
# inside the noise. Risk-based sizing keeps dollar risk per trade constant.
# Stop distances, scaled by trader quality. Tightened 2026-10-03 from 20-30%.
#
# Measured on the 28 tokens the copied traders actually bought, absolute price move:
#     5 minutes   median  2.3%   p75   6.9%
#     1 hour      median 11.0%   p75  26.0%
#     6 hours     median 22.8%   p75  58.9%
#
# 15% is the tightest band that still clears the median hourly move. A 10% stop was
# considered and rejected on this data: it sits BELOW the median, and 12 of 22 tokens
# travelled that far within an hour on ordinary noise, so it would eject most positions
# before the trade could work.
#
# Sizing is risk-first (size = risk / stop distance), so a tighter stop produces a LARGER
# position and dollar risk per trade is unchanged at MAX_RISK_PER_TRADE_PCT of the book.
# What a tighter stop buys is a smaller loss per stop-out; what it costs is more of them.
STOP_LOSS_ELITE_PCT = _f("STOP_LOSS_ELITE_PCT", "15")    # score >= 90
STOP_LOSS_STRONG_PCT = _f("STOP_LOSS_STRONG_PCT", "17")  # score >= 80
STOP_LOSS_GOOD_PCT = _f("STOP_LOSS_GOOD_PCT", "20")      # score >= 70
STOP_LOSS_DECENT_PCT = _f("STOP_LOSS_DECENT_PCT", "22")  # score >= 60
DEFAULT_STOP_LOSS_PCT = _f("DEFAULT_STOP_LOSS_PCT", "18")
DEFAULT_TAKE_PROFIT_PCT = _f("DEFAULT_TAKE_PROFIT_PCT", "30")

# ── Take-profit ladder ────────────────────────────────────────────────────────
# "trigger:bank:lock" per tier, comma separated, where bank and lock are percentages:
#   trigger  gain at which the tier fires
#   bank     how much of the ORIGINAL position to sell there
#   lock     where the stop loss moves to, as a gain from entry
#
# Expressed against the ORIGINAL position because that is how a person reads "take 20%
# off". The engine converts to a fraction of what REMAINS, since the holding shrinks at
# every tier: banking 20% of the original at tier 3 means selling 33% of what is left.
#
# The last tier closes whatever is still open, so a winner cannot sit on a position slot
# forever.
# Note the first tier locks at +2%, not 0%. A stop at exactly entry is NOT breakeven once
# costs are counted: the remainder still pays exit slippage and gas, and the entry
# slippage is already sunk. Measured on real quotes (0.25%/side slippage, $0.0036/tx gas,
# $0.179 refundable token-account rent), the TP1 -> stop path nets:
#     stop at +0%  -> +2.1% of position
#     stop at +2%  -> +3.7%
# and the size below which a stranded rent deposit makes it a LOSS falls from $8.26 to
# $4.87. The stop is only 2% tighter on a position that has already travelled +15%, so
# this costs almost nothing in stop-out probability.
_TP_LADDER_DEFAULT = "15:20:2,35:20:10,65:20:35,80:15:55,120:15:85,150:100:115"


def _parse_tp_ladder(raw: str):
    """
    Parse the ladder, falling back to the default rather than refusing to start.

    A malformed ladder must never take the bot down mid-deploy: a running bot with the
    default ladder is strictly better than a dead one, and validate() reports the problem.
    """
    out = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        bits = part.split(":")
        if len(bits) != 3:
            raise ValueError(f"tier '{part}' must be trigger:bank:lock")
        trigger, bank, lock = (float(b) for b in bits)
        out.append((trigger, bank / 100.0, lock))
    if not out:
        raise ValueError("empty ladder")
    return out


try:
    TP_LADDER = _parse_tp_ladder(os.getenv("TP_LADDER", _TP_LADDER_DEFAULT))
    TP_LADDER_ERROR = None
except Exception as _e:      # noqa: BLE001 - reported by validate(), never fatal here
    TP_LADDER = _parse_tp_ladder(_TP_LADDER_DEFAULT)
    TP_LADDER_ERROR = str(_e)

# A position that has reached this tier and then drifted for TP_STALE_HOURS is closed.
# With MAX_OPEN_POSITIONS slots, a winner that stops moving is not free to hold: it costs
# every signal that arrives while all slots are occupied. Set hours to 0 to disable.
TP_STALE_AFTER_TIER = _i("TP_STALE_AFTER_TIER", "3")
TP_STALE_HOURS = _f("TP_STALE_HOURS", "3.0")

# Back-compat aliases. Several modules and notifications read these by name; they are
# derived from the ladder so there is exactly one source of truth.
TIERED_TP1_PCT = TP_LADDER[0][0]
TIERED_TP2_PCT = TP_LADDER[1][0] if len(TP_LADDER) > 1 else TP_LADDER[0][0]
TIERED_TP3_PCT = TP_LADDER[-1][0]
TIERED_TP1_SELL_RATIO = TP_LADDER[0][1]
TIERED_TP2_SELL_RATIO = TP_LADDER[1][1] if len(TP_LADDER) > 1 else 0.0
TP2_LOCK_PROFIT_PCT = _f("TP2_LOCK_PROFIT_PCT", "15.0")       # SL after TP2

# Trailing stop. CRITICAL: the trail only engages AFTER TP1 has banked. Previously it
# activated at +10% while TP1 sat at +20% and the SL check ran first, so any 5% retrace
# closed the whole position before the ladder could fire — not one trade in the entire
# history ever scaled out. Keep the activation above TIERED_TP1_PCT.
TRAIL_ACTIVATION_AFTER_TP1_PCT = _f("TRAIL_ACTIVATION_AFTER_TP1_PCT", "28.0")
TRAIL_DISTANCE_AFTER_TP1_PCT = _f("TRAIL_DISTANCE_AFTER_TP1_PCT", "12.0")
TRAIL_DISTANCE_AFTER_TP2_PCT = _f("TRAIL_DISTANCE_AFTER_TP2_PCT", "25.0")

# Legacy names kept so older code/scripts don't break.
TRAILING_STOP_ACTIVATION_PCT = TRAIL_ACTIVATION_AFTER_TP1_PCT
TRAILING_STOP_DISTANCE_PCT = TRAIL_DISTANCE_AFTER_TP1_PCT

# Measured: the whales this bot copies hold for a median of 53.7h (sampled across
# @DumbCrayonEater 305h, @Chubbi230 150h, @macdegods 61h, @CryptoKaleo 46h,
# @0xLingard 43h, @RareDualJay 28h). A 6h timeout force-sold every position long before
# the trade it was copying had played out. On the measured sample, extending the hold
# raised expectancy from +5.1% to +12.6% per trade.
# This is now a BACKSTOP: the primary exit is the whale's own sell (MIRROR_WHALE_SELLS),
# then the ladder, then the trailing stop.
# 12h, not 48h. This is the single biggest control on how many trades the bot can take:
# with MAX_OPEN_POSITIONS slots, capacity is slots x (24 / hold hours).
#
#      48h ->  2.5 trades/day
#      12h -> 10.0 trades/day
#       6h -> 20.0 trades/day
#
# against a feed offering roughly 48 copyable Solana buys/day. At 48h the bot was its own
# bottleneck, missing ~45 signals a day because every slot was occupied by a position that
# had stopped doing anything.
#
# The TP ladder's stale rule (TP_STALE_AFTER_TIER) only arms at TP3, which just 15.8% of
# trades ever reach, so it could not fix this alone — 45% of trades go green, never reach
# TP3, and used to sit for two days. This is the blunt instrument that catches all of them.
#
# The trade-off, stated plainly: this also closes positions that are DOWN but have not hit
# the stop, realising a loss that might have recovered. For memecoins that is usually the
# right call, but it is a real cost and not a free win.
POSITION_TIMEOUT_HOURS = _f("POSITION_TIMEOUT_HOURS", "12")

# ──────────────────────────────────────────────
#  Killswitches  (these now actually run — see RiskManager.should_take_trade)
# ──────────────────────────────────────────────
MAX_DAILY_LOSS_PCT = _f("MAX_DAILY_LOSS_PCT", "8")
MAX_CONSECUTIVE_LOSSES = _i("MAX_CONSECUTIVE_LOSSES", "6")
# Stop trading entirely if the book falls this far below its starting value.
MAX_DRAWDOWN_PCT = _f("MAX_DRAWDOWN_PCT", "25")
AUTO_HALT_ON_DAILY_LOSS = _b("AUTO_HALT_ON_DAILY_LOSS", "true")

# ──────────────────────────────────────────────
#  Execution (Solana / Jupiter)
# ──────────────────────────────────────────────
ENTRY_SLIPPAGE_BPS = _i("ENTRY_SLIPPAGE_BPS", "250")
EXIT_SLIPPAGE_BPS = _i("EXIT_SLIPPAGE_BPS", "500")

# Native SOL is required for gas. Below GAS_FLOOR_SOL the bot converts a little USDC
# into SOL automatically. Without this the wallet strands itself: it ends up unable to
# pay the ~0.00149 SOL rent to open a token account, so every new-token buy fails.
GAS_FLOOR_SOL = _f("GAS_FLOOR_SOL", "0.012")
GAS_TARGET_SOL = _f("GAS_TARGET_SOL", "0.035")
GAS_TOPUP_MAX_USDC = _f("GAS_TOPUP_MAX_USDC", "6.0")
AUTO_RECLAIM_RENT = _b("AUTO_RECLAIM_RENT", "true")
# Solana charges a REFUNDABLE ~0.00149 SOL (~$0.18) deposit to create a token account,
# and selling out leaves the empty account — and the deposit — behind. On a $5 position
# that is 3.8% of the trade sitting locked. Reclaim it as soon as enough accounts have
# accumulated to be worth one transaction, rather than waiting until gas runs dry: the
# deposit then recycles into the next buy instead of being a permanent leak.
# 3, not 8. Each closed position strands ~$0.179 of refundable rent in a dead token
# account, which is 3.6% of a $5 position and the single largest cost per trade — far
# bigger than slippage (0.25%/side) or gas ($0.0036/tx). Waiting for 8 dead accounts left
# ~$1.29 idle and, worse, turned a profitable TP1 -> breakeven exit into a loss on any
# position under $8.26. Sweeping costs one transaction, so recovering 3 deposits at once
# returns ~$0.54 for ~$0.004.
RECLAIM_WHEN_EMPTY_ACCOUNTS = _i("RECLAIM_WHEN_EMPTY_ACCOUNTS", "3")

# ──────────────────────────────────────────────
#  Token safety (all fail CLOSED — a failed check blocks the trade)
# ──────────────────────────────────────────────
MIN_LIQUIDITY_USD = _f("MIN_LIQUIDITY_USD", "25000")
MAX_5M_SPIKE_PCT = _f("MAX_5M_SPIKE_PCT", "45.0")
# Reject if our position would be a large share of pool liquidity (we'd move the price).
MAX_POSITION_PCT_OF_LIQUIDITY = _f("MAX_POSITION_PCT_OF_LIQUIDITY", "0.5")
REQUIRE_PRICE_CONSENSUS = _b("REQUIRE_PRICE_CONSENSUS", "true")
# A Token-2022 transfer fee we would actually pay on the way out. 500 bps = 5%.
MAX_TRANSFER_FEE_BPS = _f("MAX_TRANSFER_FEE_BPS", "500")
# Two sources must agree within this before we will open a position. This exists to
# catch the two historical price bugs, which were off by 1000x and 16,000x — NOT to
# arbitrate 12% noise. Jupiter and DexScreener legitimately differ by 10-15% on a
# volatile memecoin because they sample different pools at different moments, and a 12%
# tolerance was rejecting good signals (observed: MINI at 12.2% apart). 20% still catches
# anything wrong by an order of magnitude.
PRICE_CONSENSUS_TOLERANCE_PCT = _f("PRICE_CONSENSUS_TOLERANCE_PCT", "20.0")

# ──────────────────────────────────────────────
#  Copy-trade sourcing
# ──────────────────────────────────────────────
FOMO_API_KEY = os.getenv("FOMO_API_KEY", "")

# Only copy a whale entry this fresh. Measured on the live API: the /v2/alerts feed runs
# 15s behind on the free plan with a median alert age around 4 minutes, so this window is
# achievable. The old per-trader /positions endpoint, by contrast, returned positions whose
# median age was HOURS — of 1,391 sampled open positions, zero were under an hour old.
# That is why the old bot was buying whale exit liquidity.
# 30 minutes, not 15. Measured 2026-10-03 on the authenticated websocket: buy frames had
# a MEDIAN age of 1,128s and only 17 of 42 were under 900s, because the free plan is
# replay-heavy and most of what arrives is already past the old gate. Doubling it roughly
# doubles usable supply. The risk of a staler entry is bounded by MAX_5M_SPIKE_PCT, which
# still refuses anything that has already run.
MAX_SIGNAL_AGE_SECONDS = _f("MAX_SIGNAL_AGE_SECONDS", "1800")     # 30 minutes

# Signal source. The alerts feed is the only endpoint that reports FRESH entries.
#
# CREDIT BUDGET — measured from the live API catalog on 2026-10-02:
#   free tier         250,000 credits/month  (~8,300/day) and 20 requests/minute
#   /v2/alerts        125 credits per call
#   /v2/leaderboard/* 250 credits per call (per window)
#   /v2/users/{h}     2,500 credits per resolved handle
#
# Polling /v2/alerts once a minute would cost 180,000 credits/day and exhaust the
# MONTHLY budget in under two days. So the WEBSOCKET is the primary signal path (a
# persistent push connection, 15s delayed on the free plan) and the REST feed is only a
# low-frequency safety net for websocket downtime. Raise these intervals, or upgrade the
# FOMO plan, if you want faster polling — upgrading that plan is probably the single
# highest-leverage spend for this bot.
USE_ALERT_FEED = _b("USE_ALERT_FEED", "true")
ALERT_FEED_LIMIT = _i("ALERT_FEED_LIMIT", "100")
# Seconds between REST polls of /v2/alerts. 7200 = 12/day = 1,500 credits/day.
ALERT_POLL_INTERVAL_SECONDS = _f("ALERT_POLL_INTERVAL_SECONDS", "7200")
# Credits we allow ourselves per UTC day. 250,000/month / 30 = 8,333. The alert
# poll interval is derived from what is left of this, so a websocket outage
# degrades to slower polling instead of burning the month in 1.4 days.
DAILY_CREDIT_BUDGET = _i("DAILY_CREDIT_BUDGET", "8000")

# A SEPARATE constraint from the credit budget, and one the bot used to ignore entirely:
# the free plan rejects more than 20 requests/minute per key with HTTP 429. The scout
# backfill's rapid paging consumed the whole minute and the leaderboard refresh behind it
# came back empty, which is indistinguishable from "no trader qualifies". 18 leaves
# headroom for the websocket's own reconnect traffic.
FOMO_MAX_REQUESTS_PER_MIN = _i("FOMO_MAX_REQUESTS_PER_MIN", "18")
# Prefer the websocket; only poll REST when the socket is down or on the interval above.
PREFER_WEBSOCKET = _b("PREFER_WEBSOCKET", "true")

# An open websocket is not proof of a working signal source. The free plan reports
# realtime=False and holds a buffer of ~7,000 events, and a connection can spend its time
# replaying that backlog: every replayed frame measured was 1,900-2,700s old against a
# 900s MAX_SIGNAL_AGE_SECONDS. The bot used to treat "socket open" as "feed healthy" and
# so throttled REST polling to once every 2 hours while discarding everything the socket
# delivered. These two bound how long a socket is believed without evidence.
WS_FRESH_GRACE_SECONDS = _f("WS_FRESH_GRACE_SECONDS", "120")    # trust right after connect
WS_FRESH_TIMEOUT_SECONDS = _f("WS_FRESH_TIMEOUT_SECONDS", "600")  # then require proof

# Which leaderboard windows to fetch, and how often. Each window is a separate 250-credit
# call, so 2 windows every 12h ≈ 1,000 credits/day.
# Proven records only. The API accepts 24h, 7d, 30d, all.
#
# 24h is deliberately absent: measured 2026-10-03 it contributed 23 quality handles and
# covered 0 of 90 Solana buy alerts, so it paid 250 credits a refresh to surface exactly
# the daily-hot-hand traders we do not want to copy. A trader worth following shows up on
# the longer windows too.
LEADERBOARD_WINDOWS = [
    w.strip() for w in os.getenv("LEADERBOARD_WINDOWS", "7d,30d,all").split(",") if w.strip()
]

# How much proof a window represents, used to break ties when one trader ranks on several.
# A long record beats a short one even when the short one scores better.
LEADERBOARD_WINDOW_PROOF = {"24h": 1, "7d": 2, "30d": 3, "all": 4}

# Only 8% of traders appearing in the alerts feed are on any leaderboard (measured), so
# requiring leaderboard membership rejects ~92% of live signals. When we see a qualifying
# alert from an unknown trader we can resolve them via /v2/users/{handle} and cache the
# result permanently — but that costs 2,500 credits, so it is strictly budgeted per day.
RESOLVE_UNKNOWN_TRADERS = _b("RESOLVE_UNKNOWN_TRADERS", "true")
MAX_TRADER_RESOLUTIONS_PER_DAY = _i("MAX_TRADER_RESOLUTIONS_PER_DAY", "1")

# Allow copying a trader we could NOT verify against a leaderboard.
#
# MEASURED 2026-10-03 over a live websocket session: of 29 Solana buy alerts, exactly 1
# came from a leaderboard-verified trader — a 3% verification rate. With this off the bot
# ignores 97% of its signal flow and takes roughly 0.5 trades/hour.
#
# These are not random strangers: FOMO only emits alerts for traders it tracks, and the
# rejected ones were posting $3k-$200k positions. They simply are not in the top 150 of
# any leaderboard window. Turning this on trades them behind compensating controls:
# a much higher conviction floor (UNVERIFIED_MIN_WHALE_USD), the LOWEST sizing tier, and
# every safety, liquidity and price-consensus gate unchanged.
ALLOW_UNVERIFIED_TRADERS = _b("ALLOW_UNVERIFIED_TRADERS", "false")

# Conviction floor applied ONLY to unverified traders. We know nothing about their skill,
# so we demand they are putting real money behind the call.
UNVERIFIED_MIN_WHALE_USD = _f("UNVERIFIED_MIN_WHALE_USD", "5000")

# Resolving a handle costs 2,500 credits and is cached forever, so spend the daily budget
# on traders who actually keep producing signals rather than the first stranger seen.
RESOLVE_AFTER_SIGHTINGS = _i("RESOLVE_AFTER_SIGHTINGS", "3")

# ── TRADER SCOUT ──────────────────────────────────────────────────────────
# Every sell alert carries a signed realizedPnlUsd, so the bot can watch traders close
# positions and build its own measured track record for FREE. A trader qualifies once we
# have personally observed enough closed trades to judge them — which is a stronger
# filter than leaderboard membership, because it is our measurement of their realized
# results rather than a ranking snapshot.
#
# Measured: the live feed carries ~130 sell alerts/hour, so traders accumulate
# observations within hours rather than the weeks the credit-metered resolver needs.
SCOUT_ENABLED = _b("SCOUT_ENABLED", "true")
# Closed trades we must observe before judging a trader at all.
# 4 was a compromise forced by a broken backfill that could only recover 2.8 hours of
# history, which left just 4 traders clearing the bar. At the feed-wide 51% win rate a
# 4-of-4 record happens by luck 33% of the time, so most of those 4 were noise.
# The backfill now recovers ~22 hours (2,556 closes over 1,190 traders), so the bar can
# be where it should be: 6 closes cuts the luck rate to ~12% and still qualifies ~52
# traders — an order of magnitude more supply than before, at much better evidence.
# 4, not 6. Six bought statistical comfort at the cost of supply (52 copyable traders vs
# 77 on the same 22h of history) and the bot needs to actually trade. A thin record is not
# a quality risk here because the score SCALES with sample size and the sizing tiers
# follow the score: a 4-close trader lands just above the copy floor and draws the
# smallest position, while full size still requires ~40 watched closes.
MIN_OBSERVED_SELLS = _i("MIN_OBSERVED_SELLS", "4")
# Score (same 0-100 scale as the leaderboard) a scouted trader must reach to be copied.
MIN_SCOUT_SCORE = _f("MIN_SCOUT_SCORE", "60")
# Ignore dust closes when scoring — they are noise, not evidence.
SCOUT_MIN_SELL_USD = _f("SCOUT_MIN_SELL_USD", "250")
# On a host with no persistent disk the scout record is wiped every restart. The alerts
# feed buffers ~10,000 events, so we page back through sells once at startup to rebuild
# it. 15 pages x 200 costs ~1,875 credits and covers roughly 9 hours of closes.
SCOUT_BACKFILL_PAGES = _i("SCOUT_BACKFILL_PAGES", "15")

# Mirror the whale's EXIT as well as their entry. Without this the bot copies entries and
# then applies its own invented exit ladder — a different strategy with different
# expectancy from the trader it claims to be copying.
MIRROR_WHALE_SELLS = _b("MIRROR_WHALE_SELLS", "true")
# Only mirror a sell if the whale's realized size is at least this fraction of what they
# bought, so a tiny partial trim does not dump our whole position.
MIRROR_SELL_MIN_FRACTION = _f("MIRROR_SELL_MIN_FRACTION", "0.25")
# How many leaderboard traders to poll per cycle, and how often to refresh the board.
TRADER_BATCH_SIZE = _i("TRADER_BATCH_SIZE", "8")
# 12h x 2 windows = 4 calls/day = 1,000 credits/day. Leaderboards barely move.
LEADERBOARD_REFRESH_SECONDS = _f("LEADERBOARD_REFRESH_SECONDS", "43200")
SCAN_INTERVAL_SECONDS = _f("SCAN_INTERVAL_SECONDS", "60")
POSITION_CHECK_INTERVAL_SECONDS = _f("POSITION_CHECK_INTERVAL_SECONDS", "5")
# 5 minutes. On a host without a persistent disk (Render free tier) a restart wipes the
# DB, and this loop is what re-adopts the orphaned positions and puts stop losses back on
# them. Recovery speed is the limit on how long real money sits unmanaged.
RECONCILE_INTERVAL_SECONDS = _f("RECONCILE_INTERVAL_SECONDS", "300")
RECONCILE_MIN_TRADE_AGE_SEC = _f("RECONCILE_MIN_TRADE_AGE_SEC", "90")

# Minimum conviction from the whale: ignore positions smaller than this in USD, they
# are usually dust tests rather than real calls.
MIN_WHALE_COST_BASIS_USD = _f("MIN_WHALE_COST_BASIS_USD", "500")
# Scale our size by the whale's conviction (their cost basis relative to this anchor).
WHALE_CONVICTION_ANCHOR_USD = _f("WHALE_CONVICTION_ANCHOR_USD", "25000")

ALLOWED_CHAINS = os.getenv("ALLOWED_CHAINS", "solana").lower()
# LIVE execution only exists for Solana. Leave this on so a non-Solana signal can never
# be "opened" against a wallet that cannot trade it.
LIVE_SOLANA_ONLY = _b("LIVE_SOLANA_ONLY", "true")

TRADER_COOLDOWN_LOSSES = _i("TRADER_COOLDOWN_LOSSES", "2")
TRADER_COOLDOWN_HOURS = _f("TRADER_COOLDOWN_HOURS", "24.0")
TOKEN_COOLDOWN_HOURS = _f("TOKEN_COOLDOWN_HOURS", "24.0")

MIN_SIGNALS_FOR_SCORING = _i("MIN_SIGNALS_FOR_SCORING", "5")
MIN_TRUST_SCORE_TO_COPY = _f("MIN_TRUST_SCORE_TO_COPY", "60")

TRUST_SCORE_WIN_RATE_WEIGHT = 0.4
TRUST_SCORE_AVG_RETURN_WEIGHT = 0.3
TRUST_SCORE_CONSISTENCY_WEIGHT = 0.2
TRUST_SCORE_RECENCY_WEIGHT = 0.1

# ──────────────────────────────────────────────
#  Paper-mode realism
# ──────────────────────────────────────────────
# Applied ONLY in paper mode. It used to be applied to live fills too, which stored a
# random number as the entry price of a real position.
PAPER_SLIPPAGE_MIN_PCT = _f("PAPER_SLIPPAGE_MIN_PCT", "0.8")
PAPER_SLIPPAGE_MAX_PCT = _f("PAPER_SLIPPAGE_MAX_PCT", "3.0")
# Round-trip cost charged against paper trades so simulated results are not optimistic.
PAPER_FEE_PCT_PER_SIDE = _f("PAPER_FEE_PCT_PER_SIDE", "0.35")

# ──────────────────────────────────────────────
#  Misc
# ──────────────────────────────────────────────
DEXSCREENER_API_BASE = "https://api.dexscreener.com/latest"
PRICE_CHECK_INTERVALS = [300, 900, 3600, 14400, 86400]
DATABASE_PATH = os.getenv("DATABASE_PATH", "data/fomo_bot.db")
SUPPORTED_CHAINS = ["solana", "ethereum", "bsc", "base", "arbitrum"]
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

# Self-ping to stop a Render FREE web service sleeping after ~15 minutes of no inbound
# HTTP. Asleep, the websocket is dead and the 5-second stop-loss loop is not running.
# 600s is comfortably inside the window. Set 0 to disable (e.g. on a Background Worker,
# which never sleeps).
KEEPALIVE_INTERVAL_SECONDS = _f("KEEPALIVE_INTERVAL_SECONDS", "600")
KEEPALIVE_URL = os.getenv("KEEPALIVE_URL", "") or os.getenv("RENDER_EXTERNAL_URL", "")


def validate() -> list[str]:
    """
    Pre-flight configuration check. Returns a list of fatal problems.
    Called at startup so a misconfigured LIVE deployment refuses to trade rather than
    discovering the problem with real money.
    """
    errors = []
    warnings = []

    if not TELEGRAM_BOT_TOKEN:
        errors.append("TELEGRAM_BOT_TOKEN is not set.")
    if not TELEGRAM_ADMIN_CHAT_ID:
        errors.append(
            "TELEGRAM_ADMIN_CHAT_ID is not set. Every command would be unauthenticated "
            "and notifications would go nowhere."
        )

    if TRADING_MODE not in ("PAPER", "LIVE"):
        errors.append(f"TRADING_MODE must be PAPER or LIVE, got '{TRADING_MODE}'.")

    # The leaderboard decides which traders the bot is ALLOWED to copy, so a bad window
    # name here is not cosmetic: the call 400s, the window contributes no traders, and
    # the bot looks like it is running fine while being unable to trade. This was the
    # root cause of a 48-minute live run that saw 258 alerts and took 0 trades.
    _ALLOWED_WINDOWS = ("24h", "7d", "30d", "all")
    _bad = [w for w in LEADERBOARD_WINDOWS if w not in _ALLOWED_WINDOWS]
    if _bad:
        errors.append(
            f"LEADERBOARD_WINDOWS contains {_bad}, which the API rejects with HTTP 400. "
            f"Allowed: {', '.join(_ALLOWED_WINDOWS)}."
        )
    if not LEADERBOARD_WINDOWS:
        errors.append("LEADERBOARD_WINDOWS is empty — no trader would ever be verified.")
    elif not ({"30d", "all"} & set(LEADERBOARD_WINDOWS)):
        warnings.append(
            "LEADERBOARD_WINDOWS has no long window (30d/all). Measured 2026-10-03: with "
            "24h+7d only, 0 of 90 Solana buy alerts came from a trader clearing the "
            "quality floor — the elite traders in the Solana feed rank on the longer "
            "windows. Use 24h,7d,30d,all."
        )

    if TRADING_MODE == "LIVE":
        if not SOLANA_PRIVATE_KEY:
            errors.append("TRADING_MODE=LIVE but SOLANA_PRIVATE_KEY is empty.")
        if not SOLANA_WALLET_ADDRESS:
            errors.append("TRADING_MODE=LIVE but SOLANA_WALLET_ADDRESS is empty.")
        if MAX_POSITION_SIZE_USD <= 0:
            errors.append("MAX_POSITION_SIZE_USD must be > 0 in LIVE mode.")

    if MILESTONES_ERROR:
        errors.append(f"POSITION_SIZE_MILESTONES is malformed ({MILESTONES_ERROR}).")
    _ms = [m[1] for m in POSITION_SIZE_MILESTONES]
    if _ms != sorted(_ms):
        errors.append(
            f"POSITION_SIZE_MILESTONES sizes must increase with the book, got {_ms}.")
    if POSITION_SIZE_MILESTONES[0][0] > 0:
        errors.append(
            "POSITION_SIZE_MILESTONES must start at book 0 so there is a size floor for "
            "a small book.")
    if MAX_POSITION_SIZE_USD_CEILING < MAX_POSITION_SIZE_USD:
        errors.append(
            f"MAX_POSITION_SIZE_USD_CEILING (${MAX_POSITION_SIZE_USD_CEILING:.0f}) is below "
            f"MAX_POSITION_SIZE_USD (${MAX_POSITION_SIZE_USD:.0f}); the floor would be "
            "clamped away."
        )

    if TP_LADDER_ERROR:
        errors.append(f"TP_LADDER is malformed ({TP_LADDER_ERROR}); using the default.")

    _trigs = [t[0] for t in TP_LADDER]
    if _trigs != sorted(set(_trigs)):
        errors.append(f"TP_LADDER triggers must strictly increase, got {_trigs}.")
    _banked = sum(t[1] for t in TP_LADDER[:-1])
    if _banked >= 1.0:
        errors.append(
            f"TP_LADDER banks {_banked * 100:.0f}% of the position before the final tier; "
            "it must leave something for the last tier to sell."
        )
    for _i_, (_trig, _bank, _lock) in enumerate(TP_LADDER, start=1):
        if _lock >= _trig:
            errors.append(
                f"TP_LADDER tier {_i_} locks the stop at +{_lock:.0f}% which is at or above "
                f"its own +{_trig:.0f}% trigger — the position would stop out instantly."
            )
        if not (0.0 < _bank <= 1.0):
            errors.append(f"TP_LADDER tier {_i_} banks {_bank * 100:.0f}%, must be 0-100.")
    if TP_STALE_AFTER_TIER > len(TP_LADDER):
        warnings.append(
            f"TP_STALE_AFTER_TIER ({TP_STALE_AFTER_TIER}) is beyond the last tier "
            f"({len(TP_LADDER)}), so the stale-position rule can never fire."
        )
    if TRAIL_ACTIVATION_AFTER_TP1_PCT <= TIERED_TP1_PCT:
        warnings.append(
            f"TRAIL_ACTIVATION_AFTER_TP1_PCT ({TRAIL_ACTIVATION_AFTER_TP1_PCT}) is not above "
            f"TIERED_TP1_PCT ({TIERED_TP1_PCT}); the trail may pre-empt the ladder."
        )

    if MIN_POSITION_SIZE_USD > MAX_POSITION_SIZE_USD:
        errors.append("MIN_POSITION_SIZE_USD cannot exceed MAX_POSITION_SIZE_USD.")
    if GAS_FLOOR_SOL >= GAS_TARGET_SOL:
        errors.append("GAS_TARGET_SOL must be above GAS_FLOOR_SOL.")

    return errors + [f"(warning) {w}" for w in warnings]
