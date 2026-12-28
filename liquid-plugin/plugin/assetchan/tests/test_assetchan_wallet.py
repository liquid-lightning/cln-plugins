"""contrib/assetchan's on-chain side: sending assets from lightningd's wallet
and paying for it, what its commands show of the wallet, and moving
out of the elementsd wallet that used to hold a node's assets.
(tests/test_asset_wallet.py has lightningd's half.)

    TEST_NETWORK=liquid-regtest pytest tests/test_assetchan_wallet.py
"""
from fixtures import *  # noqa: F401,F403
from concurrent.futures import ThreadPoolExecutor
from pyln.client import RpcError
from test_assetchan import (CHANNEL_UNITS, FEE_RESERVE, WALLET_SATS, channel, coins, fund_wallets,
                            issue_asset, node_opts, units, wallet_sats, wallet_units)
from utils import only_one, sync_blockheight, wait_for, TEST_NETWORK
from elements import ElementsRpc   # (test_assetchan put the plugin's directory on the path)

import pytest

pytestmark = pytest.mark.skipif(TEST_NETWORK != 'liquid-regtest', reason='Liquid only')

UNITS = 10 * CHANNEL_UNITS   # what fund_wallets() gives


def send(node, addr, asset, amount):
    return node.rpc.call('assetchan-send', {'addr': addr, 'asset': asset, 'amount': amount})['txid']


def mine(bitcoind, nodes, *txids):
    bitcoind.generate_block(1, wait_for_mempool=list(txids) or 0)
    sync_blockheight(bitcoind, nodes)


def nothing_reserved(node):
    funds = node.rpc.listfunds()
    return not any(o['reserved'] for o in funds['outputs'] + funds['asset_outputs'])


def balances(node):
    return node.rpc.call('assetchan-funds', {'channels': False})['elements']


def history(node):
    """assetchan-listtransactions by txid."""
    return {t['txid']: t for t in node.rpc.call('assetchan-listtransactions', {})['transactions']}


def received(bitcoind, addr, asset):
    """Units of asset elementsd's wallet got at addr."""
    return sum(units(u['amount']) for u in bitcoind.rpc.listunspent(0, 999999, [addr])
               if u['asset'] == asset)


def app_fee(node, txid):
    """The fee as the app shows it: lightningd's (its L-BTC side of the
    transaction, if it spent any), plus assetchan-listtransactions'."""
    ours = {(o['txid'], o['output']) for o in node.rpc.listfunds(spent=True)['outputs']}
    tx = only_one([t for t in node.rpc.listtransactions()['transactions'] if t['hash'] == txid])
    paid = 0
    if any((i['txid'], i['index']) in ours for i in tx['inputs']):
        paid = sum(int(o['amount_msat']) for o in tx['outputs'] if o['scriptPubKey'] == '') // 1000
    return paid + history(node).get(txid, {'fee': 0})['fee']


