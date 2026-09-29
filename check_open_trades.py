import asyncio
import aiosqlite
import sys
from datetime import datetime, timezone

sys.path.insert(0, ".")
from core.market_data import MarketData

async def check():
    m = MarketData()
    conn = await aiosqlite.connect("data/fomo_bot.db")
    conn.row_factory = aiosqlite.Row
    c = await conn.execute("SELECT * FROM paper_trades WHERE status=?", ("OPEN",))
    trades = await c.fetchall()

    print(f"=== LIVE OPEN TRADES STATUS ({len(trades)} trades) ===")
    total_unrealized_usd = 0.0

    for t in trades:
        addr = t["token_address"]
        chain = t["chain"]
        p = await m.get_token_price(addr, chain)
        curr_p = p.get("price_usd", 0) if p else 0
        entry = t["entry_price"]
        size = t["position_size_usd"]
        
        if entry > 0 and curr_p > 0:
            pnl_pct = ((curr_p - entry) / entry) * 100
            pnl_usd = size * (pnl_pct / 100)
        else:
            pnl_pct = 0.0
            pnl_usd = 0.0
            
        total_unrealized_usd += pnl_usd
        
        sym = t["token_symbol"].encode("ascii", "replace").decode("ascii")
        if pnl_pct > 0:
            state = "🟢 WINNING"
        elif pnl_pct < 0:
            state = "🔴 LOSING"
        else:
            state = "⚪ BREAKEVEN"
            
        print(f"Trade #{t['id']}: {sym} ({chain})")
        print(f"  Status: {state}")
        print(f"  Entry: ${entry:.8f} | Current: ${curr_p:.8f}")
        print(f"  PnL: {pnl_pct:+.2f}% ({pnl_usd:+.2f} USD)")
        print(f"  Size Invested: ${size:.2f}")
        print(f"  Stop Loss: ${t['stop_loss_price']:.8f} | Take Profit: ${t['take_profit_price']:.8f}")
        print(f"  Opened At: {t['opened_at']}")
        print("-" * 50)
        
    print(f"Total Unrealized Open PnL: ${total_unrealized_usd:+.2f}")
    
    # Portfolio summary
    p_cur = await conn.execute("SELECT * FROM portfolio")
    p_row = await p_cur.fetchone()
    if p_row:
        p_dict = dict(p_row)
        print("=== PORTFOLIO ===")
        print(f"Cash: ${p_dict['current_balance']:.2f}")
        print(f"Realized PnL: ${p_dict['total_pnl_usd']:+.2f} ({p_dict['total_pnl_pct']:+.2f}%)")
        print(f"Closed Trades: {p_dict['total_trades']} (Wins: {p_dict['winning_trades']})")

    await m.close()
    await conn.close()

if __name__ == "__main__":
    asyncio.run(check())
