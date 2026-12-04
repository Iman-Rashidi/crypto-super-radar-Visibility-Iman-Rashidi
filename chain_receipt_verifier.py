"""Fail-closed EVM transaction receipt verifier for Independent Radar."""
from __future__ import annotations
import json, os, re
from decimal import Decimal
from datetime import datetime, timezone
import requests

TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
SWAP_TOPICS = {"0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822", "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"}
HASH_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")
ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")

class ChainReceiptVerifier:
    """Verifies EVM ERC-20 net wallet flow against a successful on-chain receipt.

    Configure CHAIN_RPC_URLS_JSON and CHAIN_STABLECOINS_JSON as JSON objects keyed
    by Copy.top chain name (e.g. ethereum, base). Missing/blank configuration
    safely leaves chains unsupported; malformed or non-object JSON is rejected.
    """
    @staticmethod
    def _load_config(name):
        raw = os.getenv(name)
        if raw is None or not raw.strip():
            return {}
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{name} must contain a valid JSON object") from exc
        if not isinstance(value, dict):
            raise ValueError(f"{name} must contain a JSON object")
        return value

    def __init__(self, session=None, rpc_urls=None, stablecoins=None, chain_ids=None):
        self.session = session or requests.Session()
        self.rpc_urls = rpc_urls if rpc_urls is not None else self._load_config("CHAIN_RPC_URLS_JSON")
        self.stablecoins = stablecoins if stablecoins is not None else self._load_config("CHAIN_STABLECOINS_JSON")
        self.chain_ids = chain_ids if chain_ids is not None else self._load_config("CHAIN_IDS_JSON")

    def _rpc(self, url, method, params):
        if not isinstance(url, str) or not url.startswith("https://"):
            raise ValueError("RPC endpoint must be HTTPS")
        response = self.session.post(url, json={"jsonrpc":"2.0","id":1,"method":method,"params":params}, timeout=18)
        response.raise_for_status()
        body = response.json()
        if body.get("error") or "result" not in body:
            raise ValueError("RPC_ERROR")
        return body["result"]

    @staticmethod
    def _address(topic):
        return "0x" + topic[-40:].lower()

    def _decimals(self, rpc, token):
        result = self._rpc(rpc, "eth_call", [{"to":token,"data":"0x313ce567"}, "latest"])
        return int(result, 16)

    def verify(self, *, chain, tx_hash, wallet, token_address, expected_side=None):
        chain = str(chain or "").lower().strip()
        tx_hash = str(tx_hash or "").strip()
        wallet = str(wallet or "").lower().strip()
        token = str(token_address or "").lower().strip()
        if not HASH_RE.fullmatch(tx_hash):
            return {"status":"PENDING_INVALID_TX_HASH"}
        if not ADDR_RE.fullmatch(wallet) or not ADDR_RE.fullmatch(token):
            return {"status":"PENDING_INVALID_ADDRESS"}
        rpc = self.rpc_urls.get(chain)
        stable_list = self.stablecoins.get(chain, [])
        if not rpc or not isinstance(stable_list, list) or not stable_list:
            return {"status":"PENDING_UNSUPPORTED_CHAIN"}
        stable_list = [str(x).lower() for x in stable_list if ADDR_RE.fullmatch(str(x))]
        if not stable_list:
            return {"status":"PENDING_NO_STABLECOIN_CONFIG"}
        try:
            actual_chain_id = int(self._rpc(rpc, "eth_chainId", []), 16)
            configured_id = self.chain_ids.get(chain)
            if configured_id is not None and actual_chain_id != int(configured_id):
                return {"status":"PENDING_CHAIN_ID_MISMATCH"}
            receipt = self._rpc(rpc, "eth_getTransactionReceipt", [tx_hash])
            if receipt is None:
                return {"status":"PENDING_RECEIPT_NOT_MINED"}
            if str(receipt.get("transactionHash","")).lower() != tx_hash.lower():
                return {"status":"PENDING_RECEIPT_HASH_MISMATCH"}
            if int(receipt.get("status","0x0"),16) != 1:
                return {"status":"PENDING_TX_REVERTED"}
            tx = self._rpc(rpc, "eth_getTransactionByHash", [tx_hash])
            if not tx or str(tx.get("from","")).lower() != wallet:
                return {"status":"PENDING_WALLET_MISMATCH"}
            block = self._rpc(rpc, "eth_getBlockByHash", [receipt["blockHash"], False])
            if not block:
                return {"status":"PENDING_BLOCK_UNAVAILABLE"}
            executed_at = datetime.fromtimestamp(int(block["timestamp"],16),timezone.utc).isoformat()
            if not any((log.get("topics") or []) and str(log["topics"][0]).lower() in SWAP_TOPICS for log in receipt.get("logs", [])):
                return {"status":"PENDING_NO_SUPPORTED_DEX_SWAP_EVENT"}
            token_decimals = self._decimals(rpc, token)
            stable_decimals = {s:self._decimals(rpc,s) for s in stable_list}
            token_net = Decimal("0")
            quote_nets = {s:Decimal("0") for s in stable_list}
            token_log_indices = []
            for log in receipt.get("logs", []):
                topics = log.get("topics") or []
                if len(topics) < 3 or str(topics[0]).lower() != TRANSFER_TOPIC:
                    continue
                contract = str(log.get("address","")).lower()
                sender, recipient = self._address(topics[1]), self._address(topics[2])
                try:
                    amount = Decimal(int(log.get("data","0x0"),16))
                except Exception:
                    continue
                if contract == token:
                    if recipient == wallet:
                        token_net += amount
                        token_log_indices.append(int(log.get("logIndex","0x0"),16))
                    if sender == wallet:
                        token_net -= amount
                        token_log_indices.append(int(log.get("logIndex","0x0"),16))
                if contract in quote_nets:
                    if recipient == wallet:
                        quote_nets[contract] += amount
                    if sender == wallet:
                        quote_nets[contract] -= amount
            nonzero_quotes = [(s,v) for s,v in quote_nets.items() if v != 0]
            if token_net == 0 or len(nonzero_quotes) != 1:
                return {"status":"PENDING_AMBIGUOUS_TOKEN_OR_QUOTE_FLOW"}
            stable, quote_net = nonzero_quotes[0]
            if token_net > 0 and quote_net < 0:
                side = "buy"
            elif token_net < 0 and quote_net > 0:
                side = "sell"
            else:
                return {"status":"PENDING_FLOW_DIRECTION_MISMATCH"}
            if expected_side and str(expected_side).lower() != side:
                return {"status":"PENDING_SIDE_MISMATCH"}
            quantity = abs(token_net) / (Decimal(10) ** token_decimals)
            quote_amount = abs(quote_net) / (Decimal(10) ** stable_decimals[stable])
            if quantity <= 0 or quote_amount <= 0:
                return {"status":"PENDING_ZERO_FILL"}
            price = quote_amount / quantity
            return {"status":"VERIFIED","chain":chain,"chain_id":actual_chain_id,
                    "tx_hash":tx_hash.lower(),"wallet":wallet,"token_address":token,
                    "quote_token":stable,"side":side,"quantity":str(quantity),
                    "execution_price":str(price),"quote_amount":str(quote_amount),
                    "executed_at":executed_at,
                    "log_indices":sorted(set(token_log_indices))}
        except (requests.RequestException, ValueError, KeyError, TypeError, OverflowError):
            return {"status":"PENDING_RPC_OR_DECODE_ERROR"}
