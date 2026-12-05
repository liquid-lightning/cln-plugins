//! The `quoteassetinvoice` and `payassetinvoice` RPC methods (payer side).
//! Neither one negotiates with the provider ahead of time -- there's no
//! request/reply round trip, so no requirement that this node be directly
//! connected to it.
//!
//! `payassetinvoice`'s optional `from_asset` is the caller's own choice of
//! which asset to pay with: omitted, it's automatic (try a direct payment
//! in the invoice's own asset, falling back to a swap only if that fails);
//! given and equal to the invoice's own asset, it's a direct payment with
//! no swap fallback (the caller asked for that asset specifically, so a
//! failure is reported as such); given and different, it skips the direct
//! attempt and goes straight to a swap priced in that asset. The
//! accompanying `from_amount_msat` lets a caller that already knows the
//! provider's rate (e.g. a harness with cross-node visibility, like
//! contrib/liquid-poc/lqui.py) skip this node's own local pricing lookup
//! for the exact leg-1 amount; without it, that amount comes from this
//! node's own local `pricetiers-plugin` -- an estimate, not a commitment,
//! since the provider makes the real decision live when leg 1 actually
//! lands, in `htlc.rs`. Either way it sends leg 1 with the invoice packed
//! into its `payment_metadata`, so the provider learns what to pay for leg
//! 2 from the HTLC itself.
//!
//! `quoteassetinvoice` runs just the local-pricing half, for a caller that
//! wants an estimate before deciding to pay -- it only works if this node
//! happens to hold the same `pricetiers-pair=` config as the provider (see
//! its own doc comment).

use crate::State;
use crate::assetinvoice::checked_wrapper;
use crate::cltv::{block_seconds, payer_leg1_final_cltv};
use crate::protocol::{SwapMetadata, encode_swap_metadata, fetch_price_tiers, leg2_maxfee};
use crate::rpc::{
    asset_layers, getroutes_path_to_sendpay_route, new_rpc, param, require_client_mode, rpc_path,
};
use anyhow::{Error, anyhow};
use cln_plugin::Plugin;
use cln_rpc::ClnRpc;
use cln_rpc::model::requests::{
    DatastoreMode, DatastoreRequest, DecodeRequest, GetinfoRequest, GetroutesRequest,
    SendpayRequest, WaitsendpayRequest, XpayRequest,
};
use cln_rpc::primitives::{Amount, Sha256};
use serde_json::{Value, json};
use std::str::FromStr;

/// The provider knobs a payer assumes when asking for leg 1's CLTV: the
/// defaults of `assetswap-cltv-safety-blocks` (leg-1 blocks) and
/// `assetswap-min-hop-budget` (leg-2 blocks). Not negotiated -- if a
/// provider configured with a bigger budget rejects it, the payer just
/// needs to retry with more (same failure mode as sending too little for
/// the price).
const PROVIDER_SAFETY_BLOCKS: u32 = 18;
const PROVIDER_MIN_HOP_BUDGET: u32 = 34;

/// What the provider prices leg 1 on (`htlc.rs`): leg 2's amount plus the
/// routing-fee budget it allows leg 2, taken as this node's own
/// `assetswap-leg2-maxfee-*` (the defaults, unless set as the provider's).
/// Pricing the invoice's amount alone gives tiers the provider refuses:
/// its floor is its low tier on this cost.
fn leg2_cost(p: &Plugin<State>, amount_msat: u64) -> Result<u64, Error> {
    let cfg = &p.state().config;
    leg2_maxfee(amount_msat, cfg.leg2_maxfee_base_msat, cfg.leg2_maxfee_ppm)
        .and_then(|fee| amount_msat.checked_add(fee))
        .ok_or_else(|| anyhow!("{amount_msat} msat plus leg 2's fee budget doesn't fit in a u64"))
}

