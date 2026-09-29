import requests
import sqlite3

c = sqlite3.connect("data/fomo_bot.db")
c.row_factory = sqlite3.Row
trades = c.execute("SELECT * FROM paper_trades WHERE status='OPEN'").fetchall()

print("=" * 60)
print("LIVE OPEN TRADES AUDIT")
print("=" * 60)

total_invested = 0.0
total_pnl_usd = 0.0

for t in trades:
    sym = t["token_symbol"]
    addr = t["token_address"]
    chain = t["chain"]
    entry = float(t["entry_price"])
    size = float(t["position_size_usd"])
    sl = float(t["stop_loss_price"])
    tp = float(t["take_profit_price"])
    opened = t["opened_at"]

    total_invested += size

    try:
        url = f"https://api.dexscreener.com/latest/dex/tokens/{addr}"
        r = requests.get(url, timeout=5).json()
        pairs = r.get("pairs", [])
        if pairs:
            # find matching or highest liquidity pair
            curr_price = float(pairs[0].get("priceUsd", 0))
        else:
            curr_price = entry
    except Exception as e:
        curr_price = entry

    pnl_pct = ((curr_price - entry) / entry) * 100 if entry > 0 else 0
    pnl_usd = size * (pnl_pct / 100)
    total_pnl_usd += pnl_usd

    sl_dist = ((sl - curr_price) / curr_price) * 100
    tp_dist = ((tp - curr_price) / curr_price) * 100

    if pnl_pct > 0:
        verdict = "WINNING (GREEN)"
    elif pnl_pct < 0:
        verdict = "LOSING (RED)"
    else:
        verdict = "BREAKEVEN (WHITE)"

    print(f"Trade #{t['id']}: {sym} ({chain.upper()})")
    print(f"  Current Status: {verdict}")
    print(f"  Entry Price:    ${entry:.8f}")
    print(f"  Live Price:     ${curr_price:.8f}")
    print(f"  Unrealized PnL: {pnl_pct:+.2f}% ({pnl_usd:+.2f} USD)")
    print(f"  Position Size:  ${size:.2f}")
    print(f"  Stop Loss:      ${sl:.8f} ({sl_dist:.1f}% away)")
    print(f"  Take Profit:    ${tp:.8f} ({tp_dist:.1f}% away)")
    print(f"  Opened At:      {opened}")
    print("-" * 60)

print(f"Total Invested in Open Positions: ${total_invested:.2f}")
print(f"Total Net Unrealized PnL:        ${total_pnl_usd:+.2f}")
print("=" * 60)
