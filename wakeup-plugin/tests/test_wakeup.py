"""wakeup-plugin against real lightningd nodes: l1 -> l2 -> l3, the plugin on
l2, and a fake ember Wake service (mTLS) run by the test.

    cd <lightning tree with lightningd built>
    LIGHTNING_SRC=$PWD uv run pytest <this directory>

$WAKEUP_PLUGIN overrides the binary (default: ../target/debug/wakeup-plugin).

Payments use sendpay, not pay: one attempt, so a success means the HTLC was
held, not retried.
"""
import datetime
import ipaddress
import os
import sys
import threading
import time
from concurrent import futures
from pathlib import Path

import grpc
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from grpc_tools import protoc
from pyln.client import RpcError
from pyln.testing.utils import wait_for

from fixtures import *  # noqa: F401,F403

HERE = Path(__file__).resolve().parent
PLUGIN = os.environ.get('WAKEUP_PLUGIN', str(HERE.parent / 'target' / 'debug' / 'wakeup-plugin'))
AMOUNT_MSAT = 100_000


@pytest.fixture(scope='session')
def proto(tmp_path_factory):
    """(messages, services) generated from the plugin's vendored proto."""
    out = tmp_path_factory.mktemp('proto')
    src = HERE.parent / 'proto'
    assert protoc.main(['protoc', f'-I{src}', f'--python_out={out}',
                        f'--grpc_python_out={out}', str(src / 'ember_wake.proto')]) == 0
    sys.path.insert(0, str(out))
    import ember_wake_pb2
    import ember_wake_pb2_grpc
    return ember_wake_pb2, ember_wake_pb2_grpc


def _pem_key(key):
    return key.private_bytes(serialization.Encoding.PEM,
                             serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def _cert(cn, key, issuer_cn, issuer_key, extensions):
    now = datetime.datetime.now(datetime.timezone.utc)
    builder = (x509.CertificateBuilder()
               .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
               .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer_cn)]))
               .public_key(key.public_key())
               .serial_number(x509.random_serial_number())
               .not_valid_before(now - datetime.timedelta(minutes=5))
               .not_valid_after(now + datetime.timedelta(days=1)))
    builder = builder.add_extension(
        x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), False)
    for ext, critical in extensions:
        builder = builder.add_extension(ext, critical)
    return builder.sign(issuer_key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)


@pytest.fixture(scope='session')
def certs(tmp_path_factory):
    """A throwaway CA, a localhost server certificate and the client files
    the plugin reads from wakeup-cert-dir."""
    d = tmp_path_factory.mktemp('certs')
    ca_key, server_key, client_key = (ec.generate_private_key(ec.SECP256R1()) for _ in range(3))
    ca = _cert('test-ca', ca_key, 'test-ca', ca_key,
               [(x509.BasicConstraints(ca=True, path_length=None), True),
                (x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), False),
                (x509.KeyUsage(digital_signature=False, content_commitment=False,
                               key_encipherment=False, data_encipherment=False,
                               key_agreement=False, key_cert_sign=True, crl_sign=True,
                               encipher_only=False, decipher_only=False), True)])

    def leaf(cn, key, usage, extra=()):
        return _cert(cn, key, 'test-ca', ca_key,
                     [(x509.BasicConstraints(ca=False, path_length=None), True),
                      (x509.ExtendedKeyUsage([usage]), False), *extra])

    san = x509.SubjectAlternativeName([x509.DNSName('localhost'),
                                       x509.IPAddress(ipaddress.ip_address('127.0.0.1'))])
    server = leaf('localhost', server_key, ExtendedKeyUsageOID.SERVER_AUTH, [(san, False)])
    client = leaf('ember-swap-waker', client_key, ExtendedKeyUsageOID.CLIENT_AUTH)
    (d / 'ca.pem').write_bytes(ca)
    (d / 'wake-client.pem').write_bytes(client)
    (d / 'wake-client-key.pem').write_bytes(_pem_key(client_key))
    return {'dir': d, 'ca': ca, 'server': server, 'server_key': _pem_key(server_key)}


class FakeWake:
    """ember.wake.v1.Wake. Records each call's node ID and then runs
    `behaviour(context)`, which a test sets."""

    def __init__(self, proto, certs):
        messages, services = proto
        self.calls = []
        self.behaviour = None
        self.released = threading.Event()
        fake = self

        class Servicer(services.WakeServicer):
            def WakeNode(self, request, context):
                fake.calls.append(request.node_id.hex())
                fake.behaviour(context)
                return messages.WakeNodeResponse(state=messages.WAKE_STATE_WOKEN)

        self.server = grpc.server(futures.ThreadPoolExecutor(max_workers=8))
        services.add_WakeServicer_to_server(Servicer(), self.server)
        creds = grpc.ssl_server_credentials([(certs['server_key'], certs['server'])],
                                            root_certificates=certs['ca'],
                                            require_client_auth=True)
        port = self.server.add_secure_port('localhost:0', creds)
        assert port
        self.url = f'https://localhost:{port}'
        self.server.start()

    def stop(self):
        self.released.set()
        self.server.stop(grace=None).wait()


@pytest.fixture
def wake(proto, certs):
    server = FakeWake(proto, certs)
    yield server
    server.stop()


