#!/usr/bin/env python3
"""Asset channels on Liquid: the plugin half (DESIGN.md section 5).

Core knows a channel's asset and builds and signs its transactions, and
its wallet holds our assets next to our L-BTC (listfunds' `asset_outputs` and
`outputs`: one seed, one set of addresses, and one L-BTC balance that pays
every fee).  This plugin does the rest.  elementsd is only asked about the
chain, to put transactions together, and to broadcast: none of its wallets.

- it turns asset channels on: core only takes them when a plugin offers
  their feature bit, and the plugin decides which assets (`assetchan-asset`);
- `assetchan-open` funds an asset channel from that wallet: the asset to the
  channel's 2-of-2 at output n, an L-BTC fee reserve to it at output n+1;
  with `dual_fund`, through open_channel2, where the peer may put in some of
  the asset too: its plugin does that (`openchannel2` hook) from its own
  wallet, by policy (`assetchan-dual-fund-match`);
- `assetchan-send` sends assets, `assetchan-newaddr`, `-funds`, `-listunspent`
  and `-listtransactions` show the wallet by asset;
- the `openchannel` hook polices incoming offers (allowed assets, fee
  reserve).  Channels close to an address of our wallet, as core has it;
- `assetchan-invoice` ties an invoice to an asset, and the `htlc_accepted`
  hook refuses payments that arrive in another one, and forwards that would
  leave in another asset (core refuses those too);
- `assetchan-pay` pays over channels in the invoice's asset only, through an
  askrene layer per asset (`assetchan-layer`): asset channels are never
  announced, so every gossiped channel is an ordinary L-BTC one, and an
  asset payment goes over our own channels, the asset channels other
  plugins told us about, and the invoice's route hints;
- asset gossip: plugins tell each other their asset channels in a custom
  message (see "asset gossip" below), since BOLT 7 gossip can't carry them.
  Core is not involved: the channels only ever exist in our askrene layers;
- after a unilateral close, core sweeps our asset outputs to our close
  address itself, paying the fees with L-BTC from the same wallet (keep
  some there);
- `assetchan-listtransactions` and `assetchan-listunspent` show the wallet by
  asset, and `assetchan-pay` notes the asset each payment goes out in
  (`assetchan/pay/<payment_hash>` in the datastore), as `assetchan-invoice`
  does for invoices: wallets read both;
- our assets used to be in an elementsd wallet (`assetchan-elements-wallet`):
  `assetchan-migrate-wallet` moves everything over, `assetchan-migrate` a
  chosen amount.

It must run as an important plugin (`important-plugin=`), and refuses to
start otherwise: without it, a node would take asset-channel offers in any
asset, and payments in the wrong asset.

Amounts are in the asset's base units; on the wire a unit is 1000 msat.
"""
from elements import ElementsError, ElementsRpc, Tx, TxIn, TxOut, base_units, coins, config_value, rpc_url
from pset import Pset, PsetError, add_blinding, add_prev_txs, witness
from pyln.client import Millisatoshi, Plugin, RpcError, RpcException

import hashlib
import json
import os
import sys
import threading
import time

# Asset channels' feature bit (common/features.h OPT_CHANNEL_ASSET, odd:
# optional).  Plugins can only set feature bits at startup.
CHANNEL_ASSET_FEATURE = 1 << 233
# Asset channels are built on option_anchors_zero_fee_htlc_tx (optional,
# bit 23), which lightningd turns off on Elements: we turn it back on.  (On
# Bitcoin, where it is already on, lightningd refuses to load this plugin.)
ANCHORS_FEATURE = 1 << 23
plugin = Plugin(dynamic=False,
                init_features=CHANNEL_ASSET_FEATURE | ANCHORS_FEATURE,
                node_features=CHANNEL_ASSET_FEATURE | ANCHORS_FEATURE)
plugin.elements = None       # ElementsRpc, built on first use
plugin.lbtc = None           # L-BTC's asset id
plugin.invoice_assets = {}   # payment_hash -> asset of that invoice of ours
plugin.layers = {}           # askrene layer we created -> scids disabled in it
plugin.layers_lock = threading.Lock()
plugin.node_id = None        # our node id
plugin.known = {}            # asset gossip: (scid, source) -> record
plugin.known_lock = threading.Lock()
plugin.applied = {}          # askrene layer -> {(scid, source): what we told askrene}
plugin.v2_inputs = {}        # channel_id -> PSET of what we put into its dual-funded open
plugin.history = {}          # txid -> a transaction of the elementsd wallet we used to have
plugin.addresses = {}        # scriptPubKey -> its address (assetchan-listtransactions)
plugin.block_times = {}      # block hash -> its time (the same)
plugin.new_block = threading.Event()  # wakes migrate()

LBTC = 'lbtc'                           # the "asset" of an ordinary channel
INVOICE_KEY = ['assetchan', 'invoice']  # datastore: + [payment_hash] -> asset
PAY_KEY = ['assetchan', 'pay']          # datastore: + [payment_hash] -> asset paid in
HISTORY_KEY = ['assetchan', 'history']  # datastore: + [txid] -> plugin.history's entry, as JSON
DUST = 546                              # smallest L-BTC change (sat) worth an output
RBF_SEQUENCE = 0xfffffffd               # inputs of ours signal RBF


def check_asset(asset):
    """An asset id is 32 bytes of hex (as elements-cli prints it)."""
    try:
        ok = len(bytes.fromhex(asset)) == 32
    except (TypeError, ValueError):
        ok = False
    if not ok:
        raise RpcException('{!r} is not an asset id (64 hex digits)'.format(asset))


def check_asset_or_lbtc(asset):
    """An asset id, or 'lbtc' for ordinary channels."""
    if asset != LBTC:
        check_asset(asset)


# ---------------------------------------------------------------- elementsd
def rpc_password(cfg):
    """bitcoin-rpcpassword: listconfigs conceals it as "...", but says where
    it was set; read it back from the config file if that's where."""
    opt = cfg.get('bitcoin-rpcpassword', {})
    if opt.get('value_str') not in (None, '...'):
        return opt['value_str']
    path, _, linenum = opt.get('source', '').rpartition(':')
    if not path or not linenum.isdigit():
        return None
    try:
        with open(path) as f:
            line = f.read().splitlines()[int(linenum) - 1]
        key, sep, value = line.partition('=')
    except (OSError, IndexError):
        return None
    if not sep or key.strip() != 'bitcoin-rpcpassword':
        return None
    return value.strip()


def elements(plugin):
    """Our elementsd client (no wallet of it), built on first use."""
    if plugin.elements is None:
        url = plugin.get_option('assetchan-elements-rpc')
        if not url:
            cfg = plugin.rpc.listconfigs()['configs']
            user = config_value(cfg, 'bitcoin-rpcuser')
            password = rpc_password(cfg)
            port = config_value(cfg, 'bitcoin-rpcport')
            if not (user and password and port):
                raise RpcException("can't find elementsd's RPC credentials (bitcoin-rpcuser,"
                                   " bitcoin-rpcpassword, bitcoin-rpcport): set"
                                   " assetchan-elements-rpc=http://user:password@host:port")
            url = rpc_url(user, password, config_value(cfg, 'bitcoin-rpcconnect') or '127.0.0.1',
                          port)
        plugin.elements_url = url
        plugin.elements = ElementsRpc(url)
    return plugin.elements


def lbtc_asset(plugin):
    """The asset id of L-BTC, the fee asset, on this chain."""
    if plugin.lbtc is None:
        plugin.lbtc = elements(plugin).call('dumpassetlabels')['bitcoin']
    return plugin.lbtc


def script_address(ed, scriptpubkey):
    """The (unconfidential) address elementsd gives a script, if any: at the
    top level for a witness script, under 'segwit' for a wrappable one."""
    decoded = ed.call('decodescript', scriptpubkey)
    return decoded.get('segwit', decoded).get('address')


