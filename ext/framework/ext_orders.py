import sys, json
sys.path.insert(0, ".")
from bot.config import settings
from bot.exchange_extended import ExtendedClient
c = ExtendedClient(settings)
m = c._market("JUP-USD")

async def _go():
    out = []

    r = await c._client.account.get_open_orders(market_names=[m.name])
    for o in r.data:
        out.append({
            "id": str(getattr(o, "id", "")),
            "type": str(getattr(o, "type", getattr(o, "order_type", ""))),
            "side": str(getattr(o, "side", "")),
            "price": str(getattr(o, "price", "")),
            "qty": str(getattr(o, "qty", getattr(o, "amount_of_synthetic", ""))),
            "reduce_only": getattr(o, "reduce_only", None),
            "status": str(getattr(o, "status", "")),
            "tp": str(getattr(o, "take_profit", "")),
            "sl": str(getattr(o, "stop_loss", "")),
            "trigger": str(getattr(o, "trigger_price", "")),
        })
    return out

try:
    rows = c._bridge.run(_go(), timeout=15)
    print("JUP_OPEN_ORDERS_COUNT=" + str(len(rows)))
    for r in rows:
        print("ORD=" + json.dumps(r, default=str))
except Exception as e:
    print("ERR=" + str(e)[:300])
