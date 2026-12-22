"""Makes CLN's tests/ pyln-testing fixtures (node_factory, bitcoind, ...)
importable here: $CLN_TESTS_DIR, or $LIGHTNING_SRC/tests. That tree must have
lightningd built: its fixtures run lightningd/lightningd from it.
"""
import os
import sys

TESTS_DIR = os.environ.get('CLN_TESTS_DIR') or os.path.join(
    os.environ.get('LIGHTNING_SRC', ''), 'tests')
if not os.path.isfile(os.path.join(TESTS_DIR, 'fixtures.py')):
    raise RuntimeError("CLN's tests/ directory not found: set CLN_TESTS_DIR or LIGHTNING_SRC")
sys.path.insert(0, TESTS_DIR)
