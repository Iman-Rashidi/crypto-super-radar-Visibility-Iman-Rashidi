# Deribit Testnet adapter — Phase 2

Status: isolated implementation branch; authenticated read-only market and contract metadata validation. Order submission remains locked.

- WebSocket endpoint pinned to `wss://test.deribit.com/ws/api/v2`.
- Credentials read only from `DERIBIT_TESTNET_CLIENT_ID` and `DERIBIT_TESTNET_CLIENT_SECRET`.
- Authentication, account summary, instrument listing, instrument detail, ticker, and shallow order-book reads are supported.
- Market methods require explicit instrument allowlisting.
- Instrument validation accepts futures only and requires `state=open`, `is_active=true`, supported inverse/linear type, and positive `contract_size`, `min_trade_amount`, and `tick_size`. `tradable_instruments()` filters the raw catalogue through these gates.
- Inverse futures use USD amount units; linear futures and spot use base-currency amount units. The adapter reports the unit but does not calculate an order amount yet.
- Unverified chain events and unmapped assets remain pending.
- Copy sizing preview remains capped at 0.25x and 50 USD per event, but it is not an executable order quantity.
- **Order submission remains deliberately locked.** Exact amount increments, contract sizing, fees, margin, position mode, reduce-only close behavior, attached stop/TP, and reconciliation require a separate validation phase.
- No scheduled worker, exchange secret values, production endpoint, Bybit adapter change, Hugging Face change, Render change, or Production change is included.

Tests cover Testnet endpoint pinning, authentication response handling, unverified receipt rejection, explicit mapping, sizing cap, locked submission, inverse-vs-linear amount units, halted contract rejection, incomplete metadata, and depth validation.

Official sources:
- https://docs.deribit.com/
- https://support.deribit.com/hc/en-us/articles/38507223482781-API-guidance
- https://support.deribit.com/hc/en-us/articles/31424938981533-Inverse-Futures
