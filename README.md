# cln-plugins

This is the home of the Core Lightning plugins of Liquid Lightning: Lightning
channels whose funds are an asset other than BTC, on Liquid or on an EVM
chain, and payments that swap from one asset to another on the way.

Each plugin lives in a directory of its own, with its own README, build,
tests and licence.

> **Status: MVP, not production ready.** The plugins are open-source code for
> testnets. They have not been audited and must not be used with funds that
> matter.

## Plugins

| Plugin | Language | Description |
|---|---|---|
| [liquid-plugin](liquid-plugin/) | Python | Lightning channels in Liquid issued assets |
| [evm-plugin](evm-plugin/) | Python | Lightning channels on EVM chains, in ETH or an ERC-20 token |
| [swap-plugin](swap-plugin/) | Rust | Cross-asset payments through a swap provider |
| [pricetier-plugin](pricetier-plugin/) | Rust | Price quotes for asset swaps |

## How they fit together

- **liquid-plugin** and **evm-plugin** give a node asset channels: the first
  on Liquid, the second on an EVM chain.
- **swap-plugin** connects them: a payer that holds one asset pays an invoice
  in another, and a swap provider that holds both does the exchange.
- **pricetier-plugin** is the pricing policy the swap plugin asks for a price.
  It runs on the same node, and any plugin with the same `pricetiers` RPC
  method can replace it.

See each plugin's README for its requirements, options and RPC methods.

## Checks

CI (`.github/workflows/ci.yml`) runs the tasks of [`Taskfile.yml`](Taskfile.yml);
`task ci` runs the same locally:

- `task fmt-check`: rustfmt on the Rust crates, flake8 (Core Lightning's
  checks, `.flake8`) on all Python
- `task lint`: clippy, warnings denied
- `task build` and `task test`: the Rust crates' unit tests, and evm-plugin's
  unit tests but those needing Foundry (pytest marker `chain`)

The Rust crates build against the Core Lightning fork's crates: `task` fetches
the fork at a pinned commit into `.ci/lightning`, or set `LIGHTNING_DIR` to a
checkout of your own. The Python checks run from a venv in `.ci/venv`; set
`PYTHON` to an interpreter with coincurve wheels (3.12) if your default has
none. `task fmt` formats the Rust code.

The integration suites that start lightningd (swap-plugin's `tests/`, and what
liquid-plugin's and evm-plugin's `run-tests.sh` run) need a build of the fork
and are not part of CI.

## Related repositories

- [Core Lightning fork](https://github.com/MarkCherepovskyi/lightning) with the asset-channel core changes
- [utxo-contract](https://github.com/liquid-lightning/utxo-contract), the EVM contract that evm-plugin talks to
- [dashboard](https://github.com/liquid-lightning/dashboard), a web page for the nodes

## Licence

This repository is MIT licensed; see [`LICENSE`](LICENSE). Each plugin also carries a copy of the same licence in its directory.
