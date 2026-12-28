# liquid-plugin

`assetchan` is the plugin half of Lightning asset channels on Liquid: channels
whose funds are a Liquid issued asset instead of L-BTC. The
[Core Lightning fork](https://github.com/liquid-lightning/lightning) knows a
channel's asset, builds and signs its transactions, and keeps the node's assets
in its wallet, next to its L-BTC. This plugin does the rest.

> **Status: MVP, not production ready.** This is open-source code for
> testnets. It has not been audited, it has known open issues, and it must not
> be used with funds that matter.

## What it does

- **Turns asset channels on.** Core only takes them when a plugin offers their
  feature bit, and the plugin decides which assets (`assetchan-asset`).
- **Opens channels.** `assetchan-open` funds a channel from the node's wallet:
  the asset to the channel's 2-of-2, and an L-BTC fee reserve next to it.
- **Sends assets.** `assetchan-send` pays any address, confidential ones too.
  The node's L-BTC pays every fee.
- **Polices incoming offers.** The `openchannel` hook checks the asset and the
  fee reserve.
- **Keeps a payment in its asset.** `assetchan-invoice` ties an invoice to an
  asset. The `htlc_accepted` hook refuses payments that arrive in another
  asset and forwards that would leave in another one. `assetchan-pay` pays
  only over channels in the invoice's asset.
- **Asset gossip.** Asset channels are never announced in BOLT 7 gossip, so
  plugins tell each other about them in a custom message.

Channels close to an address of the node's wallet. After a unilateral close,
core sweeps the asset outputs there itself and pays the fees with L-BTC from
the same wallet, so keep some L-BTC in it.

## Requirements

- The Core Lightning fork linked above, a version whose wallet keeps assets
  (`listfunds` has `asset_outputs`)
- `elementsd`, reachable over JSON-RPC. It needs no wallet, and has no keys: the
  plugin asks it about the chain and to put transactions together
- Python 3 with `pyln-client`

## Run

The plugin must run as an important plugin and refuses to start otherwise:

```
lightningd --network=liquid-testnet \
    --important-plugin=/path/to/plugin/assetchan/assetchan.py \
    --assetchan-asset=<asset id>
```

`plugin/assetchan/nodes.sh` starts and stops a set of test nodes on Liquid
testnet or Liquid regtest; its header lists the commands and the environment
it reads.

| Option | Default | Meaning |
|---|---|---|
| `assetchan-asset` | none | Liquid asset id we open and accept asset channels in. Repeatable. |
| `assetchan-min-fee-reserve` | 1000 | Smallest L-BTC fee reserve (sat) we accept an asset channel with. |
| `assetchan-max-fee-reserve` | 10000 | Largest L-BTC fee reserve (sat) we accept an asset channel with. |
| `assetchan-default-fee-reserve` | 2000 | L-BTC fee reserve (sat) `assetchan-open` puts up by default. |
| `assetchan-gossip-interval` | 300 | Seconds between two rounds of asset gossip. |
| `assetchan-dual-fund-match` | 0 | Percent of what the opener puts into a dual-funded asset channel that we put in too (0: nothing). |
| `assetchan-dual-fund-max` | 0 | Most units we put into one dual-funded asset channel (0: no limit). |
| `assetchan-elements-rpc` | from the `bitcoin-rpc*` settings | `elementsd`'s JSON-RPC as `http://user:password@host:port`. |
| `assetchan-elements-wallet` | none | The `elementsd` wallet that held the assets before the node's wallet did, to move them from. |
| `assetchan-migrate-wallet` | off | Move everything in that wallet to the node's, and its history. Only for a wallet that is this node's alone. |

Amounts are in the asset's base units; on the wire one unit is 1000 msat.

## RPC

| Method | What it does |
|---|---|
| `assetchan-open` | Opens an asset channel to a connected peer, funded by the node's wallet; with `dual_fund`, through open_channel2, where the peer may add some of the asset |
| `assetchan-close` | Mutually closes a channel; our asset goes to the close address |
| `assetchan-list` | Lists our asset channels |
| `assetchan-funds` | Shows what the node's wallet holds, by asset (as `elements`), and its channels |
| `assetchan-listtransactions` | Lists the transactions that moved an asset of the node's wallet, with the net change per asset. `fee` is 0: `listtransactions` has it |
| `assetchan-listunspent` | Lists the wallet's asset coins; `listfunds` has the L-BTC ones |
| `assetchan-send` | Sends units of an asset from the node's wallet to an address |
| `assetchan-newaddr` | Returns a fresh address of the node's wallet |
| `assetchan-migrate` | Moves an amount of an asset (or `lbtc`) from `assetchan-elements-wallet` to the node's wallet |
| `assetchan-invoice` | Creates an invoice that must be paid in a given asset |
| `assetchan-pay` | Pays an invoice in a given asset, and notes that asset under `assetchan/pay/<payment_hash>` in the datastore |
| `assetchan-layer` | Returns the askrene layer that keeps a payment in one asset |
| `assetchan-listchannels` | Lists gossiped channels with the asset each is in |
| `assetchan-listgossip` | Lists the asset channels known from asset gossip |

`assetchan-invoice` notes each invoice's asset under
`assetchan/invoice/<payment_hash>`; the note stays after payment, so wallets
can show which asset an invoice and a payment were in.

## Moving out of an elementsd wallet

Earlier versions kept a node's assets, and the L-BTC for their fees, in an
`elementsd` wallet. The node's own wallet does now. To bring over what is in the
old one:

- If the wallet is this node's alone, set `assetchan-elements-wallet` to it and
  `assetchan-migrate-wallet`. The plugin moves everything, and later what channels
  from before still close to it. It never deletes the wallet.
- If something else uses the wallet too, leave that flag out and move amounts by
  hand with `assetchan-migrate`.

The first start of the new Core Lightning upgrades its database. The way back is
the fork's `lightning-downgrade --to-db-version=290`, with the node stopped; move
the assets out first, as an older version doesn't see them.

`plugin/assetchan/DESIGN.md`, section 10, has the details.

## Documentation

- `plugin/assetchan/DESIGN.md`: the design of asset channels, core and plugin
- `plugin/assetchan/TESTNET.md`: the test cases run by hand on Liquid testnet
- `plugin/assetchan/ETH.md`: the earlier plan for channels in ETH; the implementation is in evm-plugin
- `docs/Liquid/`: the channel lifecycle, the transactions and the plugin in detail

Some of these documents still use the paths the code had inside the CLN tree
(`contrib/assetchan`).

## Tests

The tests in `plugin/assetchan/tests/` use Core Lightning's `pyln-testing`
fixtures on Liquid regtest and need a build of the CLN fork.
`plugin/assetchan/run-tests.sh` builds it and runs them in Docker, from a
checkout of the fork next to this repository (or in `LIGHTNING_DIR`). The
developer edition runs the suite with `./dev test liquid`.

## Related repositories

- [Core Lightning fork](https://github.com/liquid-lightning/lightning) with the asset-channel core changes
- [swap-plugin](https://github.com/liquid-lightning/swap-plugin) and [pricer-plugin](https://github.com/liquid-lightning/pricer-plugin), for cross-asset payments
- [evm-plugin](https://github.com/liquid-lightning/evm-plugin) and [utxo-contract](https://github.com/liquid-lightning/utxo-contract), for channels on EVM chains
- [dashboard](https://github.com/liquid-lightning/dashboard), a web page for the nodes

## Licence

MIT, see [LICENSE](LICENSE).