def funding_fee(ed, n_inputs, n_outputs):
    """A fee (sat) for an explicit funding transaction of that shape: twice
    what relay demands, and at least 1000 sat."""
    info = ed.call('getmempoolinfo')
    per_kvb = max(base_units(info.get('minrelaytxfee', 0)),
                  base_units(info.get('mempoolminfee', 0)))
    vbytes = 12 + 70 * n_inputs + 45 * n_outputs
    return max(1000, -(-2 * vbytes * per_kvb // 1000))


def pays(out, scriptpubkey, asset, units):
    """Is this output (decodepsbt's) an explicit units of asset to scriptpubkey?"""
    return (out['script']['hex'] == scriptpubkey and out.get('asset') == asset
            and 'amount' in out and base_units(out['amount']) == units
            and 'blinding_pubkey' not in out)


def funding_outnum(outs, scriptpubkey, asset, amount, lbtc, fee_reserve):
    """Which of a funding PSET's outputs (decodepsbt's) pays `amount` of
    `asset` to the channel, with `fee_reserve` of L-BTC to it right after."""
    for n in range(len(outs) - 1):
        if (pays(outs[n], scriptpubkey, asset, amount)
                and pays(outs[n + 1], scriptpubkey, lbtc, fee_reserve)):
            return n
    raise RpcException('elementsd built a funding transaction without the channel outputs: {}'
                       .format(json.dumps(outs, default=str)))


def feerate(ed, blocks_left):
    """sat/vB for a transaction that must be mined within blocks_left: what
    elementsd estimates for that target, or the relay floor without an
    estimate."""
    info = ed.call('getmempoolinfo')
    floor = float(max(info['mempoolminfee'], info['minrelaytxfee'])) * 1e5
    est = ed.call('estimatesmartfee', max(1, min(1008, blocks_left)))
    return max(floor, float(est['feerate']) * 1e5 if 'feerate' in est else 0)


def tx_fee(rate, n_inputs, n_outputs, n_blinded=0):
    """The fee (sat) at rate sat/vB of a transaction with that many inputs of
    ours and outputs (the fee output not counted), n_blinded of these
    confidential: their proofs are most of its size."""
    return int(rate * (60 + 70 * n_inputs + 80 * n_outputs + 1200 * n_blinded)) + 1


# ------------------------------------------------------- lightningd's wallet
def new_address(plugin):
    """A fresh address of our wallet, for L-BTC and assets alike.
    Unconfidential, as all of them: lightningd can't see into blinded outputs."""
    return plugin.rpc.newaddr('bech32')['bech32']


def address_info(plugin, addr):
    """elementsd's validateaddress of an address, which must be a valid one."""
    info = elements(plugin).call('validateaddress', addr)
    if not info.get('isvalid'):
        raise RpcException('{!r} is not an address on this chain'.format(addr))
    return info


def address_script(plugin, addr):
    return bytes.fromhex(address_info(plugin, addr)['scriptPubKey'])


def wallet_utxos(plugin):
    """What our wallet can spend: its unspent outputs that nothing reserved,
    in L-BTC and in assets.  (Unconfirmed ones are our own change.)"""
    funds = plugin.rpc.listfunds()
    return [{'txid': o['txid'], 'vout': o['output'], 'address': o.get('address', ''),
             'asset': o.get('asset') or lbtc_asset(plugin),
             'units': o['units'] if 'asset' in o else int(o['amount_msat']) // 1000,
             'height': o.get('blockheight', 0)}
            for o in funds['outputs'] + funds.get('asset_outputs', [])
            if not o['reserved'] and o['status'] in ('confirmed', 'unconfirmed')]


def total(utxos):
    return sum(u['units'] for u in utxos)


def choose(utxos, units):
    """Which of utxos to spend for units: the smallest one that does alone,
    else the largest ones until they do; confirmed ones if they do.  None if
    all of them don't."""
    for pool in ([u for u in utxos if u['height']], utxos):
        enough = [u for u in pool if u['units'] >= units]
        if enough:
            return [min(enough, key=lambda u: u['units'])]
        if total(pool) >= units:
            picked = []
            for u in sorted(pool, key=lambda u: -u['units']):
                picked.append(u)
                if total(picked) >= units:
                    return picked
    return None


def fund(plugin, asset, units, lbtc_units, fee_for):
    """Coins of our wallet for units of asset (none if 0), lbtc_units of
    L-BTC and the fee, which is fee_for(how many coins, how many outputs of
    change).  Returns the coins, the change ({asset: units}) and the fee."""
    lbtc = lbtc_asset(plugin)
    utxos = wallet_utxos(plugin)
    spend, change = [], {}
    if units:
        held = [u for u in utxos if u['asset'] == asset]
        spend = choose(held, units)
        if spend is None:
            raise RpcException('not enough of asset {} on chain: this needs {} units, {} are free'
                               ' (coins in channels, or reserved, are not)'
                               .format(asset, units, total(held)))
        if total(spend) > units:
            change[asset] = total(spend) - units
    held = [u for u in utxos if u['asset'] == lbtc]
    fee = 0
    while True:
        lbtc_spend = choose(held, lbtc_units + fee)
        if lbtc_spend is None:
            raise RpcException('not enough L-BTC on chain{}: this needs {} sat, {} are free'
                               ' (L-BTC in channels, or reserved, is not)'
                               .format(' for the fee' if not lbtc_units else '',
                                       lbtc_units + fee, total(held)))
        need = fee_for(len(spend) + len(lbtc_spend), len(change) + 1)
        if need <= fee:
            break
        fee = need
    over = total(lbtc_spend) - lbtc_units - fee
    if over >= DUST:
        change[lbtc] = over
    else:
        fee += over
    return spend + lbtc_spend, change, fee


def outpoints(utxos):
    return [{'txid': u['txid'], 'vout': u['vout']} for u in utxos]


def reserve(plugin, utxos, exclusive=True, blocks=None):
    """Reserve coins of our wallet: nothing else spends them meanwhile, and
    signpsbt insists.  Returns the PSET to release() them with."""
    psbt = elements(plugin).call('createpsbt', outpoints(utxos), [])
    plugin.rpc.reserveinputs(psbt, exclusive=exclusive, reserve=blocks)
    return psbt


def release(plugin, held):
    """Give coins we reserve()d back, if nothing spent them (never raises)."""
    if held:
        try:
            plugin.rpc.unreserveinputs(held)
        except RpcError as e:
            plugin.log('unreserveinputs: {}'.format(e.error), level='warn')


def fund_reserved(plugin, *args):
    """fund(), with the coins reserved: again if something else in lightningd
    (a withdrawal, a channel) took one of them first.  Returns the PSET to
    release() them with, too."""
    for tries_left in (2, 1, 0):
        utxos, change, fee = fund(plugin, *args)
        try:
            return utxos, change, fee, reserve(plugin, utxos)
        except RpcError as e:
            if not tries_left or 'already' not in str(e.error):
                raise


def to_pset(plugin, tx, blinded=None):
    """tx (an elements.Tx) as a PSET lightningd can sign: every input's coin
    filled in; blinded as blind() returns it."""
    ed = elements(plugin)
    blinded = blinded or {}
    plain = Tx(tx.version, tx.inputs,
               [blinded[n][1] if n in blinded else o for n, o in enumerate(tx.outputs)], tx.locktime)
    psbt = ed.call('utxoupdatepsbt', ed.call('converttopsbt', plain.hex(), True))
    return add_blinding(psbt, tx, {n: key for n, (key, _) in blinded.items()}) if blinded else psbt


def sign_inputs(plugin, tx, ours, blinded=None):
    """Put lightningd's signatures on the inputs of tx whose numbers are in
    ours (coins it reserved for us); the others keep theirs."""
    signed = plugin.rpc.signpsbt(to_pset(plugin, tx, blinded), signonly=ours)['signed_psbt']
    final = elements(plugin).call('finalizepsbt', signed, False)['psbt']
    for n in ours:
        tx.inputs[n].script_sig, tx.inputs[n].witness = witness(final, n)


ZERO_BLINDER = '0' * 64


def blind(plugin, tx, utxos, keys):
    """tx with some of its outputs confidential, keys ({number: the key it is
    for}), and what to_pset() needs to know of these.  utxos are the coins it
    spends, in order (elementsd's have blinders).  The blinding must add up,
    which takes one such output more than we care for: the caller adds a
    balance_output()."""
    blinded = {n: (key, tx.outputs[n]) for n, key in keys.items()}
    for n, (key, plain) in blinded.items():
        tx.outputs[n] = TxOut(plain.asset, plain.value, plain.script, bytes.fromhex(key))
    return Tx.parse(elements(plugin).call(
        'rawblindrawtransaction', tx.hex(),
        [u.get('amountblinder', ZERO_BLINDER) for u in utxos], [coins(u['units']) for u in utxos],
        [u['asset'] for u in utxos], [u.get('assetblinder', ZERO_BLINDER) for u in utxos],
        '', False)), blinded


def balance_output(plugin):
    """An output that holds nothing and nobody can spend, to blind()."""
    return TxOut.explicit(lbtc_asset(plugin), 0, b'\x6a')


# ----------------------------------------------------------------- channels
def our_channels(plugin):
    return plugin.rpc.listpeerchannels()['channels']


def channel_summary(c):
    """A channel as assetchan-list and assetchan-funds show it: amounts in units."""
    s = {k: c[k] for k in ('peer_id', 'channel_id', 'short_channel_id', 'state',
                           'opener', 'close_to_addr') if k in c}
    s['asset'] = c.get('asset', LBTC)
    if 'fee_reserve_msat' in c:
        s['fee_reserve'] = int(c['fee_reserve_msat']) // 1000
    s['to_us'] = int(c.get('to_us_msat', 0)) // 1000
    s['total'] = int(c.get('total_msat', 0)) // 1000
    return s


def load_invoice_assets(plugin):
    """The assets assetchan-invoice noted, by payment hash, from the datastore."""
    plugin.invoice_assets = {e['key'][-1]: e['string']
                             for e in plugin.rpc.listdatastore(key=INVOICE_KEY)['datastore']
                             if len(e['key']) == len(INVOICE_KEY) + 1 and 'string' in e}


def allowed_assets(plugin):
    """The assets we open and accept channels in (assetchan-asset)."""
    return plugin.get_option('assetchan-asset') or []


def channel_asset(plugin, scid, channels=None):
    """The asset of our channel with this scid (or local alias), or None if
    we have no such channel: callers must then refuse, not guess."""
    for c in channels if channels is not None else our_channels(plugin):
        if scid in (c.get('short_channel_id'), c.get('alias', {}).get('local')):
            return c.get('asset', LBTC)
    return None


def in_background(request, fn, *args, **kwargs):
    """Run a method that waits on elementsd or on a payment in a thread of
    its own, so our hooks (htlc_accepted!) aren't held up meanwhile."""
    def run():
        try:
            request.set_result(fn(*args, **kwargs))
        except Exception as e:
            request.set_exception(e)
    threading.Thread(target=run, name=request.method, daemon=True).start()


# ------------------------------------------------------------------ methods
def cancel_funding(plugin, peer_id):
    """Tell core that an open failed."""
    try:
        plugin.rpc.fundchannel_cancel(peer_id)
    except RpcError as e:
        plugin.log('fundchannel_cancel: {}'.format(e), level='warn')


def change_outputs(plugin, change):
    """fund()'s change, as createpsbt takes outputs, to fresh addresses."""
    return [{new_address(plugin): coins(units), 'asset': asset}
            for asset, units in change.items()]


# ------------------------------------------------- dual-funded (open_channel2)
def v2_fee(feerate_perkw, n_inputs, n_outputs, common):
    """Our share of a dual-funded funding transaction's fee (sat): our
    inputs' and outputs' weight (and, for the opener, the common fields and
    the channel's two outputs) at the funding feerate, doubled: core checks
    each side pays at least that, and Elements outputs weigh more than the
    estimate.  What's over goes to the fee output core adds."""
    weight = n_inputs * (4 * 41 + 110) + n_outputs * 4 * 80
    if common:
        weight += 4 * 12 + 2 * 4 * 80
    return max(500, -(-2 * weight * feerate_perkw // 1000))


def raw_tx(plugin, utxo):
    """The transaction (hex) that made a coin of our wallet."""
    ed = elements(plugin)
    if not utxo['height']:
        return ed.call('getrawtransaction', utxo['txid'])  # in the mempool
    return ed.call('getrawtransaction', utxo['txid'], False,
                   ed.call('getblockhash', utxo['height']))


def v2_contribution(plugin, asset, units, lbtc_units, fee_for):
    """Our inputs (and change) for a dual-funded funding transaction: `units`
    of `asset`, `lbtc_units` of L-BTC (an opener's fee reserve) and our share
    of the fee, as fund() takes it.  No fee output: core puts one (the same
    on both sides).  Returns the PSET and the one to release() our coins with."""
    ed = elements(plugin)
    utxos, change, _, held = fund_reserved(plugin, asset, units, lbtc_units, fee_for)
    try:
        psbt = ed.call('createpsbt', outpoints(utxos), change_outputs(plugin, change))
        prev = {u['txid']: raw_tx(plugin, u) for u in utxos}
        return add_prev_txs(ed.call('utxoupdatepsbt', psbt), prev.get), held
    except Exception:
        release(plugin, held)
        raise


def sign_v2(plugin, psbt, held):
    """core's funding PSET with our inputs signed: those we reserved for it
    (held), not just any coin of ours the peer may have added."""
    ours = Pset(held).prevouts()
    return plugin.rpc.signpsbt(psbt, signonly=[n for n, prevout in enumerate(Pset(psbt).prevouts())
                                               if prevout in ours])['signed_psbt']


def open_v2(plugin, id, amount, asset, fee_reserve, close_to):
    """assetchan-open with dual_fund: open_channel2, the peer may add to it
    (private, as every asset channel)."""
    perkw = plugin.rpc.feerates('perkw')['perkw']['opening']
    psbt, held = v2_contribution(plugin, asset, amount, fee_reserve,
                                 lambda n_in, n_out: v2_fee(perkw, n_in, n_out, True))
    cid = None
    try:
        params = {'id': id, 'amount': amount, 'initialpsbt': psbt,
                  'announce': False, 'funding_feerate': '{}perkw'.format(perkw),
                  'asset': asset, 'fee_reserve': fee_reserve}
        if close_to:
            params['close_to'] = close_to
        res = plugin.rpc.call('openchannel_init', params)
        cid = res['channel_id']
        while not res['commitments_secured']:
            res = plugin.rpc.call('openchannel_update', {'channel_id': cid, 'psbt': res['psbt']})
        outnum = res['funding_outnum']
        signed = sign_v2(plugin, res['psbt'], held)
    except Exception:
        if cid:
            try:
                plugin.rpc.call('openchannel_abort', {'channel_id': cid})
            except RpcError as e:
                plugin.log('openchannel_abort: {}'.format(e), level='warn')
        release(plugin, held)
        raise
    # Once we hand over our signatures, the open is out of our hands: if
    # this fails (say the peer disconnects), dualopend still completes it on
    # reconnecting, so no abort (and our inputs stay reserved until spent).
    done = plugin.rpc.call('openchannel_signed', {'channel_id': cid, 'signed_psbt': signed})
    plugin.log('opened dual-funded channel {} to {}: {} units of {} + {} sat fee reserve,'
               ' funding {}:{}'.format(cid, id, amount, asset, fee_reserve, done['txid'], outnum))
    return {'txid': done['txid'], 'channel_id': cid, 'outnum': outnum,
            'asset': asset, 'fee_reserve': fee_reserve}


@plugin.async_method('assetchan-open')
def assetchan_open(plugin, request, id, amount, asset, fee_reserve=None, announce=False,
                   close_to=None, dual_fund=False):
    """Open a channel to (connected) peer {id} holding {amount} units of
    {asset}, funded by our wallet, with {fee_reserve} sat of L-BTC next to it
    for on-chain fees (default assetchan-default-fee-reserve).  Our side
    closes to {close_to} (default: an address of our wallet).
    Asset channels are private: gossip can't say which asset a channel is
    in, so {announce} must stay false.  With {dual_fund}, open it with
    open_channel2 (both nodes need experimental-dual-fund), where the peer
    may add some of the asset."""
    in_background(request, open_channel, plugin, id, amount, asset, fee_reserve, announce,
                  close_to, dual_fund)


def open_channel(plugin, id, amount, asset, fee_reserve, announce, close_to, dual_fund=False):
    check_asset(asset)
    if announce:
        raise RpcException('asset channels are private (announce=false): gossip'
                           " can't say which asset a channel is in")
    amount = int(amount)
    if fee_reserve is None:
        fee_reserve = plugin.get_option('assetchan-default-fee-reserve')
    fee_reserve = int(fee_reserve)
    if dual_fund:
        return open_v2(plugin, id, amount, asset, fee_reserve, close_to)
    ed = elements(plugin)

    params = {'id': id, 'amount': amount, 'announce': False,
              'asset': asset, 'fee_reserve': fee_reserve}
    if close_to:
        params['close_to'] = close_to
    start = plugin.rpc.call('fundchannel_start', params)
    script = start['scriptpubkey']
    held = None
    try:
        addr = script_address(ed, script) or start['funding_address']
        # The funding transaction, explicit throughout: the asset to the
        # channel at output 0, the L-BTC fee reserve to it at output 1, then
        # the change and the fee.
        utxos, change, fee, held = fund_reserved(
            plugin, asset, amount, fee_reserve,
            lambda n_in, n_out: funding_fee(ed, n_in, n_out + 3))
        psbt = ed.call('createpsbt', outpoints(utxos),
                       [{addr: coins(amount), 'asset': asset}, {addr: coins(fee_reserve)}]
                       + change_outputs(plugin, change) + [{'fee': coins(fee)}])
        psbt = ed.call('utxoupdatepsbt', psbt)
        # Core leaves it to us to check what it pays the channel.
        outnum = funding_outnum(ed.call('decodepsbt', psbt)['outputs'], script, asset, amount,
                                lbtc_asset(plugin), fee_reserve)
        done = plugin.rpc.fundchannel_complete(id, psbt, withhold=False)
        # We sign it only now that the peer has signed our way out of it.
        signed = plugin.rpc.signpsbt(psbt)['signed_psbt']
        txid = plugin.rpc.sendpsbt(signed)['txid']
    except Exception:
        cancel_funding(plugin, id)
        release(plugin, held)
        raise
    plugin.log('opened channel {} to {}: {} units of {} + {} sat fee reserve, funding {}:{}'
               .format(done['channel_id'], id, amount, asset, fee_reserve, txid, outnum))
    return {'txid': txid, 'channel_id': done['channel_id'], 'outnum': outnum,
            'asset': asset, 'fee_reserve': fee_reserve}


@plugin.method('assetchan-close')
def assetchan_close(plugin, id, destination=None):
    """Mutually close channel {id} (a channel id, short channel id or peer
    id).  Our asset goes to {destination}: by default the close_to address
    set at open, else an address of our wallet."""
    return plugin.rpc.close(id, destination=destination)


@plugin.method('assetchan-list')
def assetchan_list(plugin, asset=None):
    """Our asset channels (those in {asset}, if given)."""
    return {'channels': [channel_summary(c) for c in our_channels(plugin)
                         if 'asset' in c and asset in (None, c['asset'])]}


@plugin.method('assetchan-funds')
def assetchan_funds(plugin, channels=True):
    """What our wallet can spend (`elements`: by asset id, L-BTC as
    `bitcoin`) and, unless {channels} is false, what our channels hold, in
    base units."""
    held = {'bitcoin': 0}
    for u in wallet_utxos(plugin):
        name = 'bitcoin' if u['asset'] == lbtc_asset(plugin) else u['asset']
        held[name] = held.get(name, 0) + u['units']
    res = {'elements': held}
    if channels:
        res['channels'] = [channel_summary(c) for c in our_channels(plugin)]
    return res


def cached_address(plugin, script):
    """The address of a scriptPubKey (hex), '' if it has none."""
    if script not in plugin.addresses:
        plugin.addresses[script] = script_address(elements(plugin), script) or ''
    return plugin.addresses[script]


def tx_time(plugin, txid, height):
    """When a transaction was mined, or got into the mempool."""
    ed = elements(plugin)
    if not height:
        try:
            return ed.call('getmempoolentry', txid)['time']
        except ElementsError:
            return int(time.time())
    blockhash = ed.call('getblockhash', height)
    if blockhash not in plugin.block_times:
        plugin.block_times[blockhash] = ed.call('getblockheader', blockhash)['time']
    return plugin.block_times[blockhash]


def payees(plugin, rawtx, ours, spent):
    """Who a transaction of ours paid assets to: its outputs in the assets it
    spent ({asset: units left after what came back to us}) that aren't ours."""
    outs = []
    left = dict(spent)
    hidden = []
    for n, o in enumerate(Tx.parse(rawtx).outputs):
        if n in ours or not o.script or o.script[0] == 0x6a:
            continue
        if o.asset[0] != 1 or o.value[0] != 1:
            hidden.append(o)
            continue
        asset, units = o.asset[1:][::-1].hex(), int.from_bytes(o.value[1:], 'big')
        if asset in left:
            left[asset] -= units
            outs.append({'asset': asset, 'amount': -units,
                         'address': cached_address(plugin, o.script.hex())})
    # A confidential output (we make at most one) got what's missing.
    for o in hidden[:1]:
        outs += [{'asset': asset, 'amount': -units, 'address': cached_address(plugin, o.script.hex())}
                 for asset, units in left.items() if units > 0]
    return outs


def wallet_history(plugin):
    """Our wallet's transactions that moved an issued asset, by txid, as
    assetchan-listtransactions shows them."""
    coins_ = {(o['txid'], o['output']): o
              for o in plugin.rpc.listfunds(spent=True).get('asset_outputs', [])}
    txs = {}
    for t in plugin.rpc.listtransactions()['transactions'] if coins_ else []:
        txid, height = t['hash'], t['blockheight']
        spent = [coins_[k] for k in ((i['txid'], i['index']) for i in t['inputs']) if k in coins_]
        got = [coins_[k] for k in ((txid, o['index']) for o in t['outputs']) if k in coins_]
        if not spent and not got:
            continue
        if not height and any(o['status'] == 'spent' for o in spent):
            continue  # another transaction spent them: this one never will
        net = {}
        for sign, side in ((-1, spent), (1, got)):
            for o in side:
                net[o['asset']] = net.get(o['asset'], 0) + sign * o['units']
        sent = {o['asset']: -net[o['asset']] for o in spent}
        outputs = payees(plugin, t['rawtx'], {o['output'] for o in got}, sent) if spent else []
        for o in got:
            if o['asset'] not in sent:
                outputs.append({'asset': o['asset'], 'amount': o['units'],
                                'address': o.get('address', '')})
            elif not sent[o['asset']]:     # to ourselves: both ways
                outputs += [{'asset': o['asset'], 'amount': sign * o['units'],
                             'address': o.get('address', '')} for sign in (-1, 1)]
        txs[txid] = {'blockheight': height, 'time': tx_time(plugin, txid, height), 'fee': 0,
                     'amounts': [{'asset': a, 'amount': v} for a, v in net.items() if v],
                     'outputs': outputs}
    return txs


def add_history(tx, old):
    """tx as our wallet and the elementsd wallet we used to have saw it: what
    left one for the other cancels out."""
    net = {}
    for a in tx['amounts'] + old['amounts']:
        net[a['asset']] = net.get(a['asset'], 0) + a['amount']
    return {'blockheight': max(tx['blockheight'], old['blockheight']), 'time': tx['time'],
            'fee': tx['fee'] + old['fee'],
            'amounts': [{'asset': a, 'amount': v} for a, v in net.items() if v],
            'outputs': old['outputs'] + tx['outputs']}


@plugin.method('assetchan-listtransactions')
def assetchan_listtransactions(plugin, count=500):
    """Our wallet's last {count} transactions that moved an issued asset. Per
    tx: its net change per asset in signed base units; each payment in it
    (asset, signed amount, address - ours for a receive, the destination for a
    send); blockheight (0 = unconfirmed) and time.  Its L-BTC is lightningd's
    listtransactions' to tell, the fee too: `fee` is 0.  Transactions of the
    elementsd wallet we used to have are there as well, with their L-BTC
    ('lbtc') and the fee it paid (not included in the net change)."""
    txs = wallet_history(plugin)
    for txid, old in plugin.history.items():
        txs[txid] = add_history(txs[txid], old) if txid in txs else old
    # Oldest first, unconfirmed ones last.
    order = sorted(txs, key=lambda txid: (txs[txid]['blockheight'] or float('inf'), txs[txid]['time']))
    return {'transactions': [{'txid': txid, 'blockheight': t['blockheight'], 'time': t['time'],
                              'fee': t['fee'], 'amounts': t['amounts'], 'outputs': t['outputs']}
                             for txid, t in ((txid, txs[txid]) for txid in order[-int(count):])]}


@plugin.method('assetchan-listunspent')
def assetchan_listunspent(plugin):
    """Our wallet's coins in issued assets (listfunds' `outputs` are the
    L-BTC ones), reserved ones left out: each with its asset, amount in base
    units and confirmations (0 = still in the mempool)."""
    tip = elements(plugin).call('getblockcount')
    return {'utxos': [{'txid': u['txid'], 'vout': u['vout'], 'asset': u['asset'],
                       'amount': u['units'], 'address': u['address'],
                       'confirmations': max(1, tip - u['height'] + 1) if u['height'] else 0}
                      for u in wallet_utxos(plugin) if u['asset'] != lbtc_asset(plugin)]}


def asset_named(plugin, name):
    """The asset id for an asset id, 'lbtc' or a label of elementsd's (such as
    "bitcoin")."""
    if name == LBTC:
        return lbtc_asset(plugin)
    asset = elements(plugin).call('dumpassetlabels').get(name, name)
    check_asset(asset)
    return asset


@plugin.method('assetchan-send')
def assetchan_send(plugin, addr, asset, amount):
    """Send {amount} units of {asset} (an asset id, or a label of elementsd's
    such as "bitcoin") from our wallet to {addr}, which may be a confidential
    address.  The fee is L-BTC of the same wallet."""
    asset, amount = asset_named(plugin, asset), int(amount)
    if amount <= 0:
        raise RpcException('nothing to send: {} units'.format(amount))
    try:
        if asset == lbtc_asset(plugin):
            return {'txid': plugin.rpc.withdraw(addr, amount)['txid']}
        return {'txid': send_asset(plugin, addr, asset, amount)}
    except RpcError as e:
        # (without the command's whole input, as RpcError has it)
        raise RpcException(e.error.get('message', str(e.error)))


def send_asset(plugin, addr, asset, amount):
    dest = address_info(plugin, addr)
    key = dest.get('confidential_key')
    rate = feerate(elements(plugin), 6)
    # To a confidential address, one output to blind and one to balance it.
    utxos, change, fee, held = fund_reserved(
        plugin, asset, amount, 0,
        lambda n_in, n_out: tx_fee(rate, n_in, n_out + (2 if key else 1), 2 if key else 0))
    try:
        outputs = [TxOut.explicit(asset, amount, bytes.fromhex(dest['scriptPubKey']))]
        if key:
            outputs.append(balance_output(plugin))
        outputs += [TxOut.explicit(a, units, address_script(plugin, new_address(plugin)))
                    for a, units in change.items()]
        outputs.append(TxOut.explicit(lbtc_asset(plugin), fee, b''))
        tx, blinded = Tx(2, [TxIn(u['txid'], u['vout'], RBF_SEQUENCE) for u in utxos], outputs, 0), None
        if key:
            tx, blinded = blind(plugin, tx, utxos, {0: key, 1: key})
        signed = plugin.rpc.signpsbt(to_pset(plugin, tx, blinded))['signed_psbt']
        return plugin.rpc.sendpsbt(signed)['txid']
    except Exception:
        release(plugin, held)
        raise


@plugin.method('assetchan-listchannels')
def assetchan_listchannels(plugin, asset=None):
    """The gossiped channels with the asset each is in, only those in
    {asset} if given.  Asset channels are never announced, and core only
    takes announcements whose funding output is L-BTC, so every gossiped
    channel is an ordinary one ('lbtc')."""
    if asset is not None:
        check_asset_or_lbtc(asset)
    if asset not in (None, LBTC):
        return {'channels': []}
    return {'channels': [{'short_channel_id': c['short_channel_id'],
                          'direction': c['direction'], 'source': c['source'],
                          'destination': c['destination'],
                          'amount_msat': c['amount_msat'], 'asset': LBTC}
                         for c in plugin.rpc.listchannels()['channels']]}


@plugin.method('assetchan-newaddr')
def assetchan_newaddr(plugin):
    """A fresh (unconfidential) address of our wallet, for any asset."""
    return {'address': new_address(plugin)}


def asset_hints(plugin, asset):
    """Our channels in `asset` that can receive right now (those listincoming
    lists: peer connected, its channel_update received), as invoice route
    hints.  Explicit hints: core would otherwise pick channels in any asset,
    and none at all through a peer without public channels."""
    ours = set()
    for c in our_channels(plugin):
        if c.get('asset', LBTC) != asset or c.get('state') != 'CHANNELD_NORMAL':
            continue
        ours.update(scid for scid in (c.get('short_channel_id'),
                                      c.get('alias', {}).get('local'),
                                      c.get('alias', {}).get('remote')) if scid)
    hints = [i['short_channel_id'] for i in plugin.rpc.listincoming()['incoming']
             if i['short_channel_id'] in ours]
    if not hints:
        raise RpcException('No channel in {} can receive yet (peer offline, or its '
                           'channel_update not received)'.format(asset))
    return hints


@plugin.method('assetchan-invoice')
def assetchan_invoice(plugin, amount, asset, label, description, expiry=None):
    """An invoice for {amount} units of {asset} ('lbtc' for an ordinary
    one): it must be paid over a channel in that asset, and it hints at our
    channels in it."""
    check_asset_or_lbtc(asset)
    hints = asset_hints(plugin, asset)
    # The asset is noted before the invoice exists, so an invoice of ours
    # can never be paid while we'd take it for an L-BTC one (a failed
    # datastore write after the invoice would have left exactly that).
    preimage = os.urandom(32)
    payment_hash = hashlib.sha256(preimage).hexdigest()
    plugin.rpc.datastore(key=INVOICE_KEY + [payment_hash], string=asset,
                         mode='must-create')
    plugin.invoice_assets[payment_hash] = asset
    try:
        inv = plugin.rpc.invoice(int(amount) * 1000, label, description, expiry=expiry,
                                 preimage=preimage.hex(), exposeprivatechannels=hints)
    except Exception:
        plugin.invoice_assets.pop(payment_hash, None)
        plugin.rpc.deldatastore(key=INVOICE_KEY + [payment_hash])
        raise
    inv['asset'] = asset
    return inv


def asset_layer(plugin, asset, hinted=()):
    """The askrene layer `assetchan.<asset>`: every channel known to be in
    another asset disabled, so a payment in `asset` is only routed over
    channels in it.  Those are our channels in other assets (by scid and
    local alias) and, for an asset other than L-BTC, every gossiped
    channel: asset channels are never announced, so gossip is all L-BTC.
    The asset channels of other nodes that asset gossip told us about are
    added to it.  (The invoice's route hints, which askrene adds, stay
    usable.)  With `hinted` (the channels an invoice's route hints name),
    a layer of its own that leaves enabling those to xpay."""
    layer = 'assetchan.' + asset
    if hinted and asset != LBTC:
        layer += '.' + hashlib.sha256(' '.join(sorted(hinted)).encode()).hexdigest()[:16]
    with plugin.layers_lock:
        disabled = plugin.layers.get(layer)
        if disabled is None:
            layers = plugin.rpc.call('askrene-listlayers', {})['layers']
            if layer not in [lay['layer'] for lay in layers]:
                plugin.rpc.call('askrene-create-layer', {'layer': layer, 'persistent': False})
            disabled = plugin.layers[layer] = set()

        def disable(scid):
            if scid in disabled:
                return
            for direction in (0, 1):
                plugin.rpc.call('askrene-update-channel',
                                {'layer': layer, 'enabled': False,
                                 'short_channel_id_dir': '{}/{}'.format(scid, direction)})
            disabled.add(scid)

        ours = set()
        for c in our_channels(plugin):
            names = [n for n in (c.get('short_channel_id'), c.get('alias', {}).get('local'))
                     if n is not None]
            ours.update(names)
            if c.get('asset', LBTC) != asset:
                for scid in names:
                    disable(scid)
        if asset != LBTC:
            for c in plugin.rpc.listchannels()['channels']:
                if c['short_channel_id'] not in ours:
                    disable(c['short_channel_id'])
            apply_asset_gossip(plugin, layer, asset, hinted)
    return layer


@plugin.method('assetchan-layer')
def assetchan_layer(plugin, asset):
    """The askrene layer (brought up to date) that keeps a payment in
    {asset} ('lbtc' for an ordinary payment) on channels in that asset."""
    check_asset_or_lbtc(asset)
    return {'layer': asset_layer(plugin, asset), 'asset': asset}


@plugin.async_method('assetchan-pay')
def assetchan_pay(plugin, request, bolt11, asset, maxfee=None):
    """Pay {bolt11} in {asset} ('lbtc' for an ordinary payment): xpay, kept
    off every channel known to be in another asset; {maxfee} as xpay's."""
    check_asset_or_lbtc(asset)
    # bolt11 only: assetchan-invoice makes those, and a BOLT12 invoice's
    # blinded path could name our first channel itself (core refuses one
    # starting at us over an asset channel; this says why up front).
    if plugin.rpc.decode(bolt11).get('type') != 'bolt11 invoice':
        raise RpcException('assetchan-pay takes a bolt11 invoice')
    in_background(request, pay, plugin, bolt11, asset, maxfee)


def hinted_channels(plugin, bolt11):
    """The channels (scid/direction) the invoice's route hints name: xpay
    makes those itself, in its own layer for this payment."""
    inv = plugin.rpc.decode(bolt11)
    hinted = set()
    for route in inv.get('routes', []):
        for hop, to in zip(route, [h['pubkey'] for h in route[1:]] + [inv['payee']]):
            hinted.add('{}/{}'.format(hop['short_channel_id'], 0 if hop['pubkey'] < to else 1))
    return hinted


def pay(plugin, bolt11, asset, maxfee):
    layer = asset_layer(plugin, asset, hinted_channels(plugin, bolt11))
    params = {'invstring': bolt11, 'layers': [layer]}
    if maxfee is not None:
        params['maxfee'] = maxfee
    # listpays can't tell which asset a payment's msat are in: wallets read it here.
    plugin.rpc.datastore(key=PAY_KEY + [plugin.rpc.decode(bolt11)['payment_hash']],
                         string=asset, mode='create-or-replace')
    try:
        res = plugin.rpc.call('xpay', params)
    except RpcError as e:
        # xpay's own error, not pyln's dump of the call (invoice and all).
        if not isinstance(e.error, dict) or 'message' not in e.error:
            raise
        raise RpcException(e.error['message'], e.error.get('code', -32600))
    res['asset'] = asset
    return res


# ------------------------------------------------------------- asset gossip
# BOLT 7 gossip can't say which asset a channel is in, so asset channels are
# never announced and core knows none but our own.  The plugins tell each
# other instead, in a custom message: each node sends one record per asset
# channel it can forward into (direction: it -> its peer), every node passes
# on what it hears, and assetchan-pay adds the records to the asset's
# askrene layer.  Nothing here reaches core's gossip.
#
# A record names the channel as its source forwards by it: its local alias,
# which core takes in an onion for any channel, announced or not.  So one
# channel has two names, one per direction, and each is a one-way channel
# in the layer.  Records are not signed: a false one costs a payer a failed
# attempt (xpay then routes around it), never funds, as every forward is
# still checked asset by asset.  They do tell every asset-channel node that
# the channel exists, and its size.
GOSSIP_TYPE = 43217                     # odd: peers without the plugin ignore it
GOSSIP_EXPIRY = 900                     # a record not refreshed for this long is dropped
GOSSIP_MAX = 5000                       # records we keep
GOSSIP_FIELDS = ('capacity_msat', 'htlc_minimum_msat', 'htlc_maximum_msat', 'fee_base_msat',
                 'fee_proportional_millionths', 'cltv_expiry_delta')


def own_records(plugin):
    """A record for each asset channel of ours that can forward right now."""
    records = []
    for c in our_channels(plugin):
        scid = c.get('alias', {}).get('local') or c.get('short_channel_id')
        upd = c.get('updates', {}).get('local')
        if ('asset' not in c or c.get('state') != 'CHANNELD_NORMAL' or not c.get('peer_connected')
                or scid is None or upd is None):
            continue
        records.append({'scid': scid, 'source': plugin.node_id, 'destination': c['peer_id'],
                        'asset': c['asset'], 'ts': int(time.time()),
                        'capacity_msat': int(c['total_msat']),
                        'htlc_minimum_msat': int(upd['htlc_minimum_msat']),
                        'htlc_maximum_msat': int(upd['htlc_maximum_msat']),
                        'fee_base_msat': int(upd['fee_base_msat']),
                        'fee_proportional_millionths': int(upd['fee_proportional_millionths']),
                        'cltv_expiry_delta': int(upd['cltv_expiry_delta'])})
    return records


def checked_record(plugin, r):
    """A record from a peer, cleaned up; None if we have no use for it."""
    try:
        rec = {'scid': str(r['scid']), 'source': str(r['source']).lower(),
               'destination': str(r['destination']).lower(), 'asset': str(r['asset']),
               'ts': int(r['ts']), **{f: int(r[f]) for f in GOSSIP_FIELDS}}
        check_asset(rec['asset'])
        for node in (rec['source'], rec['destination']):
            if len(bytes.fromhex(node)) != 33:
                return None
        if len([int(x) for x in rec['scid'].split('x')]) != 3:
            return None
    except (KeyError, TypeError, ValueError, RpcException):
        return None
    now = time.time()
    if (rec['asset'] not in allowed_assets(plugin) or rec['source'] == rec['destination']
            or rec['source'] == plugin.node_id or min(rec[f] for f in GOSSIP_FIELDS) < 0
            or not now - GOSSIP_EXPIRY < rec['ts'] <= now + 600):
        return None
    return rec


def send_records(plugin, peers, records):
    for peer in peers:
        for r in records:
            msg = GOSSIP_TYPE.to_bytes(2, 'big') + json.dumps(r, separators=(',', ':')).encode()
            try:
                plugin.rpc.call('sendcustommsg', {'node_id': peer, 'msg': msg.hex()})
            except RpcError:
                break       # gone since listpeers: the next round reaches it


def connected_peers(plugin):
    return [p['id'] for p in plugin.rpc.listpeers()['peers'] if p.get('connected')]


def asset_gossip(plugin, peers=None):
    """Bring our own records up to date, forget the stale ones, and send
    all we know to `peers` (default: every connected peer)."""
    own = own_records(plugin)
    now = time.time()
    with plugin.known_lock:
        for key in [k for k, r in plugin.known.items()
                    if r['source'] == plugin.node_id or r['ts'] <= now - GOSSIP_EXPIRY]:
            del plugin.known[key]
        for r in own:
            plugin.known[(r['scid'], r['source'])] = r
        records = list(plugin.known.values())
    send_records(plugin, connected_peers(plugin) if peers is None else peers, records)


def asset_gossip_soon(plugin, peers=None):
    """asset_gossip in a thread of its own, in a moment (a peer that just
    connected, a channel that just opened: let core finish with it)."""
    def run():
        time.sleep(2)
        try:
            asset_gossip(plugin, peers)
        except Exception as e:
            plugin.log('asset gossip: {}'.format(e), 'debug')
    threading.Thread(target=run, daemon=True).start()


def asset_gossip_loop(plugin):
    """Every assetchan-gossip-interval seconds (a third of what a record
    lives, by default): refresh ours, send all we know."""
    while True:
        time.sleep(plugin.get_option('assetchan-gossip-interval'))
        try:
            asset_gossip(plugin)
        except Exception as e:
            plugin.log('asset gossip: {}'.format(e), 'debug')


@plugin.hook('custommsg')
def on_custommsg(plugin, peer_id, payload, **kwargs):
    """A peer's asset gossip record: keep it if it is news, and pass it on."""
    raw = bytes.fromhex(payload)
    if int.from_bytes(raw[:2], 'big') != GOSSIP_TYPE:
        return {'result': 'continue'}
    try:
        rec = checked_record(plugin, json.loads(raw[2:]))
    except ValueError:
        rec = None
    if rec is None:
        return {'result': 'continue'}
    key = (rec['scid'], rec['source'])
    with plugin.known_lock:
        old = plugin.known.get(key)
        news = (old is None and len(plugin.known) < GOSSIP_MAX) or (old is not None and rec['ts'] > old['ts'])
        if news:
            plugin.known[key] = rec
    if news:
        def relay():
            try:
                send_records(plugin, [p for p in connected_peers(plugin) if p != peer_id], [rec])
            except Exception as e:
                plugin.log('asset gossip: {}'.format(e), 'debug')
        threading.Thread(target=relay, daemon=True).start()
    return {'result': 'continue'}


@plugin.subscribe('connect')
def on_connect(plugin, **kwargs):
    """A peer is back: tell it what we know."""
    peer = kwargs.get('connect', kwargs).get('id')
    if peer and plugin.node_id:
        asset_gossip_soon(plugin, [peer])


@plugin.subscribe('channel_state_changed')
def on_channel_state_changed(plugin, channel_state_changed, **kwargs):
    """An asset channel of ours opened or closed: tell everyone."""
    if plugin.node_id and 'CHANNELD_NORMAL' in (channel_state_changed.get('old_state'),
                                                channel_state_changed.get('new_state')):
        asset_gossip_soon(plugin)


def apply_asset_gossip(plugin, layer, asset, hinted=()):
    """Make `layer` hold exactly the gossiped channels in `asset` (not ours:
    askrene knows those), each one-way, source to destination.  Called with
    layers_lock held.

    A channel made in a layer is disabled until some layer enables it, so
    we do.  Not those in `hinted`, though: xpay makes and enables them in
    its payment's layer, and disables them there when they fail; ours
    comes after it, and what we said would undo that (xpay would retry the
    same route until it timed out)."""
    now = time.time()
    with plugin.known_lock:
        want = {k: r for k, r in plugin.known.items()
                if r['asset'] == asset and r['ts'] > now - GOSSIP_EXPIRY
                and plugin.node_id not in (r['source'], r['destination'])}
    applied = plugin.applied.setdefault(layer, {})

    def scidd(r):
        return '{}/{}'.format(r['scid'], 0 if r['source'] < r['destination'] else 1)

    for key in [k for k in applied if k not in want]:
        gone = scidd(applied.pop(key))
        if gone not in hinted:
            plugin.rpc.call('askrene-update-channel',
                            {'layer': layer, 'short_channel_id_dir': gone, 'enabled': False})
    for key, r in want.items():
        told = {f: r[f] for f in ('scid', 'source', 'destination') + GOSSIP_FIELDS}
        if applied.get(key) == told:
            continue
        try:
            plugin.rpc.call('askrene-create-channel',
                            {'layer': layer, 'source': r['source'], 'destination': r['destination'],
                             'short_channel_id': r['scid'], 'capacity_msat': r['capacity_msat']})
        except RpcError:
            pass            # we made it before (and tell askrene what changed below)
        try:
            plugin.rpc.call('askrene-update-channel',
                            {'layer': layer, 'short_channel_id_dir': scidd(r),
                             **({} if scidd(r) in hinted else {'enabled': True}),
                             **{f: r[f] for f in GOSSIP_FIELDS if f != 'capacity_msat'}})
        except RpcError as e:
            # A record askrene won't take (a peer made it up): payments go on without it.
            plugin.log('asset gossip: ignoring {}: {}'.format(r['scid'], e), 'debug')
            continue
        applied[key] = told


@plugin.method('assetchan-listgossip')
def assetchan_listgossip(plugin, asset=None):
    """The asset channels we know of from asset gossip (ours included), only
    those in {asset} if given: one record per direction."""
    with plugin.known_lock:
        return {'channels': [r for r in plugin.known.values() if asset in (None, r['asset'])]}


# -------------------------------------------------------------------- hooks
# Every payment command that routes for itself, with its params in order
# (for positional calls).  Those taking askrene layers get ours; the others
# are rewritten (pay, keysend) or given exclusions (renepay).  A raw
# sendpay/sendonion names its own first hop, and is the caller's choice.
XPAY_PARAMS = ['invstring', 'amount_msat', 'maxfee', 'layers', 'retry_for', 'partial_msat',
               'maxdelay', 'payer_note', 'label', 'localinvreqid']
LAYERED = {
    'xpay': XPAY_PARAMS,
    'xpay-as-pay': XPAY_PARAMS,
    'sendamount': ['invstring', 'amount_msat', 'maxfee', 'layers', 'retry_for', 'maxdelay',
                   'payer_note', 'label'],
    'xkeysend': ['destination', 'amount_msat', 'label', 'maxfee', 'layers', 'retry_for',
                 'maxdelay', 'extratlvs'],
}
PAY_PARAMS = ['bolt11', 'amount_msat', 'label', 'riskfactor', 'maxfeepercent', 'retry_for',
              'maxdelay', 'exemptfee', 'localinvreqid', 'exclude', 'maxfee', 'description',
              'partial_msat']
KEYSEND_PARAMS = ['destination', 'amount_msat', 'label', 'maxfeepercent', 'retry_for', 'maxdelay',
                  'exemptfee', 'extratlvs', 'routehints', 'maxfee']
RENEPAY_PARAMS = ['invstring', 'amount_msat', 'maxfee', 'maxdelay', 'retry_for', 'description',
                  'label', 'exclude']
PARAMS = {**LAYERED, 'pay': PAY_PARAMS, 'keysend': KEYSEND_PARAMS, 'renepay': RENEPAY_PARAMS}
# pay's params as xpay-as-pay's (what xpay does when it takes pay over);
# riskfactor and description it ignores too.
PAY_AS_XPAY = {'bolt11': 'invstring', 'invstring': 'invstring', 'amount_msat': 'amount_msat',
               'label': 'label', 'retry_for': 'retry_for', 'maxdelay': 'maxdelay',
               'localinvreqid': 'localinvreqid', 'maxfee': 'maxfee', 'partial_msat': 'partial_msat'}
KEYSEND_AS_XKEYSEND = {k: k for k in ('destination', 'amount_msat', 'label', 'retry_for',
                                      'maxdelay', 'extratlvs', 'maxfee')}


def fee_as_maxfee(plugin, params, out, amount):
    """pay's and keysend's maxfeepercent/exemptfee (defaults 0.5% and
    5000 msat) as a maxfee, as xpay does when it takes pay over."""
    if 'maxfeepercent' in params or 'exemptfee' in params:
        if 'maxfee' in params:
            raise RpcException('maxfee and maxfeepercent/exemptfee: use one or the other')
        amount = int(Millisatoshi(amount))
        pct = float(params.get('maxfeepercent', 0.5))
        exempt = int(Millisatoshi(params.get('exemptfee', 5000)))
        out['maxfee'] = max(exempt, int(amount * pct / 100))
    return out


def pay_as_xpay(plugin, params):
    """pay's params as xpay-as-pay's."""
    if params.get('exclude'):
        raise RpcException("pay's exclude is not supported with asset channels: use xpay's layers")
    out = {PAY_AS_XPAY[k]: v for k, v in params.items() if k in PAY_AS_XPAY}
    amount = params.get('amount_msat')
    if amount is None and ('maxfeepercent' in params or 'exemptfee' in params):
        amount = plugin.rpc.decode(out['invstring'])['amount_msat']
    return fee_as_maxfee(plugin, params, out, amount)


def keysend_as_xkeysend(plugin, params):
    """keysend's params as xkeysend's (which takes layers)."""
    if params.get('routehints'):
        raise RpcException("keysend's routehints are not supported with asset channels: use xkeysend")
    out = {KEYSEND_AS_XKEYSEND[k]: v for k, v in params.items() if k in KEYSEND_AS_XKEYSEND}
    return fee_as_maxfee(plugin, params, out, params['amount_msat'])


def asset_exclusions(plugin):
    """Both directions of each of our asset channels (scid and local
    alias), as renepay's `exclude` takes them."""
    out = []
    for c in our_channels(plugin):
        if c.get('asset', LBTC) == LBTC:
            continue
        for scid in (c.get('short_channel_id'), c.get('alias', {}).get('local')):
            if scid is not None:
                out += ['{}/0'.format(scid), '{}/1'.format(scid)]
    return out


def named(params, names):
    """Positional params as named ones.  More than we know the names of
    (a newer version's, or a dev_ one) is refused: we can't tell what
    they do to the route."""
    if isinstance(params, dict):
        return dict(params)
    if len(params) > len(names):
        raise RpcException('{} positional parameters: pass them by name'.format(len(params)))
    return {n: v for n, v in zip(names, params) if v is not None}


# Before xpay, which takes `pay` (and `keysend`) over by replacing it with
# an xpay command that no other rpc_command hook sees: ours wins.
@plugin.hook('rpc_command', filters=list(PARAMS), before=['cln-xpay'])
def on_rpc_command(plugin, rpc_command, **kwargs):
    """A plain payment is an L-BTC payment: keep it off our asset channels,
    which would otherwise carry N units of their asset for an invoice of N
    sat, 1:1 (to a payee with an asset channel to us, say).  A command that
    names an assetchan layer (assetchan-pay, payassetinvoice) already says
    which asset it pays in, and is left alone.  `pay` and `keysend` become
    xpay's `xpay-as-pay` and `xkeysend` with the L-BTC layer (what xpay does
    with them anyway, but its own takeover would skip every later hook);
    renepay gets our asset channels excluded.  Anything we can't vouch for
    is refused: fail closed."""
    method = rpc_command.get('method')
    try:
        params = named(rpc_command.get('params') or {}, PARAMS[method])
        if method in LAYERED:
            layers = list(params.get('layers') or [])
            if any(lay.startswith('assetchan.') for lay in layers):
                return {'result': 'continue'}
            params['layers'] = layers + [asset_layer(plugin, LBTC)]
        elif method == 'pay':
            params = pay_as_xpay(plugin, params)
            params['layers'] = [asset_layer(plugin, LBTC)]
            rpc_command = {**rpc_command, 'method': 'xpay-as-pay'}
        elif method == 'keysend':
            params = keysend_as_xkeysend(plugin, params)
            params['layers'] = [asset_layer(plugin, LBTC)]
            rpc_command = {**rpc_command, 'method': 'xkeysend'}
        else:   # renepay
            params['exclude'] = list(params.get('exclude') or []) + asset_exclusions(plugin)
    except Exception as e:
        return {'return': {'error': {'code': -32600,
                                     'message': 'assetchan: cannot keep this payment off asset channels: '
                                                '{}'.format(e)}}}
    return {'replace': {**rpc_command, 'jsonrpc': '2.0', 'params': params}}


def offer_error(plugin, offer):
    """Why we refuse this asset-channel offer (an openchannel or openchannel2
    hook payload), or None."""
    if int(offer.get('channel_flags', 0)) & 1:
        return "asset channels are private: gossip can't say which asset a channel is in"
    asset = offer['asset']
    if asset not in allowed_assets(plugin):
        return 'asset {} is not one we take channels in'.format(asset)
    reserve = int(offer.get('fee_reserve_msat', 0)) // 1000
    lo = plugin.get_option('assetchan-min-fee-reserve')
    hi = plugin.get_option('assetchan-max-fee-reserve')
    if not lo <= reserve <= hi:
        return 'fee reserve {} sat not in {}..{}'.format(reserve, lo, hi)
    return None


def accept_offer(plugin, offer):
    """The hook result taking an asset-channel offer."""
    plugin.log('accepting a channel from {} in asset {} ({} sat fee reserve)'
               .format(offer['id'], offer['asset'], int(offer.get('fee_reserve_msat', 0)) // 1000))
    return {'result': 'continue'}


@plugin.hook('openchannel')
def on_openchannel(plugin, openchannel, **kwargs):
    """Take asset-channel offers in an allowed asset with a sane fee reserve;
    leave ordinary offers alone."""
    if openchannel.get('asset') is None:
        return {'result': 'continue'}
    err = offer_error(plugin, openchannel)
    if err:
        return {'result': 'reject', 'error_message': err}
    return accept_offer(plugin, openchannel)


def dual_fund_units(plugin, their_units):
    """How much of the asset we put into a channel they open with their_units:
    assetchan-dual-fund-match percent of it, at most assetchan-dual-fund-max."""
    units = their_units * plugin.get_option('assetchan-dual-fund-match') // 100
    cap = plugin.get_option('assetchan-dual-fund-max')
    return min(units, cap) if cap else units


@plugin.hook('openchannel2')
def on_openchannel2(plugin, openchannel2, **kwargs):
    """As openchannel, for open_channel2; and put some of the asset in from
    our wallet too, by policy (assetchan-dual-fund-match).  Ordinary offers
    are funder's business."""
    if openchannel2.get('asset') is None:
        return {'result': 'continue'}
    err = offer_error(plugin, openchannel2)
    if err:
        return {'result': 'reject', 'error_message': err}
    res = accept_offer(plugin, openchannel2)
    asset = openchannel2['asset']
    units = dual_fund_units(plugin, int(openchannel2['their_funding_msat']) // 1000)
    if not units:
        return res
    perkw = int(openchannel2['funding_feerate_per_kw'])
    try:
        psbt, held = v2_contribution(plugin, asset, units, 0,
                                     lambda n_in, n_out: v2_fee(perkw, n_in, n_out, False))
    except (RpcError, RpcException, PsetError) as e:
        plugin.log("can't put {} of {} into {}'s channel: {}"
                   .format(units, asset, openchannel2['id'], e), level='warn')
        return res
    plugin.v2_inputs[openchannel2['channel_id']] = held
    plugin.log('putting {} units of {} into the channel from {}'
               .format(units, asset, openchannel2['id']))
    res.update({'psbt': psbt, 'our_funding_msat': units * 1000})
    return res


@plugin.hook('openchannel2_sign')
def on_openchannel2_sign(plugin, openchannel2_sign, **kwargs):
    """Sign the inputs we put into a dual-funded asset channel."""
    psbt = openchannel2_sign['psbt']
    held = plugin.v2_inputs.pop(openchannel2_sign['channel_id'], None)
    if not held:
        return {'result': 'continue', 'psbt': psbt}
    return {'result': 'continue', 'psbt': sign_v2(plugin, psbt, held)}


@plugin.subscribe('channel_open_failed')
def on_channel_open_failed(plugin, channel_open_failed, **kwargs):
    """A dual-funded open we put inputs into failed: give them back."""
    release(plugin, plugin.v2_inputs.pop(channel_open_failed.get('channel_id'), None))


def forward_channel(channels, cid, asset, amount_msat):
    """Where to forward an HTLC that arrived in asset: core's choice (the
    channel cid), if it is in that asset; else the channel to the same peer
    in that asset, at the same fees, that can send the most; None if there
    is none."""
    chosen = next((c for c in channels if c.get('channel_id') == cid), None)
    if chosen is None or chosen.get('asset', LBTC) == asset:
        return cid
    fees = ('fee_base_msat', 'fee_proportional_millionths')
    same = [c for c in channels
            if c['peer_id'] == chosen['peer_id']
            and c.get('asset', LBTC) == asset
            and c['state'] == 'CHANNELD_NORMAL'
            and all(c.get(f) == chosen.get(f) for f in fees)
            and c.get('spendable_msat', 0) >= amount_msat]
    if not same:
        return None
    return max(same, key=lambda c: c['spendable_msat'])['channel_id']


# After keysend's hook, which makes the invoice a keysend payment pays: we
# then see that invoice (an ordinary one) like any other.
@plugin.hook('htlc_accepted', after=['keysend'])
def on_htlc_accepted(plugin, htlc, onion, forward_to=None, **kwargs):
    """A forward must leave in the asset it arrived in (amounts are in each
    channel's asset: another one would swap them 1:1).  At the final hop
    an HTLC paying an invoice of ours must arrive in the invoice's asset,
    that is by a channel in that asset.  (Should this raise, pyln fails
    the HTLC.)"""
    if 'short_channel_id' in onion or 'next_node_id' in onion:
        if forward_to is None:
            return {'result': 'continue'}  # core fails it: no such channel
        channels = our_channels(plugin)
        asset = channel_asset(plugin, htlc['short_channel_id'], channels)
        if asset is None:
            plugin.log('Refusing to forward {}: no channel {} of ours'
                       .format(htlc['payment_hash'], htlc['short_channel_id']), level='unusual')
            return {'result': 'fail', 'failure_message': '400a'}  # unknown_next_peer
        cid = forward_channel(channels, forward_to, asset, int(onion['forward_msat']))
        if cid == forward_to:
            return {'result': 'continue'}
        if cid is not None:
            return {'result': 'continue', 'forward_to': cid}
        plugin.log('Refusing to forward {} from {} to channel {}: not in {}'
                   .format(htlc['payment_hash'], htlc['short_channel_id'], forward_to, asset))
        return {'result': 'fail', 'failure_message': '400a'}  # unknown_next_peer
    want = plugin.invoice_assets.get(htlc['payment_hash'])
    if want is None:
        if not plugin.rpc.listinvoices(payment_hash=htlc['payment_hash'])['invoices']:
            # No invoice of ours: core fails it, unless another plugin
            # takes it (a swap provider's leg 1, say).
            return {'result': 'continue'}
        want = LBTC   # an ordinary invoice
    got = channel_asset(plugin, htlc['short_channel_id'])
    if got == want:
        return {'result': 'continue'}
    plugin.log('HTLC for {} arrived in {} but the invoice is in {}: failing it'
               .format(htlc['payment_hash'], got, want))
    # BOLT 4 temporary_channel_failure, without a channel_update: the
    # channel it came by can't carry this invoice, and payers route around
    # that channel (incorrect_or_unknown_payment_details would make them
    # give up on the invoice).
    return {'result': 'fail', 'failure_message': '10070000'}


@plugin.subscribe('block_added')
def on_block_added(plugin, **kwargs):
    plugin.new_block.set()


# --------------------------------------------- the elementsd wallet we had
# Our assets used to be in an elementsd wallet, assetchan-elements-wallet.
# With assetchan-migrate-wallet, a thread of its own moves what's in it to
# our wallet, and its history to the datastore.  Channels opened back then
# still close to it, so it looks again every block, until the wallet is empty
# and no channel needs it: then it unloads it (never deletes it).  It checks
# again after each restart, for what late payers sent there.

WALLET_NOT_FOUND = -18   # elementsd's error code
MOVE_INPUTS = 200        # coins moved at once: a transaction can't take any number


def old_wallet(plugin):
    """An elementsd client for the wallet we had, loaded; None if there is none."""
    name = plugin.get_option('assetchan-elements-wallet')
    if not name:
        return None
    ed = elements(plugin)
    if name not in ed.call('listwallets'):
        try:
            ed.call('loadwallet', name)
        except ElementsError as e:
            if e.elements_code == WALLET_NOT_FOUND:
                return None
            raise
        plugin.log("loaded elementsd wallet '{}', which used to hold our assets".format(name))
    return ElementsRpc(plugin.elements_url, name)


def old_transactions(plugin, old):
    """The elementsd wallet's transactions by txid, as
    assetchan-listtransactions shows them."""
    lbtc = lbtc_asset(plugin)
    txs = {}
    for e in old.call('listtransactions', '*', 100000, 0, False):
        if e.get('confirmations', 0) < 0:   # conflicted or abandoned
            continue
        t = txs.setdefault(e['txid'], {
            'blockheight': e.get('blockheight', 0) if e.get('confirmations', 0) > 0 else 0,
            'time': e.get('time', 0), 'amounts': {}, 'outputs': [], 'fee': 0})
        asset = LBTC if e.get('asset') == lbtc or e.get('assetlabel') == 'bitcoin' else e.get('asset', '')
        amount = base_units(e['amount'])
        t['amounts'][asset] = t['amounts'].get(asset, 0) + amount
        t['outputs'].append({'asset': asset, 'amount': amount, 'address': e.get('address', '')})
        if 'fee' in e:   # repeated on every send entry of the tx: count once
            t['fee'] = max(t['fee'], abs(base_units(e['fee'])))
    for t in txs.values():
        t['amounts'] = [{'asset': a, 'amount': v} for a, v in t['amounts'].items() if v]
    return txs


def note_history(plugin, txid, tx):
    if plugin.history.get(txid) != tx:
        plugin.rpc.datastore(key=HISTORY_KEY + [txid], string=json.dumps(tx), mode='create-or-replace')
        plugin.history[txid] = tx


def load_history(plugin):
    """What note_history() noted."""
    plugin.history = {e['key'][-1]: json.loads(e['string'])
                      for e in plugin.rpc.listdatastore(key=HISTORY_KEY)['datastore']
                      if len(e['key']) == len(HISTORY_KEY) + 1 and 'string' in e}


def move_coins(plugin, old, utxos):
    """Move these coins (listunspent's) of the elementsd wallet old to our
    wallet, in one transaction.  The fee is L-BTC of theirs if they have
    enough, else ours.  Returns its txid, None if they aren't worth it."""
    ed = elements(plugin)
    lbtc = lbtc_asset(plugin)
    utxos = [dict(u, units=base_units(u['amount'])) for u in utxos]
    moved = {}
    for u in utxos:
        moved[u['asset']] = moved.get(u['asset'], 0) + u['units']
    # Our wallet needs unblinded outputs, but blinded coins only balance
    # against a blinded output.
    key = None
    if any(u.get(b, ZERO_BLINDER) != ZERO_BLINDER
           for u in utxos for b in ('amountblinder', 'assetblinder')):
        key = old.call('getaddressinfo', old.call('getnewaddress'))['confidential_key']
    rate = feerate(ed, 6)

    def fee_for(n_in, n_out):
        return tx_fee(rate, len(utxos) + n_in, len(moved) + n_out + 1, 1 if key else 0)

    theirs, ours, held = moved.pop(lbtc, 0), [], None
    fee = fee_for(0, 0)
    if theirs < fee:
        if not moved:
            return None
        ours, change, fee, held = fund_reserved(plugin, None, 0, 0, fee_for)
        change = theirs + change.get(lbtc, 0)
    else:
        change = theirs - fee
    if change < DUST:
        if not moved:
            return None
        fee, change = fee + change, 0
    try:
        outputs = [balance_output(plugin)] if key else []
        outputs += [TxOut.explicit(a, units, address_script(plugin, new_address(plugin)))
                    for a, units in list(moved.items()) + ([(lbtc, change)] if change else [])]
        outputs.append(TxOut.explicit(lbtc, fee, b''))
        spend = utxos + ours
        tx, blinded = Tx(2, [TxIn(u['txid'], u['vout'], RBF_SEQUENCE) for u in spend], outputs, 0), None
        if key:
            tx, blinded = blind(plugin, tx, spend, {0: key})
            if tx.outputs[0].value[0] == 1:
                # Not blinded: the coins are all that one transaction blinded
                # (the change of a send, say), so they balance without it.
                tx.outputs[0], blinded = blinded[0][1], None
        tx = Tx.parse(old.call('signrawtransactionwithwallet', tx.hex())['hex'])
        if ours:
            sign_inputs(plugin, tx, list(range(len(utxos), len(spend))), blinded)
        txid = ed.call('sendrawtransaction', tx.hex())
    except Exception:
        release(plugin, held)
        raise
    # As the elementsd wallet has it, but for the fee: if it's ours,
    # lightningd's listtransactions has it.
    gone = {**moved, **({LBTC: theirs - (0 if ours else fee)} if theirs else {})}
    note_history(plugin, txid, {
        'blockheight': 0, 'time': int(time.time()), 'fee': 0 if ours else fee, 'moved': True,
        'amounts': [{'asset': a, 'amount': -units} for a, units in gone.items()],
        'outputs': [{'asset': a, 'amount': -units, 'address': ''} for a, units in gone.items()]})
    plugin.log('moved {} from the elementsd wallet we had to ours: {} paying {} sat{}'.format(
        ', '.join('{} of {}'.format(units, a) for a, units in gone.items()), txid, fee,
        ' of ours' if ours else ''))
    return txid


def migrate_step(plugin):
    """Move what we can now; True once there is nothing left to do."""
    old = old_wallet(plugin)
    if old is None:
        return True
    pending = False
    for txid, tx in old_transactions(plugin, old).items():
        pending = pending or not tx['blockheight']
        if not plugin.history.get(txid, {}).get('moved'):
            note_history(plugin, txid, tx)
    # Its largest L-BTC coin (for the fee) first, then the assets.
    utxos = sorted(old.call('listunspent', 1), key=lambda u: -u['amount'])
    lbtc = [u for u in utxos if u['asset'] == lbtc_asset(plugin)]
    utxos = lbtc[:1] + [u for u in utxos if u not in lbtc] + lbtc[1:]
    if utxos and move_coins(plugin, old, utxos[:MOVE_INPUTS]):
        return False
    if pending or old.call('listlockunspent'):
        return False
    for c in our_channels(plugin):
        if 'close_to_addr' in c and old.call('getaddressinfo', c['close_to_addr']).get('ismine'):
            return False
    elements(plugin).call('unloadwallet', plugin.get_option('assetchan-elements-wallet'), False)
    plugin.log('the elementsd wallet we had is empty and no channel needs it: unloaded it')
    return True


def migrate(plugin):
    """migrate_step() at each new block, until it's done."""
    trouble = None
    while True:
        plugin.new_block.wait()
        plugin.new_block.clear()
        try:
            if migrate_step(plugin):
                return
            trouble = None
        except Exception as e:
            # (not at every block: it may be a while before there is L-BTC)
            if str(e) != trouble:
                trouble = str(e)
                plugin.log('moving the elementsd wallet we had to ours: {} (retrying every block)'
                           .format(e), level='warn')


@plugin.method('assetchan-migrate')
def assetchan_migrate(plugin, asset, amount):
    """Move {amount} units of {asset} (an asset id, or 'lbtc') from the
    elementsd wallet assetchan-elements-wallet, which pays the fee, to ours."""
    asset, amount = asset_named(plugin, asset), int(amount)
    old = old_wallet(plugin)
    if old is None:
        raise RpcException('there is no elementsd wallet to move it from'
                           ' (assetchan-elements-wallet)')
    # sendtoaddress address amount comment comment_to subtractfeefromamount
    #               replaceable conf_target estimate_mode avoid_reuse assetlabel
    return {'txid': old.call('sendtoaddress', new_address(plugin), coins(amount), '', '',
                             False, False, None, None, None, asset)}


# ------------------------------------------------------------ notifications
@plugin.subscribe('invoice_payment')
def on_invoice_payment(plugin, invoice_payment, **kwargs):
    """A paid invoice no longer needs policing by htlc_accepted.  Its
    datastore note stays: wallets read it (listdatastore assetchan/invoice)
    to tell which asset a paid invoice was in."""
    payment_hash = hashlib.sha256(bytes.fromhex(invoice_payment['preimage'])).hexdigest()
    plugin.invoice_assets.pop(payment_hash, None)


def is_important(plugin):
    """Were we started with important-plugin=?  Then lightningd stops if we
    die: it never runs asset channels without us (core's guard only checks
    our feature bit, which outlives us)."""
    opt = plugin.rpc.listconfigs('important-plugin')['configs'].get('important-plugin', {})
    paths = opt.get('values_str', [])
    if 'value_str' in opt:
        paths = paths + [opt['value_str']]
    me = os.path.realpath(sys.argv[0])
    return any(os.path.realpath(p) == me for p in paths)


@plugin.init()
def init(options, configuration, plugin, **kwargs):
    if not configuration['network'].startswith('liquid'):
        return {'disable': 'asset channels only exist on Liquid'}
    # Disabled, we offer no feature bit, and core starts no asset channel.
    if not is_important(plugin):
        return {'disable': 'must run as important-plugin= (asset channels are'
                           ' unsafe if it stops: unchecked offers and payments)'}
    if not allowed_assets(plugin):
        return {'disable': 'no assetchan-asset configured'}
    try:
        for a in allowed_assets(plugin):
            check_asset(a)
    except RpcException as e:
        return {'disable': 'assetchan-asset: {}'.format(e)}
    load_invoice_assets(plugin)
    load_history(plugin)
    # (lightningd leaves a flag that isn't set out of options)
    if plugin.get_option('assetchan-migrate-wallet'):
        if not plugin.get_option('assetchan-elements-wallet'):
            return {'disable': 'assetchan-migrate-wallet needs assetchan-elements-wallet'}
        threading.Thread(target=migrate, args=(plugin,), daemon=True).start()
    plugin.node_id = plugin.rpc.getinfo()['id']
    threading.Thread(target=asset_gossip_loop, args=(plugin,), daemon=True).start()
    plugin.log('fee reserve {}..{} sat (default {})'.format(
        options['assetchan-min-fee-reserve'], options['assetchan-max-fee-reserve'],
        options['assetchan-default-fee-reserve']))


plugin.add_option('assetchan-asset', None,
                  'Liquid asset id we open and accept asset channels in',
                  multi=True)
plugin.add_option('assetchan-min-fee-reserve', 1000,
                  'Smallest L-BTC fee reserve (sat) we accept an asset channel with',
                  opt_type='int')
plugin.add_option('assetchan-max-fee-reserve', 10000,
                  'Largest L-BTC fee reserve (sat) we accept an asset channel with',
                  opt_type='int')
plugin.add_option('assetchan-default-fee-reserve', 2000,
                  'L-BTC fee reserve (sat) assetchan-open puts up by default',
                  opt_type='int')
plugin.add_option('assetchan-dual-fund-match', 0,
                  'Percent of what the opener puts into a dual-funded asset channel that we'
                  ' put in too, from our wallet (0: nothing)', opt_type='int')
plugin.add_option('assetchan-dual-fund-max', 0,
                  'Most units we put into one dual-funded asset channel (0: no limit)',
                  opt_type='int')
plugin.add_option('assetchan-gossip-interval', 300,
                  'Seconds between two rounds of asset gossip (our asset channels, and those'
                  ' we heard of, sent to every peer); a channel is forgotten after 900',
                  opt_type='int')
plugin.add_option('assetchan-elements-rpc', None,
                  "elementsd's JSON-RPC as http://user:password@host:port"
                  ' (default: the bitcoin-rpcuser/-rpcpassword/-rpcconnect/-rpcport settings)')
plugin.add_option('assetchan-elements-wallet', '',
                  'The elementsd wallet that held our assets before our own wallet did,'
                  ' if there was one: assetchan-migrate moves assets out of it')
plugin.add_flag_option('assetchan-migrate-wallet',
                       'Move everything in assetchan-elements-wallet to our wallet, and unload it'
                       " once no channel closes to it any more.  Only if it was this node's alone!")
plugin.run()
