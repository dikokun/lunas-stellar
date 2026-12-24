# Lunas — Autonomous Escrow on Stellar

Lunas is a Soroban smart contract on the Stellar testnet that runs a milestone escrow without a manual custodian. Funds move from buyer to seller only after an on-chain attestation, and every state transition is publicly verifiable.

> **Network:** Stellar Testnet
> **Contract ID:** `CDHAP5JQNE6BFDW6YNP3BOBWKJYEGIYA5M4LGTTKI3A6EUMEQFCKH7NF`

---

## Problem

Peer-to-peer payments on public blockchains still rely on trust between two parties who may not know each other:

- The **buyer** must pay first and hope the seller delivers.
- The **seller** must deliver first and hope the buyer pays.
- A **human arbiter** adds cost, delay, and a single point of failure.
- Off-chain escrow services hold the funds and introduce custody risk.

Lunas removes the middleman by encoding the escrow rules directly in a Soroban contract. The contract holds the funds, enforces the lifecycle, and releases them only when the required attestation is recorded on-chain.

---

## How It Works

Each escrow moves through four on-chain stages. Every stage is a contract invocation with its own transaction hash.

```mermaid
flowchart LR
    A[Create escrow] --> B[Fund escrow]
    B --> C[Attest delivery]
    C --> D[Release funds]
```

| Stage | Purpose | Resulting state |
|-------|---------|-----------------|
| **Create** | Define the escrow: parties, amount, and terms | Escrow record initialized |
| **Fund** | Buyer deposit the agreed asset into the contract | Funds locked in escrow |
| **Attest** | Authorized attestor confirm the milestone or delivery condition | Escrow marked as attested |
| **Release** | Contract transfer the locked funds to the seller | Escrow settled and closed |

Key properties:

- **Autonomous settlement.** Once the attestation is recorded, release follows the contract logic rather than a human signature on a bank transfer.
- **Single source of truth.** Escrow state lives on Stellar, so both parties observe the same status.
- **Auditable trail.** Each stage is a separate transaction, verifiable by anyone on the explorer.
- **Cancel-safe design.** State transitions are gated, so funds cannot be released before funding or without an attestation.

---

## Architecture

Lunas consists of one Soroban contract and three actors.

```mermaid
flowchart TB
    subgraph Actors
        BUY[Buyer]
        SEL[Seller]
        ATT[Attestor / Oracle]
    end

    subgraph Stellar["Stellar Testnet"]
        HZ[Horizon / RPC]
        subgraph Contract["Lunas Escrow Contract"]
            ST[Escrow state machine]
            VAULT[Locked funds]
        end
    end

    BUY -->|create + fund| ST
    ST -->|lock| VAULT
    ATT -->|attest| ST
    ST -->|release| VAULT
    VAULT -->|payout| SEL
    HZ -.->|read state| ST
```

### Components

- **Escrow contract (`CDHAP5…KH7NF`)** — Stores escrow records, enforces allowed transitions, and custodies funds until release.
- **Buyer** — Creates the escrow and funds it.
- **Seller** — Receives the released funds after attestation.
- **Attestor** — Submits the on-chain attestation that authorizes release.

### Escrow lifecycle (state machine)

```mermaid
stateDiagram-v2
    [*] --> Created: create_invoice()
    Created --> Funded: fund_escrow()
    Funded --> Attested: attest_delivery()
    Attested --> Released: release()
    Released --> [*]
```

---

## How to Run

### Prerequisites

- Rust toolchain with the `wasm32v1-none` target (or `wasm32-unknown-unknown` for older toolchains)
- Stellar CLI (or Soroban CLI) with a funded testnet identity
- `cargo` for building and testing

### 1. Clone and build

```bash
git clone https://github.com/dikokun/lunas-stellar.git lunas
cd lunas
cargo build --release --target wasm32v1-none
```

The compiled contract is written to `target/wasm32v1-none/release/lunas.wasm`.

### 2. Run the test suite

```bash
cargo test
```

### 3. Deploy to testnet

```bash
stellar contract deploy \
  --wasm target/wasm32v1-none/release/lunas.wasm \
  --network testnet \
  --source <your-funded-identity>
```

