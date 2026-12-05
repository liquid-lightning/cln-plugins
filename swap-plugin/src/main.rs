//! Pay an invoice that requires a different Liquid asset than you hold.
//!
//! Design: contrib/liquid-poc/CROSS_ASSET_SWAP.md.
//!
//! No pre-negotiated quote: the `assetinvoice` wrapper (`assetinvoice.rs`)
//! carries the invoice and the asset it requires; `payassetinvoice`
//! (`pay.rs`) tries a direct, same-asset payment first, and falling back
//! to a swap, prices it from this node's own local `pricetiers-plugin`
//! and sends leg 1 (a `sendpay` using the final recipient's own
//! payment_hash) with that invoice packed into its `payment_metadata`.
//! The swap-provider's `htlc_accepted` hook (`htlc.rs`) decodes that
//! metadata, prices it live, and either atomically claims it and runs leg
//! 2 via `xpay`, resolving leg 1 with the resulting preimage, or fails
//! leg 1 outright if it isn't profitable at the provider's current price.
//! No direct peer connection between payer and provider is required --
//! leg 1 is routed like any other payment.
//!
//! Pricing (which pairs are quotable, at what rate, with what tier
//! margins) isn't this plugin's job at all -- that's
//! `plugins/pricetiers-plugin`'s, a separate, swappable policy plugin
//! this one calls via a plain local RPC call (`protocol::fetch_price_tiers`).
//!
//! `assetswap-mode` (`config::Mode`) splits the two roles above so each
//! only has the capability it actually needs: a `client` node (the
//! default - every ordinary per-user node) gets the RPCs
//! (`assetinvoice`/`quoteassetinvoice`/`payassetinvoice`/`assetbalances`)
//! but `on_htlc_accepted` always passes a would-be leg-1 HTLC straight
//! through; a `server` node (the shared swap-provider) gets the reverse -
//! `on_htlc_accepted` actually settles leg 1, but every RPC above is
//! refused. See `config::Mode`'s own doc comment.

mod assetinvoice;
mod balances;
mod cltv;
mod config;
mod grpc;
mod htlc;
mod pay;
mod protocol;
mod rpc;

use anyhow::{Error, anyhow};
use cln_plugin::{Builder, HookBuilder};
use cln_rpc::primitives::PublicKey;
use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::str::FromStr;
use std::sync::{Arc, Mutex};

#[derive(Clone)]
struct State {
    config: config::Config,
    /// Seconds per block of each node asked (by RPC socket), found once.
    block_secs: Arc<Mutex<HashMap<PathBuf, u64>>>,
    /// payment_hashes a live hook call of this process has claimed.
    inflight: Arc<Mutex<HashSet<String>>>,
    /// Do we take new swaps (as a provider)?  Only as an important
    /// plugin; settling swaps already under way doesn't depend on it.
    provider: bool,
}

