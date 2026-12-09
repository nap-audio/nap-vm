#!/bin/sh
# Run lint + tests + the README smoke test in clean containers, the way CI does,
# as a normal (non-root) user. Uses docker or podman.
#   sh tests/containers.sh [image...]
# Default images: ubuntu:24.04 debian:stable fedora:latest archlinux:latest
# (on arm64 hosts archlinux:latest does not exist; pass an Arch Linux ARM image
# such as lopsided/archlinux). The containers check install/uninstall, dry-run
# and the tests; none of them can boot Windows.
set -eu

repo=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
engine=$(command -v docker || command -v podman || true)
[ -n "$engine" ] || {
	echo "containers: needs docker or podman"
	exit 1
}
[ $# -gt 0 ] || set -- ubuntu:24.04 debian:stable fedora:latest archlinux:latest

status=0
for image in "$@"; do
	echo "=== $image"
	# shellcheck disable=SC2016 # the script is expanded inside the container
	if "$engine" run --rm -v "$repo:/src:ro" "$image" sh -c '
        set -e
        sh /src/tests/ci-deps.sh
        useradd -m tester
        cp -r /src /home/tester/repo && chown -R tester /home/tester/repo
        cd /home/tester/repo
        echo "arch: $(uname -m)"
        if command -v shellcheck >/dev/null; then su tester -c "make lint-sh"
        elif [ "$(uname -m)" = x86_64 ]; then echo "lint: shellcheck missing on x86_64 (required)"; exit 1
        else echo "lint: shellcheck not packaged for $(uname -m), skipped"; fi
        su tester -c "PATH=/opt/nap-vm-venv/bin:\$PATH make lint-py test smoke"
    '; then echo "=== $image: PASS"; else
		echo "=== $image: FAIL"
		status=1
	fi
done
exit "$status"
