#!/bin/sh
# uninstall.sh: remove the `nap-vm` command that install.sh put here.
#
#   ./uninstall.sh [--prefix DIR] [--dry-run] [--command-only]
#
# Removes only files listed in install.sh's record that are still exactly as
# install.sh wrote them; changed or foreign files are left and listed.
# Run `nap-vm uninstall` instead to also remove the VM integration (launcher
# entries, applet, units); it calls this script at its end. Without
# --command-only this script refuses while that integration is still there,
# because the command is needed to remove it.
set -eu

usage() {
	sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'
}

die() {
	printf 'uninstall.sh: %s\n' "$*" >&2
	exit 1
}

prefix=""
dry_run=0
command_only=0
while [ $# -gt 0 ]; do
	case "$1" in
	--prefix)
		[ $# -ge 2 ] || die "--prefix needs a directory"
		prefix=$2
		[ -n "$prefix" ] || die "--prefix must not be empty"
		shift 2
		;;
	--prefix=*)
		prefix=${1#--prefix=}
		[ -n "$prefix" ] || die "--prefix must not be empty"
		shift
		;;
	--dry-run)
		dry_run=1
		shift
		;;
	--command-only)
		command_only=1
		shift
		;;
	-h | --help)
		usage
		exit 0
		;;
	*) die "unknown option: $1 (see --help)" ;;
	esac
done

case "${HOME:-}" in
/*) ;;
*) die "HOME must be an absolute path" ;;
esac
command -v sha256sum >/dev/null 2>&1 || die "'sha256sum' is missing (coreutils)"
case "${XDG_STATE_HOME:-}" in
/*) state="$XDG_STATE_HOME/nap-vm" ;;
*) state="$HOME/.local/state/nap-vm" ;;
esac
record="$state/install-record"
[ -f "$record" ] || {
	echo "Nothing to do: no install record at $record (install.sh did not install nap-vm for this user)."
	exit 0
}
recorded_prefix=$(sed -n 's/^prefix=//p' "$record" | head -n 1)
case "$recorded_prefix" in
/?*) ;;
*) die "the install record has no valid prefix; not touching anything" ;;
esac
if [ -n "$prefix" ] && [ "${prefix%/}" != "$recorded_prefix" ]; then
	die "nap-vm was installed with --prefix '$recorded_prefix', not '$prefix'; nothing removed"
fi
prefix=$recorded_prefix

if [ "$command_only" = 0 ] && [ -f "$state/owned.json" ]; then
	die "the VM integration is still installed: run 'nap-vm uninstall' (it ends by running this script), or pass --command-only"
fi

bundle="$prefix/share/nap-vm/bundle"
left=0
tab=$(printf '\t')
while IFS="$tab" read -r h p; do
	case "$h" in prefix=* | '') continue ;; esac
	# Only paths install.sh can have written: the bundle and the one command.
	case "$p" in
	"$bundle"/* | "$prefix/bin/nap-vm") ;;
	*)
		printf 'left %s: outside what install.sh writes\n' "$p"
		left=$((left + 1))
		continue
		;;
	esac
	if [ -L "$p" ] || { [ -e "$p" ] && [ ! -f "$p" ]; }; then
		printf 'left %s: not a regular file install.sh wrote\n' "$p"
		left=$((left + 1))
	elif [ ! -e "$p" ]; then
		:
	elif [ "$(sha256sum <"$p" | cut -d' ' -f1)" != "$h" ]; then
		printf 'left %s: changed since install.sh wrote it\n' "$p"
		left=$((left + 1))
	elif [ "$dry_run" = 1 ]; then
		printf 'would remove %s\n' "$p"
	else
		rm -f "$p"
	fi
done <"$record"

if [ "$dry_run" = 1 ]; then
	printf 'would remove empty directories below %s and the record %s\n' "$bundle" "$record"
	exit 0
fi

# Empty directories inside the bundle, deepest first; then the bundle itself.
if [ -d "$bundle" ] && [ ! -L "$bundle" ]; then
	find "$bundle" -depth -type d -exec rmdir {} \; 2>/dev/null || true
fi
rmdir "$prefix/share/nap-vm" 2>/dev/null || true
rm -f "$record"
rmdir "$state" 2>/dev/null || true
if [ "$left" -gt 0 ]; then
	printf 'nap-vm command removed; %d file(s) left in place (listed above).\n' "$left"
else
	echo "nap-vm command removed."
fi
