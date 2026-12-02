import unittest
from chain_receipt_verifier import ChainReceiptVerifier,TRANSFER_TOPIC,SWAP_TOPICS
W="0x"+"1"*40; T="0x"+"2"*40; U="0x"+"3"*40; P="0x"+"4"*40
def topic(a): return "0x"+"0"*24+a[2:].lower()
def log(a,s,r,n,i): return {"address":a,"topics":[TRANSFER_TOPIC,topic(s),topic(r)],"data":hex(n),"logIndex":hex(i)}
class R:
 def __init__(self,x): self.x=x
 def raise_for_status(self): pass
 def json(self): return {"result":self.x}
class S:
 def __init__(self,receipt,tx): self.receipt=receipt; self.tx=tx
 def post(self,url,json=None,timeout=None):
  m=json["method"]; p=json["params"]
  vals={"eth_chainId":"0x1","eth_getTransactionReceipt":self.receipt,"eth_getTransactionByHash":self.tx,"eth_getBlockByHash":{"timestamp":hex(1796200000)}}
  if m=="eth_call": vals[m]="0x"+("12" if p[0]["to"].lower()==T else "6")
  return R(vals[m])
class Tst(unittest.TestCase):
 def setUp(self):
  self.h="0x"+"a"*64; self.rec={"transactionHash":self.h,"status":"0x1","blockHash":"0x"+"b"*64,"logs":[{"address":P,"topics":[next(iter(SWAP_TOPICS))],"data":"0x"},log(T,P,W,100*10**18,4),log(U,W,P,200*10**6,5)]}; self.s=S(self.rec,{"from":W})
  self.v=ChainReceiptVerifier(session=self.s,rpc_urls={"ethereum":"https://rpc.example"},stablecoins={"ethereum":[U]},chain_ids={"ethereum":1})
 def test_receipt_proves_quantity_price_side(self):
  r=self.v.verify(chain="ethereum",tx_hash=self.h,wallet=W,token_address=T,expected_side="buy"); self.assertEqual(r["status"],"VERIFIED"); self.assertEqual(r["quantity"],"100"); self.assertEqual(r["execution_price"],"2"); self.assertEqual(r["side"],"buy")
 def test_missing_receipt_pending(self):
  self.s.receipt=None; self.assertEqual(self.v.verify(chain="ethereum",tx_hash=self.h,wallet=W,token_address=T)["status"],"PENDING_RECEIPT_NOT_MINED")
 def test_wallet_mismatch_pending(self):
  self.s.tx={"from":"0x"+"9"*40}; self.assertEqual(self.v.verify(chain="ethereum",tx_hash=self.h,wallet=W,token_address=T)["status"],"PENDING_WALLET_MISMATCH")
 def test_invalid_hash_pending(self):
  self.assertEqual(self.v.verify(chain="ethereum",tx_hash="bad",wallet=W,token_address=T)["status"],"PENDING_INVALID_TX_HASH")
 def test_unsupported_chain_pending(self):
  self.assertEqual(self.v.verify(chain="solana",tx_hash=self.h,wallet=W,token_address=T)["status"],"PENDING_UNSUPPORTED_CHAIN")
 def test_wrong_side_pending(self):
  self.assertEqual(self.v.verify(chain="ethereum",tx_hash=self.h,wallet=W,token_address=T,expected_side="sell")["status"],"PENDING_SIDE_MISMATCH")
if __name__=="__main__": unittest.main()