def test_send(node_factory, bitcoind):
    """Sends of an asset: with change, to a confidential address, all of it.
    L-BTC only pays the fees, and the commands' results are as they were with
    an elementsd wallet, each fee and coin showing once."""
    asset, other = issue_asset(bitcoind), issue_asset(bitcoind)
    l1 = node_factory.get_node(options=node_opts(bitcoind, asset))
    fund_wallets(bitcoind, [l1], asset)
    fund_wallets(bitcoind, [l1], other, amount=500, lbtc_coins=0)
    sats = 4 * WALLET_SATS
    assert balances(l1) == {'bitcoin': sats, asset: UNITS, other: 500}

    first = only_one([t for t in history(l1).values() if t['amounts'][0]['asset'] == asset])
    coin = only_one([o for o in l1.rpc.listfunds()['asset_outputs'] if o['asset'] == asset])
    assert first == {'txid': coin['txid'], 'blockheight': coin['blockheight'],
                     'time': bitcoind.rpc.getblockheader(
                         bitcoind.rpc.getblockhash(coin['blockheight']))['time'],
                     'fee': 0, 'amounts': [{'asset': asset, 'amount': UNITS}],
                     'outputs': [{'asset': asset, 'amount': UNITS, 'address': coin['address']}]}
    utxos = l1.rpc.call('assetchan-listunspent', {})['utxos']
    assert {'txid': coin['txid'], 'vout': coin['output'], 'asset': asset, 'amount': UNITS,
            'address': coin['address'], 'confirmations': 2} in utxos
    # The L-BTC coins are listfunds' to list.
    assert sorted(u['asset'] for u in utxos) == sorted([asset, other])

    # With change.  Our balance is right at once, the coins in flight aside.
    dest = bitcoind.rpc.getaddressinfo(bitcoind.rpc.getnewaddress())['unconfidential']
    txid = send(l1, dest, asset, 1000)
    tx = bitcoind.rpc.getrawtransaction(txid, True)
    lbtc = bitcoind.rpc.dumpassetlabels()['bitcoin']
    fee = units(tx['fee'][lbtc])
    # (0.1 sat/vB is the floor.)
    assert tx['vsize'] / 10 <= fee <= tx['vsize'] / 10 * 1.3
    assert balances(l1) == {'bitcoin': sats - fee, asset: UNITS - 1000, other: 500}
    sent = history(l1)[txid]
    assert (sent['blockheight'], sent['fee']) == (0, 0)
    assert sent['amounts'] == [{'asset': asset, 'amount': -1000}]
    assert sent['outputs'] == [{'asset': asset, 'amount': -1000, 'address': dest}]
    assert app_fee(l1, txid) == fee
    sats -= fee
    mine(bitcoind, [l1], txid)
    assert history(l1)[txid]['blockheight'] == bitcoind.rpc.getblockcount()
    assert received(bitcoind, dest, asset) == 1000

    # To a confidential address: nobody else sees how much of what.
    key = bitcoind.rpc.getaddressinfo(bitcoind.rpc.getnewaddress())['confidential_key']
    plain = bitcoind.rpc.getaddressinfo(bitcoind.rpc.getnewaddress())
    dest = plain['confidential'] if plain.get('confidential_key') else \
        bitcoind.rpc.createblindedaddress(plain['unconfidential'], key)
    txid = send(l1, dest, asset, 2000)
    tx = bitcoind.rpc.getrawtransaction(txid, True)
    out = only_one([v for v in tx['vout'] if v['scriptPubKey']['hex'] == plain['scriptPubKey']])
    assert 'value' not in out and 'asset' not in out
    fee = units(tx['fee'][lbtc])
    assert tx['vsize'] / 10 <= fee <= tx['vsize'] / 10 * 1.3
    mine(bitcoind, [l1], txid)
    assert only_one([units(u['amount']) for u in bitcoind.rpc.listunspent(0)
                     if u['txid'] == txid and u['asset'] == asset]) == 2000
    assert history(l1)[txid]['amounts'] == [{'asset': asset, 'amount': -2000}]
    assert only_one(history(l1)[txid]['outputs'])['amount'] == -2000
    sats -= fee
    assert balances(l1) == {'bitcoin': sats, asset: UNITS - 3000, other: 500}

    # To ourselves: only the fee is gone.
    dest = l1.rpc.call('assetchan-newaddr', {})['address']
    txid = send(l1, dest, asset, 10)
    sats -= app_fee(l1, txid)
    mine(bitcoind, [l1], txid)
    assert history(l1)[txid]['amounts'] == []
    assert balances(l1) == {'bitcoin': sats, asset: UNITS - 3000, other: 500}

    # All of it, from two coins: no change, and only that asset.
    txid = send(l1, bitcoind.getnewaddress(), asset, UNITS - 3000)
    sats -= app_fee(l1, txid)
    assert balances(l1) == {'bitcoin': sats, other: 500}
    mine(bitcoind, [l1], txid)
    assert wallet_units(l1, asset) == 0
    assert (wallet_sats(l1), wallet_units(l1, other)) == (sats, 500)
    assert history(l1)[txid]['blockheight'] == bitcoind.rpc.getblockcount()
    # Oldest first.
    heights = [t['blockheight'] for t in l1.rpc.call('assetchan-listtransactions', {})['transactions']]
    assert heights == sorted(heights)

    # L-BTC, as elementsd labels it: an ordinary withdrawal.
    txid = send(l1, bitcoind.getnewaddress(), 'bitcoin', 3000)
    mine(bitcoind, [l1], txid)
    sats -= 3000 + app_fee(l1, txid)
    assert wallet_sats(l1) == sats
    # lightningd's accounts agree: assets never touched its L-BTC.
    wallet = only_one([a for a in l1.rpc.call('bkpr-listbalances', {})['accounts']
                       if a['account'] == 'wallet'])
    assert only_one(wallet['balances'])['balance_msat'] == sats * 1000
    assert not l1.daemon.is_in_log(r'\*\*BROKEN\*\*')


