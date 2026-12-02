# Deribit Testnet adapter — Phase 1

Status: isolated implementation branch; read/auth + sizing preview only.

- WebSocket endpoint is pinned to `wss://test.deribit.com/ws/api/v2`.
- Credentials are read only from `DERIBIT_TESTNET_CLIENT_ID` and `DERIBIT_TESTNET_CLIENT_SECRET`.
- The adapter authenticates with `public/auth`, calls `private/get_account_summary`, `public/get_instruments`, and `public/ticker`.
- Copy sizing preview uses an explicit token-to-instrument allowlist, a 0.25 multiplier, and a 50 USD notional ceiling.
- Unverified chain events and unmapped tokens remain pending.
- **Order submission is deliberately locked.** Deribit inverse and linear contracts have different amount conventions; instrument contract-size/amount-step and margin semantics must be validated before any order endpoint is added.
- No scheduled worker, GitHub secrets, automatic deployment, Bybit adapter change, Hugging Face change, Render change, or Production change is included.

Local mocked tests: 5 tests cover Testnet endpoint pinning, authentication response handling, unverified receipt rejection, explicit mapping, sizing cap, and locked order submission.

Official API overview: https://docs.deribit.com/
