#!/usr/bin/env bash
# Hosted disposable runners only; keep Ubuntu signing policy and suites intact.
set -euo pipefail
test "${GITHUB_ACTIONS:-}" = true
test "${RUNNER_OS:-}" = Linux
test "$(id -u)" = 0
test -f /etc/apt/apt-mirrors.txt
test ! -L /etc/apt/apt-mirrors.txt
. /etc/os-release
case "${VERSION_CODENAME:-}" in
  jammy|noble) ;;
  *) echo 'Unsupported hosted Ubuntu release' >&2; exit 1 ;;
esac
# Check reachability before selecting a mirror; APT still verifies Ubuntu's
# signed Release metadata and package hashes using the runner's existing keys.
# No IP pinning, DNS override, unsigned repository or TLS exception is used.
reachable=()
for mirror in https://archive.ubuntu.com/ubuntu https://security.ubuntu.com/ubuntu https://mirrors.edge.kernel.org/ubuntu; do
  if curl --fail --silent --show-error --head --connect-timeout 12 --max-time 20 \
      --retry 1 --retry-delay 1 --retry-max-time 42 \
      "${mirror}/dists/${VERSION_CODENAME}/InRelease" > /dev/null; then
    reachable+=("$mirror")
  fi
done
if (( ${#reachable[@]} == 0 )); then
  echo 'No configured Ubuntu mirror is reachable; dependency installation refused' >&2
  exit 1
fi
# APT's mirror transport can use another healthy mirror if a selected mirror
# stops serving packages after the InRelease probe.
printf '%s\n' "${reachable[@]}" > /etc/apt/apt-mirrors.txt
printf 'Selected reachable Ubuntu mirror: %s\n' "${reachable[@]}"
