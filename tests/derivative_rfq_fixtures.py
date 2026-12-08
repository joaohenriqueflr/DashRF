"""Saved derivative RFQ shapes for layout and callback tests."""

from datetime import datetime, timedelta

from services.derivatives_rfq_state import LOCAL_TZ, barrier_direction, blank, leg

MAKERS = ["XP", "BTG", "Santander", "BGC", "Itaú", "BofA"]


def saved_rfq_fixtures():
    rows = []
    today = datetime.now(LOCAL_TZ).replace(hour=10, minute=32, second=0, microsecond=0)
    definitions = [
        ("PETR4", "Collar", [leg("Put", strike=95), leg(direction="Sell", solve="Strike")], "+P95 / −C?"),
        ("VALE3", "Fence", [leg("Put", strike=95), leg("Put", "Sell", 80), leg(direction="Sell", strike=115)], "+P95 / −P80 / −C115"),
        ("IBOV", "Call KO", [leg(strike=100, barrier="KO", barrier_direction="Up", solve="Barrier Level")], "+C100 KO?"),
        ("ITUB4", "Synthetic Forward", [leg(strike=100), leg("Put", "Sell", 100)], "+C100 / −P100"),
        ("BOVA11", "Vanilla Put", [leg("Put", strike=90)], "+P90"),
        ("BBAS3", "Call KO", [leg(strike=100, barrier="KO", barrier_direction="Up", level=130, solve="Rebate", observation="Discrete — Close")], "+C100 KO130"),
        ("WEGE3", "Ratio Call Spread", [leg(strike=40), leg(direction="Sell", strike=48, ratio=200)], "+C40 / −2C48"),
        ("ABEV3", "Custom Structure", [leg("Put", strike=90, barrier="KI", barrier_direction="Down", level=85, observation="European"), leg(direction="Sell", strike=110), leg(strike=125, maturity="2027-05-21", ratio=150), leg("Put", strike=70), leg(strike=140)], "+P90 KI85 / −C110 / +1.5C125 / +P70 / +C140"),
    ]
    for i, (asset, strategy, legs, summary) in enumerate(definitions):
        r = blank()
        r.update(id=101+i, persisted=True, requester="Test Trader",
                 underlying=asset, strategy=strategy, legs=legs, summary=summary,
                 reference=[38.5,58.5,128500,32.1,121.4,27.8,40,12.5][i], size=100000 if i % 2 == 0 else 2000000,
                 size_unit="Shares" if i % 2 == 0 else "Financial", borrow=["Subsidized","Market","N/A"][i%3],
                 time=f"10:{32-i:02d}", closed=i>=6, unit="Nominal" if i==6 else "Percentage",
                 side="Bid" if i in (3,5) else "Ask", premium=[0,None,2,None,None,1,None,None][i], zero=i==0,
                 saved_maturity=max(item["maturity"] for item in legs), quote_makers=["XP", "BTG", "Santander"])
        r["underlying_enabled"] = True
        r["underlying_position"] = "OWN" if i in (0,1,4,7) else "SELL" if i==6 else "BUY"
        for item in r["legs"]:
            item["barrier_direction"] = barrier_direction(r["unit"], r["reference"], item["level"]) if item["barrier"] != "None" else ""
        r["text"] = f"{strategy} {asset}, reference {r['reference']}, size {r['size']} {r['size_unit']}, expiry 19/02/2027."
        created = today - timedelta(minutes=i)
        r["created_at"] = created.isoformat()
        for j,maker in enumerate(MAKERS):
            value = 114+j if i==0 else 128+j if i==2 else 0.0 if i==5 else round(1.2+j*.05,2)
            r["quotes"][maker] = dict(value=value, delta=0 if i==5 and j==2 else -39000 if j==2 else -39+j if j%2==0 else None,
                delta_unit="Shares" if j==2 else "Contracts" if j==4 else "Percentage",
                best=j==1 and i not in (2,5),
                status="ACTIVE", unit=r["unit"],
                received_at=(created+timedelta(seconds=[85,160,240,50,0,120,95,210][i]+15*j)).isoformat()) if i!=4 and j!=5 else None
        rows.append(r)
    return rows