def test_send_failures(node_factory, bitcoind):
    """What can't be sent says why, and leaves no coin reserved."""
    asset, other = issue_asset(bitcoind), issue_asset(bitcoind)
    l1 = node_factory.get_node(options=node_opts(bitcoind, asset))
    dest = bitcoind.getnewaddress()
    with pytest.raises(RpcError, match='not enough of asset {} on chain'.format(asset)):
        send(l1, dest, asset, 1)
    fund_wallets(bitcoind, [l1], asset, lbtc_coins=0)

    # No L-BTC at all, then all of it reserved, then too little.
    with pytest.raises(RpcError, match=r'not enough L-BTC on chain for the fee: .* 0 are free'):
        send(l1, dest, asset, 1)
    assert nothing_reserved(l1)
    fund_wallets(bitcoind, [l1], asset, amount=0, lbtc_coins=1)
    psbt = l1.rpc.fundpsbt('all', '253perkw', 0)['psbt']
    with pytest.raises(RpcError, match=r'not enough L-BTC on chain for the fee: .* 0 are free'):
        send(l1, dest, asset, 1)
    l1.rpc.unreserveinputs(psbt)
    assert nothing_reserved(l1)

    for addr, a, amount, err in ((dest, asset, UNITS + 1, 'not enough of asset'),
                                 (dest, other, 1, 'not enough of asset {}'.format(other)),
                                 (dest, asset, 0, 'nothing to send'),
                                 (dest, asset, -5, 'nothing to send'),
                                 ('nonsense', asset, 1, "'nonsense' is not an address"),
                                 (dest, 'nonsense', 1, "'nonsense' is not an asset id")):
        with pytest.raises(RpcError, match=err):
            send(l1, addr, a, amount)
    assert nothing_reserved(l1)

    # elementsd won't take it: the coins are free again, and it can be retried.
    def refuse(r):
        return {'id': r['id'], 'result': None, 'error': {'code': -26, 'message': 'no thanks'}}
    l1.daemon.rpcproxy.mock_rpc('sendrawtransaction', refuse)
    with pytest.raises(RpcError, match='Error broadcasting transaction') as err:
        send(l1, dest, asset, 1000)
    assert 'signed_psbt' not in str(err.value.error['message'])
    assert nothing_reserved(l1)
    l1.daemon.rpcproxy.mock_rpc('sendrawtransaction', None)
    mine(bitcoind, [l1], send(l1, dest, asset, 1000))
    assert wallet_units(l1, asset) == UNITS - 1000
    # The one coin of L-BTC is change of a transaction in the mempool: that will do.
    ids = [send(l1, dest, asset, 1000), send(l1, dest, asset, 1000)]
    mine(bitcoind, [l1], *ids)
    assert wallet_units(l1, asset) == UNITS - 3000
    assert not l1.daemon.is_in_log(r'\*\*BROKEN\*\*')


