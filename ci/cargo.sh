#!/bin/sh
# SPDX-License-Identifier: MIT
#
# cargo for one plugin crate, built against the CLN fork's cln-plugin and
# cln-rpc crates in $LIGHTNING_DIR (the published 0.7 crates lack the
# fork's fields): the --config patch the crates' Cargo.toml describes, as
# ember's CLN image builds them.
#
#   LIGHTNING_DIR=/path/to/lightning ci/cargo.sh swap-plugin clippy --all-targets
set -eu

crate=$1
cmd=$2
shift 2
: "${LIGHTNING_DIR:?set LIGHTNING_DIR to a checkout of the CLN fork (task deps:lightning)}"
manifest="$crate/Cargo.toml"

# Patch cln-rpc only for a crate that uses it: cargo warns about an unused patch.
rpc=
if grep -q '^cln-rpc' "$manifest"; then
	rpc="patch.crates-io.cln-rpc.path=\"$LIGHTNING_DIR/cln-rpc\""
fi
exec cargo "$cmd" --manifest-path "$manifest" \
	--config "patch.crates-io.cln-plugin.path=\"$LIGHTNING_DIR/plugins\"" \
	${rpc:+--config "$rpc"} "$@"
