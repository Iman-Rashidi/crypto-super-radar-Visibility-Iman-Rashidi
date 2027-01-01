import sys; sys.path.insert(0,'.')
from crypto_super_radar.whale_pump_protocol import *
def buy(w,usd=2000,ts=1000,cluster=None): return Swap(w,'T','solana',ts,usd,100,60000,'tx',cluster)
def test_alert_three_independent():
 r=evaluate([buy('a'),buy('b'),buy('c')],liquidity_locked=True,safety_ok=True)
 assert r['alert'] and telegram_alert('T','solana','C',r,0.001)
def test_wash_excluded():
 s=Swap('a','T','solana',1100,-2000,-100,60000)
 r=evaluate([buy('a'),s,buy('b'),buy('c')],liquidity_locked=True,safety_ok=True)
 assert r['wash_excluded']==2 and not r['alert']
def test_transfer_not_buy_and_safety_gate():
 r=evaluate([buy('a'),buy('b'),buy('c')],liquidity_locked=False,safety_ok=True)
 assert not r['alert'] and r['trade_authorization']=='NO_TRADE'
def test_discovery_paper_learning():
 assert discover_wallets([{'address':'a','balance_usd':9000},{'address':'b','balance_usd':10}])[0]['wallet']=='a'
 assert paper_outcome(1,{'24h':2.5})['hit_2x']
 assert learn_weights([{'signals':{'whale':True},'hit_2x':True}])['whale']['weight']==1.5
