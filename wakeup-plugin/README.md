# wakeup-plugin

A Core Lightning plugin for the swap-service node of an
[ember](https://github.com/liquid-lightning/ember) deployment. ember stops a
user's node when it has been idle. When an HTLC arrives that this node must
forward to such a node, the plugin holds it, asks ember-server to start that
node, and lets lightningd forward the HTLC once the node is back.

## How it works

On every `htlc_accepted` that is a forward (the onion has a
`short_channel_id`, or a blinded path's `next_node_id`):

1. It finds the next hop's channel with `listpeerchannels`, by short channel
   ID or either alias. If the peer is connected and the channel is normal, the
   HTLC goes on at once. That's the usual case, and it adds no delay.
2. Otherwise it calls ember-server's `ember.wake.v1.Wake/WakeNode` over mTLS.
   ember starts the node and connects it to this one. `NOT_FOUND` means the
   peer isn't an ember node, and the HTLC goes on at once.
3. It polls `listpeerchannels` every 250 ms until the channel is usable
   again: connected, `CHANNELD_NORMAL`, and reestablished.

The whole hold is at most `wakeup-timeout` seconds from when the hook runs.
After that the plugin always returns `continue`: lightningd forwards the HTLC
if the peer is back, and otherwise fails it with its usual temporary channel
failure, so the sender can retry. Final-hop HTLCs are never held.

## Options

| Option | Default | |
| --- | --- | --- |
| `wakeup-url` | unset | ember-server's Wake service, e.g. `https://ember-server-internal.ember-nodes.svc.cluster.local:50053`. Unset: the plugin disables itself. |
| `wakeup-cert-dir` | `/certs` | Holds `ca.pem`, `wake-client.pem` and `wake-client-key.pem`, from `ember-cli gen-swap-certs`. |
| `wakeup-timeout` | `60` | Longest hold, in seconds, 1 to 60. |

If `wakeup-url` is unset, a certificate can't be read, or `wakeup-timeout` is
out of range, the plugin disables itself and says why in lightningd's log.

Load it with `plugin=`, not `important-plugin=`. If it stops, lightningd
forwards HTLCs as it would without it.

## Build

```bash
LIGHTNING_DIR=/path/to/lightning ci/cargo.sh wakeup-plugin build --release
```

`task build` in the repository root builds every plugin. The binary is
`target/release/wakeup-plugin`.

## Tests

`ci/cargo.sh wakeup-plugin test` runs the unit tests: next hop from the onion,
channel lookup by short channel ID, alias or peer, the usable-channel check, and
the timeout option. The end-to-end test is in ember (`tests/e2e/tests/wake_flow.rs`).

## Licence

MIT