def test_killed_before_broadcast(node_factory, bitcoind):
    """The node dies with a send signed but not broadcast: nothing is lost, and
    the coins are free again once their reservation runs out."""
    asset = issue_asset(bitcoind)
    l1 = node_factory.get_node(options=node_opts(bitcoind, asset), may_fail=True, may_reconnect=True)
    fund_wallets(bitcoind, [l1], asset, lbtc_coins=1)
    dest = bitcoind.getnewaddress()

    def die(r):
        l1.daemon.proc.kill()
        return {'id': r['id'], 'result': None, 'error': {'code': -26, 'message': 'too late'}}
    l1.daemon.rpcproxy.mock_rpc('sendrawtransaction', die)
    with pytest.raises((RpcError, ValueError, OSError)):
        send(l1, dest, asset, 1000)
    l1.daemon.proc.wait()
    l1.daemon.rpcproxy.mock_rpc('sendrawtransaction', None)
    l1.start()
    funds = l1.rpc.listfunds()
    assert (wallet_units(l1, asset), wallet_sats(l1)) == (UNITS, WALLET_SATS)
    assert history(l1).keys() == {o['txid'] for o in funds['asset_outputs']}
    until = max(o['reserved_to_block'] for o in funds['outputs'] + funds['asset_outputs'])
    # (reserveinputs' 72 blocks, and sendpsbt's on top)
    assert until <= bitcoind.rpc.getblockcount() + 144
    bitcoind.generate_block(until - bitcoind.rpc.getblockcount() + 1)
    sync_blockheight(bitcoind, [l1])
    assert received(bitcoind, dest, asset) == 0
    mine(bitcoind, [l1], send(l1, dest, asset, 1000))
    assert received(bitcoind, dest, asset) == 1000
    assert wallet_units(l1, asset) == UNITS - 1000


def test_sends_at_once(node_factory, bitcoind):
    """Asset sends and an L-BTC withdrawal at the same time share the wallet
    without spending a coin twice."""
    asset = issue_asset(bitcoind)
    l1 = node_factory.get_node(options=node_opts(bitcoind, asset))
    for _ in range(3):
        fund_wallets(bitcoind, [l1], asset, lbtc_coins=3)
    dest = bitcoind.getnewaddress()
    sats = wallet_sats(l1)
    with ThreadPoolExecutor(8) as pool:
        sends = [pool.submit(send, l1, dest, asset, 100 + n) for n in range(6)]
        drawn = [pool.submit(l1.rpc.withdraw, dest, 2000 + n) for n in range(3)]
        txids = [f.result() for f in sends] + [f.result()['txid'] for f in drawn]
    assert len(set(txids)) == 9
    spent = [(i['txid'], i['vout']) for t in txids for i in bitcoind.rpc.getrawtransaction(t, True)['vin']]
    assert len(spent) == len(set(spent))
    fees = sum(app_fee(l1, t) for t in txids)
    mine(bitcoind, [l1], *txids)
    assert wallet_units(l1, asset) == 3 * UNITS - sum(range(100, 106))
    assert wallet_sats(l1) == sats - fees - 6003
    assert nothing_reserved(l1)


def test_many_small_coins(node_factory, bitcoind):
    """An amount that takes many coins, of the asset and of L-BTC."""
    asset = issue_asset(bitcoind)
    l1 = node_factory.get_node(options=node_opts(bitcoind, asset))
    outs = [(l1.rpc.newaddr('bech32')['bech32'], n) for n in range(60)]
    raw = bitcoind.rpc.createrawtransaction([], [
        {a: coins(100), 'asset': asset} if n < 50 else {a: coins(60)} for a, n in outs])
    raw = bitcoind.rpc.blindrawtransaction(bitcoind.rpc.fundrawtransaction(raw)['hex'])
    txid = bitcoind.rpc.sendrawtransaction(bitcoind.rpc.signrawtransactionwithwallet(raw)['hex'])
    mine(bitcoind, [l1], txid)
    assert (wallet_units(l1, asset), wallet_sats(l1)) == (5000, 600)
    txid = send(l1, bitcoind.getnewaddress(), asset, 4950)
    tx = bitcoind.rpc.getrawtransaction(txid, True)
    assert len(tx['vin']) > 50
    # The L-BTC change isn't worth an output: it went to the fee.
    assert [v for v in tx['vout'] if v['scriptPubKey']['hex'] and v['asset'] != asset] == []
    mine(bitcoind, [l1], txid)
    assert wallet_units(l1, asset) == 50


