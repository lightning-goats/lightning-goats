#!/usr/bin/env bash
set -euo pipefail

[[ $# -eq 1 ]] || { echo 'Usage: prepare-spark.sh NEW_SPARK_DIRECTORY' >&2; exit 2; }
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
spark_rev=5bb1ca5229cd4d6d4e8cf66dfe9d01224db6cd2d

git clone --quiet --depth 1 --branch 0.28.6 https://github.com/breez/spark-sdk.git "$1"
[[ "$(git -C "$1" rev-parse HEAD)" == "$spark_rev" ]]
git -C "$1" apply "$here/spark.patch" "$here/lock.patch"
mkdir "$1/crates/lg-reserve"
cp -a "$here/Cargo.toml" "$here/src" "$1/crates/lg-reserve/"
