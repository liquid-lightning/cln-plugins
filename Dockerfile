# syntax=docker/dockerfile:1
#
# One image per plugin, each holding only that plugin's files in /plugins/,
# laid out as they install into a lightningd plugin directory. The Publish
# workflow (.github/workflows/publish.yml) builds the targets picked at the
# bottom and pushes them to ghcr.io/<owner>/cln-<target>; `task image
# PLUGIN=<target>` builds one locally. Use one in a node's Dockerfile:
#
#   COPY --from=ghcr.io/liquid-lightning/cln-swap-plugin:<tag> /plugins/ /usr/local/libexec/c-lightning/plugins/
#
# The Rust plugins are built on Debian bookworm (glibc 2.36, as ember's CLN
# image), for linux/amd64, against the CLN fork's cln-plugin/cln-rpc crates at
# LIGHTNING_FORK_COMMIT (ci/lightning-fork.env; the published 0.7 crates lack
# the fork's fields). The Python plugins need python3 and pyln-client on the
# node (evm-plugin also coincurve), as ember's CLN image has.

# --- the CLN fork's crates ----------------------------------------------------
FROM rust:1-bookworm AS lightning
ARG LIGHTNING_FORK_REPO
ARG LIGHTNING_FORK_COMMIT
RUN test -n "$LIGHTNING_FORK_REPO" && test -n "$LIGHTNING_FORK_COMMIT" \
    || { echo "pass --build-arg LIGHTNING_FORK_REPO/LIGHTNING_FORK_COMMIT (ci/lightning-fork.env)" >&2; exit 1; }
WORKDIR /lightning
RUN git init -q . \
 && git fetch -q --depth 1 "$LIGHTNING_FORK_REPO" "$LIGHTNING_FORK_COMMIT" \
 && git checkout -q FETCH_HEAD

# --- Rust builds: one stage per crate, so publishing one builds only it --------
FROM lightning AS rust-build
ENV LIGHTNING_DIR=/lightning
WORKDIR /src
COPY ci/cargo.sh ci/

FROM rust-build AS swap-build
COPY swap-plugin swap-plugin
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/src/swap-plugin/target \
    ci/cargo.sh swap-plugin build --release \
 && install -D -m 755 swap-plugin/target/release/assetswap-plugin /out/assetswap-plugin

FROM rust-build AS pricetier-build
COPY pricetier-plugin pricetier-plugin
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/src/pricetier-plugin/target \
    ci/cargo.sh pricetier-plugin build --release \
 && install -D -m 755 pricetier-plugin/target/release/pricetiers-plugin /out/pricetiers-plugin

FROM rust-build AS wakeup-build
COPY wakeup-plugin wakeup-plugin
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/src/wakeup-plugin/target \
    ci/cargo.sh wakeup-plugin build --release \
 && install -D -m 755 wakeup-plugin/target/release/wakeup-plugin /out/wakeup-plugin

# --- the images ----------------------------------------------------------------
# assetswap-plugin
FROM scratch AS swap-plugin
COPY --from=swap-build /out/ /plugins/

# pricetiers-plugin
FROM scratch AS pricetier-plugin
COPY --from=pricetier-build /out/ /plugins/

# wakeup-plugin
FROM scratch AS wakeup-plugin
COPY --from=wakeup-build /out/ /plugins/

# assetchan.py and the modules it imports from its own directory
FROM scratch AS liquid-plugin
COPY --chmod=755 liquid-plugin/plugin/assetchan/assetchan.py /plugins/
COPY --chmod=644 liquid-plugin/plugin/assetchan/elements.py liquid-plugin/plugin/assetchan/pset.py /plugins/

# evmbackend.py and the modules it imports from its own directory
FROM scratch AS evm-plugin
COPY --chmod=755 evm-plugin/evmbackend.py /plugins/
COPY --chmod=644 evm-plugin/evmindex.py evm-plugin/evm.py evm-plugin/btc.py /plugins/