@pytest.mark.parametrize("dual_fund", [False, True])
def test_open_failures(node_factory, bitcoind, dual_fund):
    """An open that can't be paid for, or that the peer refuses, costs
    nothing and leaves nothing behind."""
    asset, other = issue_asset(bitcoind), issue_asset(bitcoind)
    dual = {'experimental-dual-fund': None} if dual_fund else {}
    l1 = node_factory.get_node(options={**node_opts(bitcoind, asset), **dual})
    l2 = node_factory.get_node(options={**node_opts(bitcoind, asset), **dual})
    l3 = node_factory.get_node(options={**node_opts(bitcoind, other), **dual}, allow_warning=True)

    def try_open(peer, match):
        l1.rpc.connect(peer.info['id'], 'localhost', peer.port)
        with pytest.raises(RpcError, match=match):
            l1.rpc.call('assetchan-open', {'id': peer.info['id'], 'amount': CHANNEL_UNITS,
                                           'asset': asset, 'fee_reserve': FEE_RESERVE,
                                           'dual_fund': dual_fund})
        wait_for(lambda: nothing_reserved(l1))
    try_open(l2, 'not enough of asset')
    fund_wallets(bitcoind, [l1], asset, lbtc_coins=0)
    try_open(l2, 'not enough L-BTC on chain')
    # Less than the fee reserve.
    mine(bitcoind, [l1], bitcoind.rpc.sendtoaddress(l1.rpc.newaddr('bech32')['bech32'], coins(1500)))
    try_open(l2, 'not enough L-BTC on chain')
    fund_wallets(bitcoind, [l1], asset, amount=0, lbtc_coins=2)
    try_open(l3, 'not one we take channels in')
    assert (wallet_units(l1, asset), wallet_sats(l1)) == (UNITS, 2 * WALLET_SATS + 1500)
    # And then it works.
    l1.rpc.connect(l2.info['id'], 'localhost', l2.port)
    res = l1.rpc.call('assetchan-open', {'id': l2.info['id'], 'amount': CHANNEL_UNITS,
                                         'asset': asset, 'fee_reserve': FEE_RESERVE,
                                         'dual_fund': dual_fund})
    bitcoind.generate_block(6, wait_for_mempool=res['txid'])
    wait_for(lambda: channel(l1, res['channel_id'])['state'] == 'CHANNELD_NORMAL')
    assert wallet_units(l1, asset) == UNITS - CHANNEL_UNITS


OLD = 'cln-old'   # the elementsd wallet of a node from before


class Wallet:
    """One of elementsd's wallets, as bitcoind.rpc is the only one."""
    def __init__(self, bitcoind, name):
        url = node_opts(bitcoind, '')['assetchan-elements-rpc']
        self.name, self.chain, self.rpc = name, ElementsRpc(url), ElementsRpc(url, name)

    def __getattr__(self, method):
        return lambda *args: self.rpc.call(method, *args)

    def loaded(self):
        return self.name in self.chain.call('listwallets')

    def address(self, blinded):
        info = self.getaddressinfo(self.getnewaddress())
        assert info['confidential'] != info['unconfidential']
        return info['confidential' if blinded else 'unconfidential']


def add_wallet(bitcoind, name=OLD):
    """Another elementsd wallet, next to the tests' own."""
    bitcoind.rpc = Wallet(bitcoind, 'lightningd-tests')
    bitcoind.rpc.chain.call('createwallet', name)
    return Wallet(bitcoind, name)


def give(bitcoind, wallet, amount, asset=None, blinded=False):
    """Pay amount units of asset (or sat) to an elementsd wallet; mine it yourself."""
    return bitcoind.rpc.sendtoaddress(wallet.address(blinded), coins(amount), '', '', False, False,
                                      None, None, None, asset or lbtc_id(bitcoind))


