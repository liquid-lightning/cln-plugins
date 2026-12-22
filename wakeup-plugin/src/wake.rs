//! Waking a stopped ember user node for an HTLC this node must forward to
//! it.
//!
//! ember stops idle user nodes (scales them to 0). When an HTLC arrives
//! here for one of them, the `htlc_accepted` hook calls [`hold_for_peer`]
//! before letting lightningd forward it: if the next hop's peer isn't
//! connected, ask ember-server's `ember.wake.v1.Wake` to start it and
//! connect it to us, then wait until its channel is usable again. The whole
//! hold is bounded by `wakeup-timeout` (at most 60s) from when the hook was
//! called. Whatever happens the HTLC is then `continue`d: forwarded if the
//! peer came back, and otherwise failed by lightningd itself with the usual
//! temporary channel failure, so the sender can retry.

use crate::State;
use anyhow::{Context, Error, anyhow};
use cln_plugin::Plugin;
use cln_rpc::ClnRpc;
use serde_json::{Value, json};
use std::path::Path;
use std::time::Duration;
use tokio::time::Instant;
use tonic::transport::{Certificate, Channel, ClientTlsConfig, Identity};

mod pb {
    tonic::include_proto!("ember.wake.v1");
}
use pb::WakeNodeRequest;
use pb::wake_client::WakeClient;

/// The longest an HTLC is held: senders give up on a payment soon after,
/// and ember caps a wake at the same.
pub(crate) const MAX_HOLD: Duration = Duration::from_secs(60);

/// How often to check whether the woken peer's channel is usable again.
const POLL: Duration = Duration::from_millis(250);

#[derive(Clone)]
pub(crate) struct Waker {
    channel: Channel,
    hold: Duration,
}

impl Waker {
    /// Reads `ca.pem`, `wake-client.pem` and `wake-client-key.pem` from
    /// `cert_dir` (the cln-swap-certs Secret, from `ember-cli
    /// gen-swap-certs`) and prepares a lazy mTLS channel to `url`.
    pub(crate) fn new(url: &str, cert_dir: &Path, hold: Duration) -> Result<Self, Error> {
        let read = |name: &str| {
            std::fs::read(cert_dir.join(name))
                .with_context(|| format!("reading {}", cert_dir.join(name).display()))
        };
        let tls = ClientTlsConfig::new()
            .ca_certificate(Certificate::from_pem(read("ca.pem")?))
            .identity(Identity::from_pem(
                read("wake-client.pem")?,
                read("wake-client-key.pem")?,
            ));
        let channel = Channel::from_shared(url.to_string())
            .map_err(|e| anyhow!("bad wakeup-url {url}: {e}"))?
            .tls_config(tls)?
            .connect_lazy();
        Ok(Self { channel, hold })
    }
}

/// `wakeup-timeout` in seconds, which must be 1..=60.
pub(crate) fn hold_from_option(secs: i64) -> Result<Duration, Error> {
    if (1..=MAX_HOLD.as_secs() as i64).contains(&secs) {
        Ok(Duration::from_secs(secs as u64))
    } else {
        Err(anyhow!(
            "wakeup-timeout must be 1 to {} seconds, got {secs}",
            MAX_HOLD.as_secs()
        ))
    }
}

/// The next hop of a forwarded HTLC, as the hook's `onion` gives it.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum NextHop {
    Scid(String),
    Node(String),
}

pub(crate) fn next_hop(onion: &Value) -> Option<NextHop> {
    if let Some(scid) = onion.get("short_channel_id").and_then(Value::as_str) {
        return Some(NextHop::Scid(scid.to_string()));
    }
    onion
        .get("next_node_id")
        .and_then(Value::as_str)
        .map(|id| NextHop::Node(id.to_string()))
}

/// The channel `listpeerchannels` lists for `hop`: by real short channel ID
/// or either alias (a private channel's route hint carries an alias), or
/// any channel with the peer for a blinded path's `next_node_id`.
pub(crate) fn find_channel<'a>(listpeerchannels: &'a Value, hop: &NextHop) -> Option<&'a Value> {
    let channels = listpeerchannels.get("channels")?.as_array()?;
    channels.iter().find(|c| match hop {
        NextHop::Scid(scid) => {
            let s = Some(scid.as_str());
            c.get("short_channel_id").and_then(Value::as_str) == s
                || c.pointer("/alias/local").and_then(Value::as_str) == s
                || c.pointer("/alias/remote").and_then(Value::as_str) == s
        }
        NextHop::Node(id) => c.get("peer_id").and_then(Value::as_str) == Some(id.as_str()),
    })
}

/// Can lightningd forward over this channel right now? The peer must be
/// connected and the channel normal and, where lightningd reports it,
/// reestablished after the reconnect.
pub(crate) fn is_usable(channel: &Value) -> bool {
    channel.get("peer_connected").and_then(Value::as_bool) == Some(true)
        && channel.get("state").and_then(Value::as_str) == Some("CHANNELD_NORMAL")
        && channel.get("reestablished").and_then(Value::as_bool) != Some(false)
}

