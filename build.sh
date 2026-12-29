set -eu
# Keep the example pins stable across Cargo homes and optional rust-src installs.
commit=$(rustc -Vv | sed -n 's/^commit-hash: //p')
sysroot=$(rustc --print sysroot)
RUSTFLAGS="${RUSTFLAGS:-} --remap-path-prefix=${CARGO_HOME:-$HOME/.cargo}/registry=/cargo/registry"
export RUSTFLAGS="$RUSTFLAGS --remap-path-prefix=$sysroot/lib/rustlib/src/rust=/rustc/$commit"
cargo build --locked --target wasm32-unknown-unknown --target-dir target --release
wasm-tools component new target/wasm32-unknown-unknown/release/guest.wasm -o plugin.wasm
