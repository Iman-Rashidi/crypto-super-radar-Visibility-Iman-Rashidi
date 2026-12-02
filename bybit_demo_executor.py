"""Isolated Bybit Demo executor. Live endpoints are rejected unconditionally."""
from __future__ import annotations
import hashlib,hmac,json,os,sqlite3,time
from decimal import Decimal,ROUND_DOWN
from pathlib import Path
from urllib.parse import urlencode
import requests
DEMO_BASE_URL="https://api-demo.bybit.com"
MAX_POSITION_USDT=Decimal("50")
COPY_MULTIPLIER=Decimal("0.25")
STOP_LOSS_PCT=Decimal("0.15")
TAKE_PROFIT_PCT=Decimal("0.45")
RECV_WINDOW="5000"
class BybitDemoExecutor:
 def __init__(self,*,session=None,base_url=DEMO_BASE_URL,db_path=None,api_key=None,api_secret=None,symbol_map=None):
  if base_url != DEMO_BASE_URL: raise ValueError("FAIL_CLOSED: only https://api-demo.bybit.com is permitted")
  self.base_url=DEMO_BASE_URL; self.session=session or requests.Session()
  self.api_key=api_key if api_key is not None else os.getenv("BYBIT_DEMO_API_KEY","")
  self.api_secret=api_secret if api_secret is not None else os.getenv("BYBIT_DEMO_API_SECRET","")
  self.symbol_map=symbol_map if symbol_map is not None else json.loads(os.getenv("BYBIT_DEMO_SYMBOL_MAP_JSON","{}"))
  if db_path is None:
   root=Path(os.getenv("INDEPENDENT_RADAR_DATA_DIR","./independent_radar_data")); root.mkdir(parents=True,exist_ok=True)
   db_path=os.getenv("INDEPENDENT_RADAR_MIRROR_DB_PATH",str(root/"smart_wallet_mirror.sqlite3"))
  self.db_path=str(db_path); Path(self.db_path).parent.mkdir(parents=True,exist_ok=True); self._init_db()
 def _init_db(self):
  with sqlite3.connect(self.db_path) as c:
   c.execute("""CREATE TABLE IF NOT EXISTS bybit_demo_orders(idempotency_key TEXT PRIMARY KEY,tx_hash TEXT NOT NULL,wallet TEXT NOT NULL,symbol TEXT NOT NULL,status TEXT NOT NULL,order_id TEXT,created_at TEXT NOT NULL,response_json TEXT)""")
 @staticmethod
 def _key(fill):
  raw="|".join(str(fill.get(k,"")) for k in ("chain","tx_hash","token_address","side","quantity","execution_price"))
  return hashlib.sha256(raw.encode()).hexdigest()[:32]
 def _claim(self,key,fill,symbol):
  with sqlite3.connect(self.db_path) as c:
   cur=c.execute("""INSERT OR IGNORE INTO bybit_demo_orders(idempotency_key,tx_hash,wallet,symbol,status,created_at) VALUES(?,?,?,?,?,?)""",(key,fill["tx_hash"],fill["wallet"],symbol,"SUBMITTING",str(int(time.time()))))
   return cur.rowcount==1
 def _set_status(self,key,status,order_id=None,response=None):
  with sqlite3.connect(self.db_path) as c:
   c.execute("UPDATE bybit_demo_orders SET status=?,order_id=?,response_json=? WHERE idempotency_key=?",(status,order_id,json.dumps(response or {},separators=(",",":"))[:4000],key))
 def _request(self,method,path,params=None):
  if not self.api_key or not self.api_secret: raise RuntimeError("BYBIT_DEMO_CREDENTIALS_MISSING")
  timestamp=str(int(time.time()*1000)); params=params or {}
  payload=urlencode(sorted((k,str(v)) for k,v in params.items())) if method=="GET" else json.dumps(params,separators=(",",":"),ensure_ascii=False)
  signature=hmac.new(self.api_secret.encode(),(timestamp+self.api_key+RECV_WINDOW+payload).encode(),"sha256").hexdigest()
  headers={"X-BAPI-API-KEY":self.api_key,"X-BAPI-TIMESTAMP":timestamp,"X-BAPI-RECV-WINDOW":RECV_WINDOW,"X-BAPI-SIGN":signature,"Content-Type":"application/json"}
  url=self.base_url+path
  response=self.session.get(url,params=params,headers=headers,timeout=15) if method=="GET" else self.session.post(url,json=params,headers=headers,timeout=15)
  response.raise_for_status(); body=response.json()
  if body.get("retCode")!=0: raise RuntimeError("BYBIT_API_REJECTED_"+str(body.get("retCode","UNKNOWN")))
  return body.get("result") or {}
 @staticmethod
 def _floor_step(value,step): return (value/step).to_integral_value(rounding=ROUND_DOWN)*step
 def execute_verified_fill(self,fill):
  if str(fill.get("status","")).upper()!="VERIFIED": return {"status":"PENDING_UNVERIFIED_RECEIPT"}
  required=("chain","tx_hash","wallet","token_address","side","quantity","execution_price")
  if any(not fill.get(k) for k in required): return {"status":"PENDING_INCOMPLETE_VERIFIED_FILL"}
  if fill.get("wallet_status") not in (None,"ACTIVE"): return {"status":"SKIPPED_TRADER_FIRED"}
  map_key=str(fill["chain"]).lower()+":"+str(fill["token_address"]).lower()
  symbol=str(self.symbol_map.get(map_key,"")).upper().strip()
  if not symbol: return {"status":"SKIPPED_NOT_LISTED","reason":"NO_EXPLICIT_TOKEN_TO_BYBIT_SYMBOL_MAPPING"}
  if not self.api_key or not self.api_secret: return {"status":"SKIPPED_CREDENTIALS_MISSING"}
  if str(fill["side"]).lower() not in ("buy","sell"): return {"status":"REJECTED_INVALID_SIDE"}
  key=self._key(fill)
  if not self._claim(key,fill,symbol): return {"status":"DUPLICATE_IGNORED","idempotency_key":key}
  try:
   instrument=self._request("GET","/v5/market/instruments-info",{"category":"linear","symbol":symbol})
   items=instrument.get("list") or []
   if not items or items[0].get("symbol")!=symbol or items[0].get("status")!="Trading":
    self._set_status(key,"SKIPPED_NOT_LISTED"); return {"status":"SKIPPED_NOT_LISTED","symbol":symbol}
   wallet=self._request("GET","/v5/account/wallet-balance",{"accountType":"UNIFIED"})
   accounts=wallet.get("list") or []
   available=Decimal(str(accounts[0].get("totalAvailableBalance","0"))) if accounts else Decimal("0")
   source_notional=Decimal(str(fill["quantity"]))*Decimal(str(fill["execution_price"]))
   allocation=min(MAX_POSITION_USDT,source_notional*COPY_MULTIPLIER)
   if available<allocation:
    self._set_status(key,"SKIPPED_INSUFFICIENT_BALANCE"); return {"status":"SKIPPED_INSUFFICIENT_BALANCE"}
   lot=items[0].get("lotSizeFilter") or {}; pf=items[0].get("priceFilter") or {}
   step=Decimal(str(lot.get("qtyStep","0.001"))); min_qty=Decimal(str(lot.get("minOrderQty","0")))
   qty=self._floor_step(allocation/Decimal(str(fill["execution_price"])),step)
   if qty<min_qty or qty<=0:
    self._set_status(key,"SKIPPED_BELOW_MINIMUM"); return {"status":"SKIPPED_BELOW_MINIMUM"}
   tick=Decimal(str(pf.get("tickSize","0.01"))); ref=Decimal(str(fill["execution_price"])); buy=fill["side"]=="buy"
   sl=self._floor_step(ref*(Decimal("0.85") if buy else Decimal("1.15")),tick)
   tp=self._floor_step(ref*(Decimal("1.45") if buy else Decimal("0.55")),tick)
   order={"category":"linear","symbol":symbol,"side":"Buy" if buy else "Sell","orderType":"Market","qty":str(qty),"timeInForce":"IOC","positionIdx":0,"orderLinkId":key,"tpslMode":"Full","takeProfit":str(tp),"stopLoss":str(sl),"tpTriggerBy":"MarkPrice","slTriggerBy":"MarkPrice","tpOrderType":"Market","slOrderType":"Market"}
   result=self._request("POST","/v5/order/create",order); oid=result.get("orderId")
   self._set_status(key,"SUBMITTED_DEMO",oid,result)
   return {"status":"SUBMITTED_DEMO","symbol":symbol,"qty":str(qty),"allocation_usdt":str(allocation),"stop_loss":str(sl),"take_profit":str(tp),"order_id":oid,"idempotency_key":key}
  except requests.RequestException:
   self._set_status(key,"UNKNOWN_NO_RETRY"); return {"status":"UNKNOWN_NO_RETRY","idempotency_key":key}
  except RuntimeError as exc:
   self._set_status(key,"FAILED_NO_RETRY",response={"error":str(exc)}); return {"status":"FAILED_NO_RETRY","reason":str(exc)}