def lbtc_id(bitcoind):
    return bitcoind.rpc.dumpassetlabels()['bitcoin']


def migrating(bitcoind, asset):
    return {**node_opts(bitcoind, asset), 'assetchan-elements-wallet': OLD,
            'assetchan-migrate-wallet': None}


def mine_until(bitcoind, nodes, cond, blocks=10):
    """Mine, letting the nodes and their migration react to each block."""
    for _ in range(blocks):
        mine(bitcoind, nodes)
        try:
            wait_for(cond, timeout=3)
            return
        except ValueError:
            pass
    wait_for(cond, timeout=1)


@pytest.mark.parametrize("blinded", [False, True], ids=['explicit', 'blinded'])
def test_migrate(node_factory, bitcoind, blinded):
    """A node's elementsd wallet, with two assets, L-BTC and a history, moves
    to lightningd's wallet: once, all of it but the fee, history included."""
    asset, other = issue_asset(bitcoind), issue_asset(bitcoind)
    old = add_wallet(bitcoind)
    bitcoind.generate_block(1, wait_for_mempool=[
        give(bitcoind, old, 7000, asset, blinded), give(bitcoind, old, 3000, asset, blinded),
        give(bitcoind, old, 50, other, blinded), give(bitcoind, old, 40_000, None, blinded)])
    # It sent some of the asset once.  (With the explicit coins, the blinders of
    # its change add up to 0: there is nothing for the move to blind.)
    dest = bitcoind.getnewaddress()
    sent = old.sendtoaddress(dest, coins(1000), '', '', False, False, None, None, None, asset)
    bitcoind.generate_block(1, wait_for_mempool=sent)
    old_fee = units(abs(old.gettransaction(sent)['fee']['bitcoin']))
    sats = units(old.getbalances()['mine']['trusted']['bitcoin'])
    assert sats == 40_000 - old_fee
    before = {t['txid'] for t in old.listtransactions('*', 100)}
    old.chain.call('unloadwallet', OLD)

    l1 = node_factory.get_node(options=migrating(bitcoind, asset))
    mine_until(bitcoind, [l1], lambda: not old.loaded() and wallet_units(l1, asset) == 9000)
    assert wallet_units(l1, other) == 50
    funds = l1.rpc.listfunds()
    move = only_one(list({o['txid'] for o in funds['outputs'] + funds['asset_outputs']}))
    fee = sats - wallet_sats(l1)
    tx = bitcoind.rpc.getrawtransaction(move, True, bitcoind.rpc.getblockhash(
        l1.rpc.listfunds()['outputs'][0]['blockheight']))
    assert fee == units(tx['fee'][lbtc_id(bitcoind)])
    # (It pays for the blinded output it may need: some 120 sat more, if it didn't.)
    assert tx['vsize'] / 10 <= fee <= tx['vsize'] / 10 * 1.3 + 130

    # Its history came along; the move is no income, and its fee shows once.
    def check():
        txs = history(l1)
        assert set(txs) == before | {move}
        assert txs[sent]['fee'] == old_fee and txs[sent]['blockheight'] > 0
        assert txs[sent]['amounts'] == [{'asset': asset, 'amount': -1000}]
        assert only_one(txs[sent]['outputs'])['address'] == dest
        assert not [a for a in txs[move]['amounts'] if a['asset'] != 'lbtc']
        assert app_fee(l1, move) == fee
        assert txs[move]['blockheight'] == l1.rpc.listfunds()['outputs'][0]['blockheight']
        assert sum(a['amount'] for t in txs.values() for a in t['amounts']
                   if a['asset'] == asset) == 9000
        assert balances(l1) == {'bitcoin': wallet_sats(l1), asset: 9000, other: 50}
    check()

    # Again: nothing more to do.
    l1.restart()
    mine_until(bitcoind, [l1], lambda: (l1.daemon.is_in_log('is empty and no channel needs it')
                                        and not old.loaded()))
    check()

    # Someone pays an address the old wallet gave out: the next start finds it.
    old.chain.call('loadwallet', OLD)
    late = old.address(blinded)
    old.chain.call('unloadwallet', OLD)
    txid = bitcoind.rpc.sendtoaddress(late, coins(77), '', '', False, False, None, None, None, asset)
    mine(bitcoind, [l1], txid)
    l1.restart()
    mine_until(bitcoind, [l1], lambda: wallet_units(l1, asset) == 9077 and not old.loaded())
    # Its old wallet had no L-BTC left for the fee: it paid from the new one.
    assert l1.daemon.is_in_log(r'paying [0-9]* sat of ours')
    assert history(l1)[txid]['amounts'] == [{'asset': asset, 'amount': 77}]
    assert nothing_reserved(l1)
    assert not l1.daemon.is_in_log(r'\*\*BROKEN\*\*')