/// Notes which asset the payment `payment_hash` goes out in, under
/// `assetchan/pay/<payment_hash>` (assetchan-pay's key): listpays reports
/// its amount in that asset's msat but can't say which asset that is, so
/// wallets read it from here. Best effort - a failed note only costs
/// the wallet its display, never the payment.
async fn note_pay_asset(rpc: &mut ClnRpc, payment_hash: &str, asset: &str) {
    let note = rpc
        .call_typed(&DatastoreRequest {
            generation: None,
            hex: None,
            mode: Some(DatastoreMode::CREATE_OR_REPLACE),
            string: Some(asset.to_string()),
            key: vec!["assetchan".into(), "pay".into(), payment_hash.to_string()],
        })
        .await;
    if let Err(e) = note {
        log::warn!("assetswap: noting the asset of payment {payment_hash}: {e}");
    }
}

/// Ask this node's own `pricetiers-plugin` what paying `assetinvoice` would
/// cost, for display purposes. This is NOT a quote from the swap provider
/// -- it only returns real numbers if this node happens to carry the same
/// `pricetiers-pair=` config the provider uses (set deliberately, e.g. by
/// the harness that also set up the provider), since there's no other way
/// for a payer to learn a remote provider's price without asking it, and
/// asking it is exactly the round trip this design avoids. If this node
/// has no matching config, it fails the same way an unsupported pair
/// would. `from_asset` (optional) prices paying in that asset - the pair
/// payassetinvoice's own `from_asset` would use; omitted, the first pair
/// configured for the invoice's asset.
pub(crate) async fn quoteassetinvoice(p: Plugin<State>, args: Value) -> Result<Value, Error> {
    require_client_mode(&p, "quoteassetinvoice")?;
    let encoded = param(&args, 0, "assetinvoice")
        .and_then(Value::as_str)
        .ok_or_else(|| anyhow!("Missing assetinvoice"))?;
    let from_asset = param(&args, 1, "from_asset").and_then(Value::as_str);
    let mut rpc = new_rpc(&p).await?;
    let wrapper = checked_wrapper(&mut rpc, encoded).await?;
    let cost_msat = leg2_cost(&p, wrapper.amount_msat)?;
    let priced = fetch_price_tiers(&mut rpc, &wrapper.asset, from_asset, cost_msat).await?;
    Ok(json!(priced))
}

