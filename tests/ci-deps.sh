#!/bin/sh
# Install what the tests need in a fresh container (run as root). Shared by CI
# and tests/containers.sh. pytest, ruff and shellcheck-py come from PyPI (requirements-dev.txt) into /opt/nap-vm-venv.
# The shell linter is required on x86_64; Arch Linux ARM does not package it,
# and the caller then skips lint there and says so.
set -eu
arch=$(uname -m)
if command -v apt-get >/dev/null; then
	apt-get update -qq
	DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
		make git ca-certificates python3 python3-venv shellcheck desktop-file-utils >/dev/null
elif command -v dnf >/dev/null; then
	dnf install -y -q make git-core python3 ShellCheck desktop-file-utils findutils \
		util-linux shadow-utils >/dev/null
elif command -v pacman >/dev/null; then
	# Full upgrade: a partial -Sy on an older image breaks on Arch.
	pacman -Syu --noconfirm --needed make git python desktop-file-utils >/dev/null
	if ! pacman -S --noconfirm --needed shellcheck >/dev/null 2>&1; then
		[ "$arch" != x86_64 ] || {
			echo "ci-deps: shellcheck could not be installed on x86_64" >&2
			exit 1
		}
		echo "ci-deps: shellcheck is not packaged for $arch; lint will be skipped there"
	fi
else
	echo "ci-deps: unknown package manager" >&2
	exit 1
fi
python3 -m venv /opt/nap-vm-venv
/opt/nap-vm-venv/bin/pip install -q -r "$(dirname "$0")/../requirements-dev.txt"