@pytest.mark.parametrize("blinded", [False, True], ids=['explicit', 'blinded'])
def test_migrate_no_lbtc(node_factory, bitcoind, blinded):
    """No L-BTC in the elementsd wallet, nor in lightningd's: it waits for
    some, saying so once."""
    asset = issue_asset(bitcoind)
    old = add_wallet(bitcoind)
    bitcoind.generate_block(1, wait_for_mempool=give(bitcoind, old, 500, asset, blinded))
    l1 = node_factory.get_node(options=migrating(bitcoind, asset))
    for _ in range(4):
        mine(bitcoind, [l1])
    trouble = r'moving the elementsd wallet we had to ours: .*not enough L-BTC on chain for the fee'
    l1.daemon.wait_for_log(trouble)
    assert not l1.daemon.is_in_log(trouble, start=l1.daemon.logsearch_start)
    assert units(old.getbalances()['mine']['trusted'][asset]) == 500
    # The wallet goes on working meanwhile.
    fund_wallets(bitcoind, [l1], asset, amount=0, lbtc_coins=1)
    mine_until(bitcoind, [l1], lambda: wallet_units(l1, asset) == 500 and not old.loaded())
    move = only_one(l1.rpc.listfunds()['asset_outputs'])['txid']
    fee = WALLET_SATS - wallet_sats(l1)
    assert 0 < fee < 300
    assert app_fee(l1, move) == fee
    assert history(l1)[move]['amounts'] == []
    assert nothing_reserved(l1)
    mine(bitcoind, [l1], send(l1, bitcoind.getnewaddress(), asset, 500))


def test_migrate_many_coins(node_factory, bitcoind):
    """More coins than one transaction takes."""
    asset = issue_asset(bitcoind)
    old = add_wallet(bitcoind)
    raw = bitcoind.rpc.createrawtransaction([], [
        {old.address(False): coins(10), 'asset': asset} for _ in range(230)])
    raw = bitcoind.rpc.blindrawtransaction(bitcoind.rpc.fundrawtransaction(raw)['hex'])
    many = bitcoind.rpc.sendrawtransaction(bitcoind.rpc.signrawtransactionwithwallet(raw)['hex'])
    bitcoind.generate_block(1, wait_for_mempool=[many, give(bitcoind, old, 5000)])
    l1 = node_factory.get_node(options=migrating(bitcoind, asset))
    mine_until(bitcoind, [l1], lambda: wallet_units(l1, asset) == 2300 and not old.loaded())
    assert len(l1.rpc.listfunds()['asset_outputs']) == 2