pub(crate) async fn payassetinvoice(p: Plugin<State>, args: Value) -> Result<Value, Error> {
    require_client_mode(&p, "payassetinvoice")?;
    let encoded = param(&args, 0, "assetinvoice")
        .and_then(Value::as_str)
        .ok_or_else(|| anyhow!("Missing assetinvoice"))?;
    let tier_name = param(&args, 1, "tier")
        .and_then(Value::as_str)
        .unwrap_or("medium")
        .to_string();
    // from_asset: which asset to pay WITH, the payer's/caller's own choice.
    // Omitted means automatic -- try a direct payment in the invoice's own
    // asset first, falling back to a swap only if that fails (today's
    // default). Given and equal to the invoice's own asset, this is just a
    // direct payment, same as automatic but WITHOUT the swap fallback --
    // the caller said "pay in this asset", so a failure is reported as
    // such, not silently retried as a swap. Given and different, this
    // skips the direct attempt entirely and goes straight to a swap priced
    // in that asset.
    //
    // from_amount_msat (only meaningful alongside a from_asset that
    // differs from the invoice's own): the exact leg-1 amount, letting a
    // caller that already knows the provider's rate -- e.g.
    // contrib/liquid-poc/lqui.py, which reads every node's config
    // directly rather than this node's own -- skip the local
    // pricetiers-plugin lookup below entirely. Most payers won't have a
    // matching `pricetiers-pair=` of their own (that config means "I'm a
    // provider for this pair", which a plain payer isn't), so without an
    // amount here too, the swap would only ever price successfully on a
    // node that happens to also hold that config.
    let from_asset = param(&args, 2, "from_asset")
        .and_then(Value::as_str)
        .map(str::to_string);
    let from_amount_override = param(&args, 3, "from_amount_msat").and_then(Value::as_u64);
    let mut rpc = new_rpc(&p).await?;
    let wrapper = checked_wrapper(&mut rpc, encoded).await?;

    let want_direct = from_asset.as_deref().is_none_or(|a| a == wrapper.asset);
    let direct_err = if want_direct {
        // (An invoice of another chain's node fails here too: xpay refuses
        // an invoice for another network.)
        note_pay_asset(&mut rpc, &wrapper.payment_hash, &wrapper.asset).await;
        let direct = match asset_layers(&mut rpc, &wrapper.asset).await {
            Ok(layers) => rpc
                .call_typed(&XpayRequest {
                    invstring: wrapper.bolt11.clone(),
                    amount_msat: None,
                    dev_use_shadow: None,
                    label: None,
                    localinvreqid: None,
                    maxdelay: None,
                    maxfee: None,
                    partial_msat: None,
                    payer_note: None,
                    retry_for: None,
                    layers: Some(layers),
                })
                .await
                .map_err(Error::from),
            Err(e) => Err(e),
        };
        match direct {
            Ok(res) => return Ok(json!(res)),
            Err(e) => {
                // An explicit from_asset == the invoice's own asset means
                // the caller specifically chose to pay directly -- report
                // that failure as-is, don't silently fall back to a swap
                // in some other asset they didn't ask for.
                if from_asset.is_some() {
                    return Err(anyhow!("payment in {} failed: {e}", wrapper.asset));
                }
                Some(e)
            }
        }
    } else {
        None
    };

    // No direct route (or the caller chose a different asset outright):
    // fall back to a swap-provider.
    let Some(&provider) = p.state().config.providers.first() else {
        return Err(anyhow!(
            "{}no assetswap-provider is configured to attempt a swap",
            direct_err
                .map(|e| format!(
                    "direct payment in asset {} failed ({e}), and ",
                    wrapper.asset
                ))
                .unwrap_or_default()
        ));
    };

    // No negotiation: decide how much to send for leg 1 either from the
    // caller's own explicit amount (alongside their chosen from_asset), or
    // -- failing that -- by pricing it from this node's own local
    // pricetiers-plugin (an estimate; see this function's own doc comment
    // and quoteassetinvoice's). Either way the provider makes the real,
    // binding call live when the HTLC lands (htlc.rs).
    let (from_asset, from_amount_msat) = match (from_asset, from_amount_override) {
        (Some(a), Some(m)) => (a, m),
        (Some(a), None) => {
            let priced = fetch_price_tiers(
                &mut rpc,
                &wrapper.asset,
                Some(&a),
                leg2_cost(&p, wrapper.amount_msat)?,
            )
            .await
            .map_err(|e| anyhow!("can't price paying in {a}: {e}"))?;
            if priced.from_asset != a {
                return Err(anyhow!(
                    "no pair configured paying {a} for {}: provider prices it in {} instead",
                    wrapper.asset,
                    priced.from_asset
                ));
            }
            let tier = priced
                .tiers
                .iter()
                .find(|t| t.name == tier_name)
                .ok_or_else(|| anyhow!("no {tier_name:?} tier for this pair"))?;
            (priced.from_asset, tier.from_amount_msat)
        }
        (None, _) => {
            let priced = fetch_price_tiers(
                &mut rpc,
                &wrapper.asset,
                None,
                leg2_cost(&p, wrapper.amount_msat)?,
            )
            .await
            .map_err(|e| anyhow!("direct payment failed; can't price a swap locally: {e}"))?;
            let tier = priced
                .tiers
                .iter()
                .find(|t| t.name == tier_name)
                .ok_or_else(|| anyhow!("no {tier_name:?} tier for this pair"))?;
            (priced.from_asset, tier.from_amount_msat)
        }
    };

    let decoded = rpc
        .call_typed(&DecodeRequest {
            string: wrapper.bolt11.clone(),
        })
        .await?;
    let leg2_final_cltv = decoded
        .min_final_cltv_expiry
        .ok_or_else(|| anyhow!("invoice has no min_final_cltv_expiry"))?;
    // Leg 1 is in this chain's blocks (the provider's leg-1 node is on our
    // chain), leg 2's final CLTV in the payee's: convert by time. The
    // payee's block time is what its wrapper says, or else taken as ours.
    let s1 = block_seconds(&p, &from_asset, &rpc_path(&p), &mut rpc).await?;
    let s2 = match p.state().config.block_seconds.get(&wrapper.asset) {
        Some(&s) => s,
        None => wrapper.block_seconds.filter(|&s| s > 0).unwrap_or(s1),
    };
    let final_cltv = payer_leg1_final_cltv(
        leg2_final_cltv,
        PROVIDER_SAFETY_BLOCKS,
        PROVIDER_MIN_HOP_BUDGET,
        s1,
        s2,
    )
    .ok_or_else(|| {
        anyhow!("leg 2's final CLTV of {leg2_final_cltv} blocks of {s2}s is too long")
    })?;

    let my_id = rpc.call_typed(&GetinfoRequest {}).await?.id;
    let maxfee_msat = from_amount_msat / 100; // 1% leg-1 routing-fee budget
    let mut layers: Vec<String> = vec!["auto.localchans".into(), "auto.sourcefree".into()];
    layers.extend(asset_layers(&mut rpc, &from_asset).await?);
    let routes = rpc
        .call_typed(&GetroutesRequest {
            source: my_id,
            destination: provider,
            amount_msat: Amount::from_msat(from_amount_msat),
            final_cltv,
            layers,
            maxfee_msat: Amount::from_msat(maxfee_msat),
            maxdelay: None,
            maxhops: None,
            // One part: the provider's htlc_accepted hook judges each HTLC
            // that lands on it as a whole leg 1 (prices it, pays leg 2), so
            // a leg 1 split over several HTLCs can't work. We also only
            // send routes[0] below, whose amount must then be the total.
            maxparts: Some(1),
        })
        .await
        .map_err(|e| {
            anyhow!("no leg-1 route to swap provider {provider} in asset {from_asset}: {e}")
        })?;
    let best = routes
        .routes
        .first()
        .ok_or_else(|| anyhow!("askrene returned no routes to the swap provider"))?;
    let route = getroutes_path_to_sendpay_route(&best.path);

    // What the provider needs to settle leg 2, packed into leg 1 itself --
    // no separate message, so no requirement that we be directly connected
    // to it. The payment_hash below (reused from the FINAL recipient's
    // invoice, not a fresh one) is the hash-link the whole swap's
    // atomicity rests on.
    let metadata = encode_swap_metadata(&SwapMetadata {
        final_bolt11: wrapper.bolt11.clone(),
        to_asset: wrapper.asset.clone(),
    })?;
    // Leg 1 goes out in from_asset (replacing a failed direct attempt's note).
    note_pay_asset(&mut rpc, &wrapper.payment_hash, &from_asset).await;
    rpc.call_typed(&SendpayRequest {
        amount_msat: Some(Amount::from_msat(from_amount_msat)),
        bolt11: None,
        description: None,
        groupid: None,
        label: None,
        localinvreqid: None,
        partid: None,
        payment_metadata: Some(metadata),
        payment_secret: None,
        payment_hash: Sha256::from_str(&wrapper.payment_hash)?,
        route,
    })
    .await?;
    // Until leg 1 settles, however long the provider holds it (it waits for
    // leg 2, and holds while leg 2 may still succeed): a timeout here would
    // report a failure for a payment that can still complete.  It settles
    // at the latest when leg 1's CLTV runs out.
    let res = rpc
        .call_typed(&WaitsendpayRequest {
            groupid: None,
            partid: None,
            timeout: None,
            payment_hash: Sha256::from_str(&wrapper.payment_hash)?,
        })
        .await
        .map_err(|e| {
            // The provider's failure never says which check failed (htlc.rs).
            anyhow!(
                "swap through provider {provider} failed: it refused or couldn't complete leg 1 of \
                 {from_amount_msat} msat in {from_asset} ({e}). It accepts a leg 1 only at or above its own low \
                 tier for the invoice's amount plus its leg-2 fee budget, and fails it if it can't pay leg 2; \
                 its log says which"
            )
        })?;
    Ok(json!(res))
}
