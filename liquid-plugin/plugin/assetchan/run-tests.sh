#!/bin/sh
# Run CLN's pytest suite on Liquid regtest (TEST_NETWORK=liquid-regtest) in
# Docker, with this plugin and its tests, against a checkout of the CLN fork:
# $LIGHTNING_DIR, by default `lightning` next to this repository, with its
# submodules (git submodule update --init --recursive).  Works on macOS too:
# the tree is built for Linux in a Docker volume, one per checkout, kept
# between runs so rebuilds are incremental (the first build takes a while).
#
#   ./run-tests.sh                   # the asset channel tests
#   ./run-tests.sh -k open_pay       # ... some of them
#   ./run-tests.sh tests/test_closing.py -n 8
#   ./run-tests.sh logs DIR          # last run's test dirs to DIR
#   ./run-tests.sh clean             # remove the build volume
#
# Arguments go to pytest.  Without a test file it runs this plugin's
# (test_assetchan.py, test_assetchan_wallet.py, test_dualfund.py) and the
# fork's own that go with it (test_asset_wallet.py, test_dualfund_liquid.py),
# and without -n it uses -n 4.  The checkout is copied in as git sees it:
# tracked and untracked files, but not ignored ones.  The plugin goes in its
# contrib/assetchan, and its tests in its tests/, next to CLN's fixtures.
#
# Environment: ASSETCHAN_TEST_NETWORK=regtest runs on Bitcoin regtest
# instead (e.g. upstream's own tests, to check ordinary channels are
# untouched); TEST_DEBUG=1 prints the nodes' logs of failed tests;
# ASSETCHAN_TEST_KEEP_ALL=1 keeps the directories of passed tests too (else
# only failed ones are kept for `logs`); EXPERIMENTAL_DUAL_FUND=1 runs the
# suite's v2 (open_channel2) variants; ASSETCHAN_TEST_REBUILD=1 rebuilds the
# image; ASSETCHAN_TEST_IMAGE and ASSETCHAN_TEST_VOLUME override their names.
set -e

here=$(cd "$(dirname "$0")" && pwd)
repo=$(git -C "$here" rev-parse --show-toplevel)
root=${LIGHTNING_DIR:-$repo/../lightning}
if [ ! -f "$root/lightningd/lightningd.c" ]; then
	echo "no CLN checkout at $root: set LIGHTNING_DIR" >&2
	exit 1
fi
root=$(cd "$root" && pwd)
image=${ASSETCHAN_TEST_IMAGE:-assetchan/pytest}
volume=${ASSETCHAN_TEST_VOLUME:-assetchan-pytest-$(printf '%s' "$root" | cksum | cut -d' ' -f1)}

case "$1" in
clean)
	docker volume rm "$volume"
	exit 0
	;;
logs)
	if [ -z "$2" ]; then
		echo "usage: $0 logs DIR" >&2
		exit 1
	fi
	mkdir -p "$2"
	docker run --rm -v "$volume":/build "$image" tar -C /build/test-logs -cf - . \
		| tar -C "$2" -xf -
	echo "test directories of the last run are in $2"
	exit 0
	;;
esac

if [ -n "$ASSETCHAN_TEST_REBUILD" ] || ! docker image inspect "$image" > /dev/null 2>&1; then
	docker build --target pytest -t "$image" -f "$here/Dockerfile" "$here"
fi

# Default test files and parallelism.
has_tests=no
has_n=no
for arg in "$@"; do
	case "$arg" in
	tests/*|*.py|*.py::*) has_tests=yes ;;
	-n|-n*|--numprocesses*) has_n=yes ;;
	esac
done
[ $has_n = yes ] || set -- -n 4 "$@"
[ $has_tests = yes ] || set -- "$@" \
	tests/test_assetchan.py tests/test_assetchan_wallet.py tests/test_dualfund.py \
	tests/test_asset_wallet.py tests/test_dualfund_liquid.py

list=$(mktemp "${TMPDIR:-/tmp}/assetchan-files.XXXXXX")
ours=$(mktemp -d "${TMPDIR:-/tmp}/assetchan-plugin.XXXXXX")
trap 'rm -rf "$list" "$ours"' EXIT
mkdir -p "$ours/contrib/assetchan" "$ours/contrib/evmchan" "$ours/tests/plugins"
cp "$here"/*.py "$ours/contrib/assetchan/"
cp "$repo/evm-plugin/hold.py" "$ours/contrib/evmchan/"	# (a test holds HTLCs with it)
cp "$here"/tests/*.py "$ours/tests/"
cp "$here"/tests/plugins/*.py "$ours/tests/plugins/"
cd "$root"
{ git ls-files --recurse-submodules; git ls-files --others --exclude-standard; } \
	| while IFS= read -r f; do [ -e "$f" ] && printf '%s\n' "$f"; done > "$list"

# macOS's tar would add extended attributes and ._ files.
tarflags=
if tar --version 2> /dev/null | grep -q bsdtar; then
	tarflags="--no-xattrs --no-mac-metadata"
fi

# Two archives, one after the other (tar -i, below).
# shellcheck disable=SC2086
{ COPYFILE_DISABLE=1 tar $tarflags -cf - -T "$list" \
	&& COPYFILE_DISABLE=1 tar $tarflags -cf - -C "$ours" .; } \
	| docker run --rm -i --name "assetchan-pytest-$$" -v "$volume":/build \
		-e TEST_DEBUG="${TEST_DEBUG:-}" -e KEEP_ALL="${ASSETCHAN_TEST_KEEP_ALL:-}" \
		-e TEST_NETWORK="${ASSETCHAN_TEST_NETWORK:-liquid-regtest}" \
		-e EXPERIMENTAL_DUAL_FUND="${EXPERIMENTAL_DUAL_FUND:-0}" \
		"$image" sh -c '
set -e
tar -xif - -C /build 2> /dev/null
cd /build
if [ ! -f config.vars ]; then
	echo "configuring ..."
	PYTHON=python3 ./configure --disable-rust --disable-valgrind > /tmp/configure.log 2>&1 \
		|| { cat /tmp/configure.log; exit 1; }
fi
echo "building ..."
make -j"$(nproc)" VERSION=v26.06-assetchan all-programs default-targets > /tmp/make.log 2>&1 \
	|| { grep -E "error|Error" /tmp/make.log | head -40; tail -20 /tmp/make.log; exit 1; }

export PYTHONPATH=/build/contrib/pyln-testing:/build/contrib/pyln-client:/build/contrib/pyln-proto:/build/contrib/pyln-spec/bolt7:/build/contrib/pyln-grpc-proto
export TEST_DIR=/tmp/ltests SLOW_MACHINE=1
mkdir -p /tmp/ltests
plugins=
if [ -n "$KEEP_ALL" ]; then
	# pyln-testing removes the directories of passed tests.
	echo "import shutil; shutil.rmtree = lambda *a, **k: None" > /tmp/keepdirs.py
	export PYTHONPATH=/tmp:$PYTHONPATH
	plugins="-p keepdirs"
fi
rc=0
pytest -p no:cacheprovider $plugins --timeout=900 "$@" || rc=$?
rm -rf /build/test-logs
mkdir -p /build/test-logs
cp -r /tmp/ltests/. /build/test-logs/
exit $rc
' sh "$@"
