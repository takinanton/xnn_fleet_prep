import sys, json
sys.path.insert(0, ".")
from bot.config import settings
from bot.exchange_extended import ExtendedClient
c = ExtendedClient(settings)
pos = c.open_positions() or {}
jp = pos.get("JUP-USD") or pos.get("JUP")
print("JUP_POS=" + json.dumps(jp, default=str))
try:
    oo = c.open_orders()
    jup = [o for o in oo if "JUP" in str(o.get("symbol", "")) or "JUP" in str(o.get("market", ""))]
    print("JUP_ORDERS_COUNT=" + str(len(jup)))
    for o in jup:
        print("ORD=" + json.dumps({k: o.get(k) for k in
              ("id", "oid", "symbol", "market", "side", "price", "qty", "size",
               "type", "orderType", "reduceOnly", "reduce_only", "status",
               "triggerPrice", "tpTriggerPrice", "slTriggerPrice")}, default=str))
except Exception as e:
    print("OO_ERR=" + str(e)[:200])
