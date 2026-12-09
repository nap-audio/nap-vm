#!/bin/sh
# Smoke test: runs the README's quickstart and undo blocks in a throwaway HOME
# on a clean PATH (~/.local/bin is NOT on it, like on a fresh account).
# Only two things differ from what a reader types: the clone URL points at this
# checkout (no network), and every `nap-vm` command of the quickstart gets
# --dry-run (no Windows ISO and no KVM here). install.sh runs for real, and so
# does the undo block, which must leave nothing behind but the clone.
# Needs git and a real git checkout. Run: sh tests/smoke-quickstart.sh
set -eu

repo=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
command -v git >/dev/null 2>&1 || {
	echo "smoke: git is required"
	exit 1
}
git -C "$repo" rev-parse --git-dir >/dev/null 2>&1 || {
	echo "smoke: $repo is not a git checkout (CI must install git before actions/checkout)"
	exit 1
}

work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
export HOME="$work/home"
unset XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME XDG_CACHE_HOME NAP_VM_SELF NAP_VM_BUNDLE_DIR
export XDG_RUNTIME_DIR="$work/run"
mkdir -p "$HOME" "$XDG_RUNTIME_DIR"
git_dir=$(dirname -- "$(command -v git)")
export PATH="/usr/local/bin:/usr/bin:/bin:$git_dir"

slug=$(cat "$repo/REPO_SLUG")
origin="$work/origin/$(basename -- "$slug").git"
git clone -q "$repo" "$origin"

block() { # the shell block between <!-- $1:start --> and <!-- $1:end -->
	sed -n "/<!-- $1:start -->/,/<!-- $1:end -->/p" "$repo/README.md" | sed '/^<!--/d; /^```/d'
}
quick=$(block quickstart | sed "s#https://github.com/$slug.git#$origin#" |
	sed '/nap-vm"* \(install\|setup\|doctor\)/s/$/ --dry-run/')
undo=$(block undo)
if [ -z "$quick" ] || [ -z "$undo" ]; then
	echo "smoke: README blocks not found"
	exit 1
fi
n=$(printf '%s\n' "$quick" | grep -c .)
[ "$n" -le 5 ] || {
	echo "smoke: quickstart has $n commands, the promise is five or fewer"
	exit 1
}

echo "--- quickstart ($n commands, PATH=$PATH)"
printf '%s\n' "$quick"
(cd "$HOME" && sh -ex -c "$quick")
[ -x "$HOME/.local/bin/nap-vm" ] || {
	echo "smoke: nap-vm was not installed"
	exit 1
}
[ ! -e "$HOME/.local/share/nap-vm/vm" ] || {
	echo "smoke: the dry-run created a VM directory"
	exit 1
}

setup=$(block setup | sed 's/$/ --dry-run/')
echo "--- setup (dry-run)"
printf '%s\n' "$setup"
(cd "$HOME" && sh -ex -c "$setup")
[ ! -e "$HOME/.local/bin/nap-vmd" ] || {
	echo "smoke: the setup dry-run installed something"
	exit 1
}

echo "--- undo"
printf '%s\n' "$undo"
(cd "$HOME" && sh -ex -c "$undo" </dev/null)
left=$(find "$HOME" -type f ! -path "$HOME/nap-vm/*")
[ -z "$left" ] || {
	echo "smoke: files left after undo:"
	echo "$left"
	exit 1
}
echo "smoke: ok"