def network(node_factory, certs, url, timeout=30):
    """l1 -> l2 -> l3 with the plugin on l2 (no wakeup-url when url is None)."""
    l2_opts = {'plugin': PLUGIN, 'wakeup-cert-dir': str(certs['dir']),
               'wakeup-timeout': timeout, 'may_reconnect': True}
    if url:
        l2_opts['wakeup-url'] = url
    # l1 builds its route with getroute, deprecated in this CLN: a fixed
    # route keeps each payment to one attempt over l2.
    l1_opts = {'allow-deprecated-apis': True}
    return node_factory.line_graph(3, wait_for_announce=True,
                                   opts=[l1_opts, l2_opts, {'may_reconnect': True}])


def invoices(l1, l3, count=1):
    """Invoices on l3 and the route to it, taken while l3 is still up."""
    route = l1.rpc.getroute(l3.info['id'], AMOUNT_MSAT, 1)['route']
    invs = [l3.rpc.invoice(AMOUNT_MSAT, f'wake-{i}', 'wake') for i in range(count)]
    return route, invs


def send(l1, route, inv):
    l1.rpc.sendpay(route, inv['payment_hash'], payment_secret=inv['payment_secret'])


def wait_paid(l1, inv):
    assert l1.rpc.waitsendpay(inv['payment_hash'], 90)['status'] == 'complete'


def stop_l3(l2, l3):
    l3.stop()
    l2.daemon.wait_for_log(f"{l3.info['id']}.*Peer connection lost")
    wait_for(lambda: not l2.rpc.listpeerchannels(l3.info['id'])['channels'][0]['peer_connected'])


def waker_of(l2, l3):
    """A wake behaviour that starts l3 (once) and connects it back to l2."""
    lock = threading.Lock()
    started = []

    def wake_l3(context):
        with lock:
            if not started:
                l3.start()
                l3.rpc.connect(l2.info['id'], 'localhost', l2.port)
                started.append(True)
    return wake_l3


def plugin_active(node):
    return any(p['name'] == PLUGIN and p['active'] for p in node.rpc.plugin_list()['plugins'])


def fail_time(l1, route, inv):
    """Sends a payment that must fail at l2, and returns how long that took."""
    start = time.monotonic()
    send(l1, route, inv)
    with pytest.raises(RpcError) as err:
        l1.rpc.waitsendpay(inv['payment_hash'], 90)
    elapsed = time.monotonic() - start
    assert err.value.error['data']['failcodename'] == 'WIRE_TEMPORARY_CHANNEL_FAILURE'
    assert err.value.error['data']['erring_index'] == 1
    return elapsed


def test_wakes_stopped_peer(node_factory, wake, certs):
    l1, l2, l3 = network(node_factory, certs, wake.url)
    assert plugin_active(l2)
    route, [inv] = invoices(l1, l3)
    wake.behaviour = waker_of(l2, l3)
    stop_l3(l2, l3)

    start = time.monotonic()
    send(l1, route, inv)
    wait_paid(l1, inv)
    print(f'wake: pay start to success {time.monotonic() - start:.2f}s')

    assert wake.calls == [l3.info['id']]


def test_connected_peer_is_not_woken(node_factory, wake, certs):
    l1, l2, l3 = network(node_factory, certs, wake.url)
    assert plugin_active(l2)
    route, [inv] = invoices(l1, l3)
    wake.behaviour = lambda context: None

    start = time.monotonic()
    send(l1, route, inv)
    wait_paid(l1, inv)
    print(f'connected: pay start to success {time.monotonic() - start:.2f}s')

    assert wake.calls == []
    assert not l2.daemon.is_in_log("isn't connected; asking ember")


def test_hold_is_bounded_by_timeout(node_factory, wake, certs):
    timeout = 10
    l1, l2, l3 = network(node_factory, certs, wake.url, timeout)
    route, [inv] = invoices(l1, l3)
    wake.behaviour = lambda context: wake.released.wait(120)
    stop_l3(l2, l3)

    elapsed = fail_time(l1, route, inv)
    print(f'never woken: failed after {elapsed:.2f}s (wakeup-timeout {timeout})')

    assert timeout - 0.5 <= elapsed <= timeout + 5
    assert wake.calls == [l3.info['id']]


def test_not_found_fails_at_once(node_factory, wake, certs):
    timeout = 30
    l1, l2, l3 = network(node_factory, certs, wake.url, timeout)
    route, [inv] = invoices(l1, l3)
    wake.behaviour = lambda context: context.abort(grpc.StatusCode.NOT_FOUND, 'not an ember node')
    stop_l3(l2, l3)

    elapsed = fail_time(l1, route, inv)
    print(f'NOT_FOUND: failed after {elapsed:.2f}s (wakeup-timeout {timeout})')

    assert elapsed < 5
    assert wake.calls == [l3.info['id']]


def test_disabled_without_url(node_factory, certs):
    l1, l2, l3 = network(node_factory, certs, url=None)
    assert l2.daemon.is_in_log('wakeup-url is not set')
    assert not plugin_active(l2)

    route, [inv] = invoices(l1, l3)
    send(l1, route, inv)
    wait_paid(l1, inv)


def test_parallel_payments_to_stopped_peer(node_factory, wake, certs):
    l1, l2, l3 = network(node_factory, certs, wake.url)
    route, invs = invoices(l1, l3, count=3)
    wake.behaviour = waker_of(l2, l3)
    stop_l3(l2, l3)

    for inv in invs:
        send(l1, route, inv)
    for inv in invs:
        wait_paid(l1, inv)

    assert wake.calls and set(wake.calls) == {l3.info['id']}