#[tokio::main]
async fn main() -> Result<(), Error> {
    log_panics::init();

    // Not dynamic: a provider must be loaded (from its config file) before
    // lightningd replays a held leg 1 after a restart, and must not be
    // stoppable mid-swap -- `plugin stop` would make lightningd continue
    // the hook and fail leg 1 while leg 2 may still be in flight.
    let Some(plugin) = Builder::new(tokio::io::stdin(), tokio::io::stdout())
        .option(config::OPT_MODE)
        .option(config::OPT_PROVIDER)
        .option(config::OPT_REMOTE)
        .option(config::OPT_SAFETY_BLOCKS)
        .option(config::OPT_MIN_HOP_BUDGET)
        .option(config::OPT_BLOCK_SECONDS)
        .option(config::OPT_LEG2_MAXFEE_PPM)
        .option(config::OPT_LEG2_MAXFEE_BASE)
        .option(config::OPT_GRPC_PORT)
        .option(config::OPT_GRPC_HOST)
        // No ordering against contrib/assetchan's htlc_accepted hook:
        // assetchan only enforces its final-hop asset check on HTLCs for an
        // invoice of its own, and a leg 1 has none here, so whichever hook
        // runs first, a leg 1 reaches this one.
        .hook_from_builder(HookBuilder::new("htlc_accepted", htlc::on_htlc_accepted))
        .rpcmethod(
            "assetinvoice",
            "Create an invoice and package it with the asset it requires \
             into one self-contained string",
            assetinvoice::assetinvoice,
        )
        .rpcmethod(
            "quoteassetinvoice",
            "Estimate what paying an assetinvoice string would cost, from \
             this node's own local pricetiers-plugin config, without \
             paying it",
            pay::quoteassetinvoice,
        )
        .rpcmethod(
            "payassetinvoice",
            "Pay an assetinvoice string, even if it requires an asset you \
             don't directly hold (via a swap-provider node)",
            pay::payassetinvoice,
        )
        .rpcmethod(
            "assetbalances",
            "List this node's channel balance per asset, including \
             ordinary L-BTC channels under \"lbtc\"",
            balances::assetbalances,
        )
        .configure()
        .await?
    else {
        return Ok(());
    };

    let mode = config::Mode::parse(&plugin.option(&config::OPT_MODE)?)?;

    let grpc_bind = match plugin.option(&config::OPT_GRPC_PORT)? {
        None => None,
        Some(port) => {
            let port =
                u16::try_from(port).map_err(|_| anyhow!("bad assetswap-grpc-port {port}"))?;
            let host = plugin.option(&config::OPT_GRPC_HOST)?;
            let ip: std::net::IpAddr = host
                .parse()
                .map_err(|e| anyhow!("bad assetswap-grpc-host {host}: {e}"))?;
            Some(std::net::SocketAddr::new(ip, port))
        }
    };

    let providers: Vec<PublicKey> = plugin
        .option_str("assetswap-provider")?
        .and_then(|v| v.as_str_arr().cloned())
        .unwrap_or_default()
        .iter()
        .map(|s| PublicKey::from_str(s).map_err(|e| anyhow!("bad assetswap-provider {s}: {e}")))
        .collect::<Result<_, _>>()?;

    let remotes = config::parse_remotes(
        &plugin
            .option_str("assetswap-remote")?
            .and_then(|v| v.as_str_arr().cloned())
            .unwrap_or_default(),
    )?;

    let block_seconds = config::parse_block_seconds(
        &plugin
            .option_str("assetswap-block-seconds")?
            .and_then(|v| v.as_str_arr().cloned())
            .unwrap_or_default(),
    )?;

    let int = |name: &str, default: i64| -> Result<i64, Error> {
        Ok(plugin
            .option_str(name)?
            .and_then(|v| v.as_i64())
            .unwrap_or(default))
    };
    let config = config::Config {
        mode,
        providers,
        remotes,
        block_seconds,
        safety_blocks: config::non_negative(
            "assetswap-cltv-safety-blocks",
            int("assetswap-cltv-safety-blocks", 18)?,
        )?,
        min_hop_budget: config::non_negative(
            "assetswap-min-hop-budget",
            int("assetswap-min-hop-budget", 34)?,
        )?,
        leg2_maxfee_ppm: config::non_negative(
            "assetswap-leg2-maxfee-ppm",
            int("assetswap-leg2-maxfee-ppm", 5000)?,
        )?,
        leg2_maxfee_base_msat: config::non_negative(
            "assetswap-leg2-maxfee-base-msat",
            int("assetswap-leg2-maxfee-base-msat", 5000)?,
        )?,
    };

    // Only an important plugin takes new swaps (config::is_important).
    let rpc_file = std::path::Path::new(&plugin.configuration().lightning_dir)
        .join(&plugin.configuration().rpc_file);
    let provider = async {
        let mut rpc = cln_rpc::ClnRpc::new(&rpc_file).await?;
        let cfg: serde_json::Value = rpc
            .call_raw(
                "listconfigs",
                &serde_json::json!({"config": "important-plugin"}),
            )
            .await
            .map_err(|e| anyhow!("listconfigs: {e}"))?;
        Ok::<_, Error>(config::is_important(&cfg, &std::env::current_exe()?))
    }
    .await
    .unwrap_or_else(|e| {
        log::warn!(
            "assetswap: can't tell whether we're an important plugin ({e}): taking no new swaps"
        );
        false
    });
    if mode == config::Mode::Server && !provider {
        log::warn!(
            "assetswap: not started with important-plugin=: paying and settling earlier swaps \
             only, no new swaps as a provider (if this plugin died while holding a leg 1, \
             lightningd would fail it while leg 2 may still be paid)"
        );
    }

    let state = State {
        config,
        block_secs: Arc::new(Mutex::new(HashMap::new())),
        inflight: Arc::new(Mutex::new(HashSet::new())),
        provider,
    };

    // The plugin's network directory: where cln-grpc keeps its certificates.
    let network_dir = PathBuf::from(&plugin.configuration().lightning_dir);
    let plugin = plugin.start(state).await?;
    if let Some(bind) = grpc_bind {
        // A failed gRPC service is logged, not fatal: the swap hook must
        // keep running.
        tokio::spawn(async move {
            if let Err(e) = grpc::serve(bind, &network_dir, rpc_file).await {
                log::error!("assetswap: gRPC service stopped: {e:#}");
            }
        });
    }
    plugin.join().await?;
    Ok(())
}