The command prints the deployed contract ID.

### 4. Drive an escrow

The exact argument names depend on your contract interface. The transaction sequence is:

```bash
# 1. Create the escrow (buyer)
stellar contract invoke --id <CONTRACT_ID> --network testnet --source buyer \
  -- create

# 2. Fund the escrow (buyer)
stellar contract invoke --id <CONTRACT_ID> --network testnet --source buyer \
  -- fund

# 3. Attest the milestone (attestor)
stellar contract invoke --id <CONTRACT_ID> --network testnet --source attestor \
  -- attest

# 4. Release the funds (anyone, once attested)
stellar contract invoke --id <CONTRACT_ID> --network testnet --source buyer \
  -- release
```

> Replace `<CONTRACT_ID>`, identity names, and function arguments with the values from your deployment. All four calls must be sent from the correct role for the state to advance.

---

## Tests

The contract test suite covers the full escrow lifecycle and its guard conditions.

```text
running 7 tests
...
test result: ok. 7 passed; 0 failed; 0 ignored
```

**7 tests pass, 0 fail.** The suite verifies:

1. Escrow creation stores the expected state.
2. Funding moves the correct amount into the contract.
3. Attestation from an authorized address succeeds.
4. Release pays the seller after attestation.
5. Release before attestation is rejected.
6. Funding an escrow in the wrong state is rejected.
7. Duplicate or out-of-order transitions are rejected.

---

## Explorer Proof

All four stages were executed on Stellar Testnet. Every transaction below can be inspected on [Stellar Expert](https://stellar.expert/explorer/testnet).

**Contract:** [`CDHAP5JQNE6BFDW6YNP3BOBWKJYEGIYA5M4LGTTKI3A6EUMEQFCKH7NF`](https://stellar.expert/explorer/testnet/contract/CDHAP5JQNE6BFDW6YNP3BOBWKJYEGIYA5M4LGTTKI3A6EUMEQFCKH7NF)

| Stage | Transaction hash | Explorer |
|-------|------------------|----------|
| Create | `3407183dc0cc2e75ca6f4f0fa6d240919b0c10b1281cb3aaa2bdb1d80dc871e2` | [View](https://stellar.expert/explorer/testnet/tx/3407183dc0cc2e75ca6f4f0fa6d240919b0c10b1281cb3aaa2bdb1d80dc871e2) |
| Fund | `fba426b82bbd42602b13d17d42b220555ce83863c1fe7f043cb1c4a6e8b30c16` | [View](https://stellar.expert/explorer/testnet/tx/fba426b82bbd42602b13d17d42b220555ce83863c1fe7f043cb1c4a6e8b30c16) |
| Attest | `2ab235638de78c088bf29c245817c5d4016430ef307fe12487f86525818c7af1` | [View](https://stellar.expert/explorer/testnet/tx/2ab235638de78c088bf29c245817c5d4016430ef307fe12487f86525818c7af1) |
| Release | `4d62d61ee651180a648e36dd2cfafd356a81018e870c1ed17a21455ddb2fd703` | [View](https://stellar.expert/explorer/testnet/tx/4d62d61ee651180a648e36dd2cfafd356a81018e870c1ed17a21455ddb2fd703) |

All four hashes were also confirmed live against `horizon-testnet.stellar.org` at the time of writing.

---

## Notes

- Lunas runs on **Stellar Testnet** only. No real funds are at risk.
- Attestation authority and escrow timeouts are configuration points for production deployments.
- Transaction hashes and the contract ID above are testnet artifacts.

## License

MIT

## Run the agent and frontend

```bash
pip install stellar-sdk
python3 agent.py --help
python3 -m http.server 8000
# open http://localhost:8000/index.html
```

Refund path: `refund(invoice_id, actor)` returns escrowed funds to the payer before attestation, or by the agent after attestation.

## Live dashboard

Open https://dikokun.github.io/lunas-stellar/ and scroll to Live invoice dashboard. It reads every invoice from the contract on Stellar testnet and refreshes every 10 seconds. Agent activity lists the proof transactions with StellarExpert links. Two invoices completed end to end: create, fund, attest, release.