@pytest.mark.parametrize("closing", ['mutual', 'unilateral'])
def test_migrate_old_channel(node_factory, bitcoind, closing):
    """A channel from before closes to the elementsd wallet: that stays loaded
    until the channel is gone, and what it gets moves on."""
    asset = issue_asset(bitcoind)
    old = add_wallet(bitcoind)
    l1, l2 = node_factory.get_nodes(2, opts={**node_opts(bitcoind, asset), 'may_reconnect': True})
    fund_wallets(bitcoind, [l1, l2], asset)
    l1.rpc.connect(l2.info['id'], 'localhost', l2.port)
    old_addr = old.address(False)
    res = l1.rpc.call('assetchan-open', {'id': l2.info['id'], 'amount': CHANNEL_UNITS, 'asset': asset,
                                         'fee_reserve': FEE_RESERVE, 'close_to': old_addr})
    bitcoind.generate_block(6, wait_for_mempool=res['txid'])
    wait_for(lambda: channel(l1, res['channel_id'])['state'] == 'CHANNELD_NORMAL')
    assert channel(l1, res['channel_id'])['close_to_addr'] == old_addr

    # The upgrade.
    l1.stop()
    l1.daemon.opts.update(migrating(bitcoind, asset))
    l1.start()
    wait_for(lambda: channel(l1, res['channel_id'])['peer_connected'])
    for _ in range(3):
        mine(bitcoind, [l1, l2])
    assert old.loaded()

    if closing == 'unilateral':
        l2.stop()
    l1.rpc.close(res['channel_id'], unilateraltimeout=1 if closing == 'unilateral' else None)
    bitcoind.generate_block(1, wait_for_mempool=1)
    if closing == 'unilateral':
        l2.start()
    mine_until(bitcoind, [l1, l2], lambda: wallet_units(l1, asset) == UNITS, blocks=20)
    assert old.loaded()
    assert old.listunspent(0) == []
    bitcoind.generate_block(100)
    sync_blockheight(bitcoind, [l1, l2])
    mine_until(bitcoind, [l1, l2], lambda: not old.loaded())
    assert wallet_units(l1, asset) == UNITS
    assert not l1.daemon.is_in_log(r'\*\*BROKEN\*\*')


def test_migrate_by_hand(node_factory, bitcoind):
    """A wallet the node shares (the swap node's is the faucet's) is never
    moved by itself: only the amounts asked for."""
    asset = issue_asset(bitcoind)
    old = add_wallet(bitcoind, 'faucet')
    bitcoind.generate_block(1, wait_for_mempool=[give(bitcoind, old, 5000, asset),
                                                 give(bitcoind, old, 90_000)])
    l1 = node_factory.get_node(options={**node_opts(bitcoind, asset),
                                        'assetchan-elements-wallet': 'faucet'})
    coins_before = sorted((u['txid'], u['vout']) for u in old.listunspent(0))
    for _ in range(5):
        mine(bitcoind, [l1])
    assert sorted((u['txid'], u['vout']) for u in old.listunspent(0)) == coins_before
    assert balances(l1) == {'bitcoin': 0} and history(l1) == {}

    txids = [l1.rpc.call('assetchan-migrate', {'asset': a, 'amount': n})['txid']
             for a, n in ((asset, 1200), ('lbtc', 20_000))]
    mine(bitcoind, [l1], *txids)
    assert balances(l1) == {'bitcoin': 20_000, asset: 1200}
    left = old.getbalances()['mine']['trusted']
    # (elementsd's wallet paid, at its own fee rate)
    fees = sum(units(abs(old.gettransaction(t)['fee']['bitcoin'])) for t in txids)
    assert (units(left[asset]), units(left['bitcoin'])) == (3800, 70_000 - fees)
    with pytest.raises(RpcError, match='Insufficient funds'):
        l1.rpc.call('assetchan-migrate', {'asset': asset, 'amount': 3801})
    assert old.loaded()

    # A node without one says so.
    l2 = node_factory.get_node(options=node_opts(bitcoind, asset))
    with pytest.raises(RpcError, match='there is no elementsd wallet to move it from'):
        l2.rpc.call('assetchan-migrate', {'asset': asset, 'amount': 1})
    # And one that never had any (a new user's) has nothing to do.
    l3 = node_factory.get_node(options=migrating(bitcoind, asset))
    mine(bitcoind, [l3])
    mine(bitcoind, [l3])
    assert OLD not in old.chain.call('listwallets')
    assert not l3.daemon.is_in_log('moving the elementsd wallet we had to ours')