/// Holds the hook until the next hop's channel is usable or the hold runs
/// out. Returns at once when the peer is connected (the usual case), for a
/// final hop, and for a channel this node doesn't have.
pub(crate) async fn hold_for_peer(p: &Plugin<State>, waker: &Waker, onion: &Value) {
    let started = Instant::now();
    let deadline = started + waker.hold;
    let Some(hop) = next_hop(onion) else {
        return;
    };
    if let Err(e) = hold(p, waker, &hop, started, deadline).await {
        log::warn!("wakeup: {hop:?}: {e:#}; forwarding as is");
    }
}

async fn hold(
    p: &Plugin<State>,
    waker: &Waker,
    hop: &NextHop,
    started: Instant,
    deadline: Instant,
) -> Result<(), Error> {
    let mut rpc = ClnRpc::new(&p.state().rpc_path).await?;
    let all: Value = rpc
        .call_raw("listpeerchannels", &json!({}))
        .await
        .map_err(|e| anyhow!("listpeerchannels: {e}"))?;
    let Some(channel) = find_channel(&all, hop) else {
        return Ok(());
    };
    if is_usable(channel) {
        return Ok(());
    }
    let peer_id = channel
        .get("peer_id")
        .and_then(Value::as_str)
        .ok_or_else(|| anyhow!("channel without peer_id"))?
        .to_string();
    let node_id = hex::decode(&peer_id)?;

    log::info!("wakeup: peer {peer_id} isn't connected; asking ember to wake it");
    let remaining = deadline.saturating_duration_since(Instant::now());
    let request = WakeNodeRequest {
        node_id,
        timeout_ms: u32::try_from(remaining.as_millis()).unwrap_or(u32::MAX),
    };
    let mut client = WakeClient::new(waker.channel.clone());
    match tokio::time::timeout(remaining, client.wake_node(request)).await {
        Err(_) => {
            log::warn!("wakeup: peer {peer_id} not woken within the hold");
            return Ok(());
        }
        Ok(Err(status)) if status.code() == tonic::Code::NotFound => {
            // Not an ember node: nothing to wake.
            return Ok(());
        }
        Ok(Err(status)) => return Err(anyhow!("Wake/WakeNode: {status}")),
        Ok(Ok(_)) => {}
    }

    // ember returns once the node is connected; the channel still has to
    // be reestablished before lightningd can forward over it.
    let filter = json!({"id": peer_id});
    loop {
        let peer: Value = rpc
            .call_raw("listpeerchannels", &filter)
            .await
            .map_err(|e| anyhow!("listpeerchannels: {e}"))?;
        if find_channel(&peer, hop).is_some_and(is_usable) {
            log::info!(
                "wakeup: peer {peer_id} is back after {} ms; forwarding",
                started.elapsed().as_millis()
            );
            return Ok(());
        }
        if Instant::now() + POLL > deadline {
            log::warn!("wakeup: peer {peer_id} woke but its channel isn't usable within the hold");
            return Ok(());
        }
        tokio::time::sleep(POLL).await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hold_option_is_one_to_sixty_seconds() {
        assert_eq!(hold_from_option(60).unwrap(), Duration::from_secs(60));
        assert_eq!(hold_from_option(1).unwrap(), Duration::from_secs(1));
        for bad in [0, -1, 61, 600] {
            assert!(hold_from_option(bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn next_hop_from_onion() {
        assert_eq!(
            next_hop(&json!({"short_channel_id": "103x1x0"})),
            Some(NextHop::Scid("103x1x0".into()))
        );
        assert_eq!(
            next_hop(&json!({"next_node_id": "02aa"})),
            Some(NextHop::Node("02aa".into()))
        );
        assert_eq!(next_hop(&json!({"payload": "00"})), None);
    }

    fn channels() -> Value {
        json!({"channels": [
            {"peer_id": "02aa", "short_channel_id": "103x1x0",
             "alias": {"local": "5x5x5", "remote": "6x6x6"},
             "peer_connected": false, "state": "CHANNELD_NORMAL"},
            {"peer_id": "02bb", "short_channel_id": "104x1x0",
             "peer_connected": true, "state": "CHANNELD_NORMAL", "reestablished": true},
        ]})
    }

    #[test]
    fn finds_channel_by_scid_alias_or_peer() {
        let all = channels();
        for scid in ["103x1x0", "5x5x5", "6x6x6"] {
            let c = find_channel(&all, &NextHop::Scid(scid.into())).unwrap();
            assert_eq!(c["peer_id"], "02aa", "{scid}");
        }
        let c = find_channel(&all, &NextHop::Node("02bb".into())).unwrap();
        assert_eq!(c["short_channel_id"], "104x1x0");
        assert!(find_channel(&all, &NextHop::Scid("999x1x0".into())).is_none());
    }

    #[test]
    fn usable_needs_connected_normal_and_reestablished() {
        let all = channels();
        assert!(!is_usable(&all["channels"][0]));
        assert!(is_usable(&all["channels"][1]));
        let mut c = all["channels"][1].clone();
        c["reestablished"] = json!(false);
        assert!(!is_usable(&c));
        // Older lightningd without the field: connected + normal is enough.
        let mut c = all["channels"][1].clone();
        c.as_object_mut().unwrap().remove("reestablished");
        assert!(is_usable(&c));
        c["state"] = json!("CHANNELD_AWAITING_LOCKIN");
        assert!(!is_usable(&c));
    }
}
