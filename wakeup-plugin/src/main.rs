//! wakeup-plugin: on the swap-service node, holds an HTLC to forward to a
//! peer that isn't connected while ember-server wakes that node, then lets
//! lightningd forward it. See `wake.rs`.
//!
//! Disables itself when `wakeup-url` is unset or its certificates can't be
//! read, so it can be installed everywhere and switched on per node. Load
//! it with plain `plugin=`, not `important-plugin=`: if it stops,
//! lightningd forwards HTLCs as it would without it.

mod wake;

use anyhow::Error;
use cln_plugin::options::{
    DefaultIntegerConfigOption, DefaultStringConfigOption, StringConfigOption,
};
use cln_plugin::{Builder, Plugin};
use serde_json::{Value, json};
use std::path::{Path, PathBuf};

const OPT_URL: StringConfigOption = StringConfigOption::new_str_no_default(
    "wakeup-url",
    "https URL of ember-server's ember.wake.v1.Wake service. Unset: the plugin disables itself.",
);
const OPT_CERT_DIR: DefaultStringConfigOption = DefaultStringConfigOption::new_str_with_default(
    "wakeup-cert-dir",
    "/certs",
    "Directory with ca.pem, wake-client.pem and wake-client-key.pem (from \
     `ember-cli gen-swap-certs`).",
);
const OPT_TIMEOUT: DefaultIntegerConfigOption = DefaultIntegerConfigOption::new_i64_with_default(
    "wakeup-timeout",
    60,
    "Longest an HTLC is held while its next hop is woken, in seconds (1 to 60).",
);

#[derive(Clone)]
struct State {
    waker: wake::Waker,
    rpc_path: PathBuf,
}

#[tokio::main]
async fn main() -> Result<(), Error> {
    log_panics::init();

    let Some(plugin) = Builder::new(tokio::io::stdin(), tokio::io::stdout())
        .option(OPT_URL)
        .option(OPT_CERT_DIR)
        .option(OPT_TIMEOUT)
        .hook("htlc_accepted", on_htlc_accepted)
        .configure()
        .await?
    else {
        return Ok(());
    };

    let Some(url) = plugin.option(&OPT_URL)? else {
        return plugin.disable("wakeup-url is not set").await;
    };
    let setup = wake::hold_from_option(plugin.option(&OPT_TIMEOUT)?).and_then(|hold| {
        let dir = PathBuf::from(plugin.option(&OPT_CERT_DIR)?);
        wake::Waker::new(&url, &dir, hold)
    });
    let waker = match setup {
        Ok(waker) => waker,
        Err(e) => return plugin.disable(&format!("{e:#}")).await,
    };
    let rpc_path = rpc_path(
        Path::new(&plugin.configuration().lightning_dir),
        &plugin.configuration().rpc_file,
    );

    log::info!("wakeup: waking stopped peers through {url}");
    let plugin = plugin.start(State { waker, rpc_path }).await?;
    plugin.join().await
}

/// The path to connect to lightningd's RPC socket by. lightningd starts
/// plugins in its lightning-dir, so the bare file name works there, and it
/// avoids the socket path length limit (about 104 bytes on macOS) that a
/// deep lightning-dir's absolute path can exceed - lightningd itself binds
/// the socket by its relative name for the same reason. Anywhere else, the
/// absolute path.
fn rpc_path(lightning_dir: &Path, rpc_file: &str) -> PathBuf {
    let in_dir = std::env::current_dir()
        .and_then(|cwd| Ok(cwd.canonicalize()? == lightning_dir.canonicalize()?))
        .unwrap_or(false);
    if in_dir && Path::new(rpc_file).is_relative() {
        PathBuf::from(rpc_file)
    } else {
        lightning_dir.join(rpc_file)
    }
}

/// Holds a forward whose next hop isn't connected (at most
/// `wakeup-timeout`), then always `continue`s. A final hop, or a forward to
/// a connected peer, continues at once.
async fn on_htlc_accepted(p: Plugin<State>, v: Value) -> Result<Value, Error> {
    if let Some(onion) = v.get("onion")
        && wake::next_hop(onion).is_some()
    {
        let waker = p.state().waker.clone();
        wake::hold_for_peer(&p, &waker, onion).await;
    }
    Ok(json!({"result": "continue"}))
}
