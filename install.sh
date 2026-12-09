#!/bin/sh
# install.sh: put the `nap-vm` command on this computer (user level, no sudo).
#
#   ./install.sh [--prefix DIR] [--dry-run] [--with-deps]
#
# Copies the files listed in MANIFEST to PREFIX/share/nap-vm/bundle and writes
# the command PREFIX/bin/nap-vm (PREFIX defaults to ~/.local). Every file it
# writes is recorded with its SHA-256 in ~/.local/state/nap-vm/install-record,
# so a second run changes nothing and uninstall.sh removes only what this
# script wrote and nobody changed since. A file that is already there and was
# not written by install.sh is never replaced: the install stops and says so.
# --with-deps then runs `nap-vm doctor --install-missing` (that step uses sudo
# for the distribution's package manager and says why before it does).
set -eu

usage() {
	sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
}

die() {
	printf 'install.sh: %s\n' "$*" >&2
	exit 1
}

prefix="${HOME:?HOME is not set}/.local"
dry_run=0
with_deps=0
while [ $# -gt 0 ]; do
	case "$1" in
	--prefix)
		[ $# -ge 2 ] || die "--prefix needs a directory"
		prefix=$2
		shift 2
		;;
	--prefix=*)
		prefix=${1#--prefix=}
		shift
		;;
	--dry-run)
		dry_run=1
		shift
		;;
	--with-deps)
		with_deps=1
		shift
		;;
	-h | --help)
		usage
		exit 0
		;;
	*) die "unknown option: $1 (see --help)" ;;
	esac
done

case "$HOME" in
/*) ;;
*) die "HOME must be an absolute path" ;;
esac
case "$prefix" in
/*) ;;
"") die "--prefix must not be empty" ;;
*) die "--prefix must be an absolute path, not '$prefix'" ;;
esac
case "$prefix" in
*'
'*) die "--prefix must not contain a newline" ;;
esac
prefix=${prefix%/}
[ -n "$prefix" ] || die "--prefix / is not allowed"

# What this needs, checked before anything is touched.
for tool in python3 sha256sum mkdir cp rm mv; do
	command -v "$tool" >/dev/null 2>&1 || die "'$tool' is missing; install it first (python3 3.11+, coreutils)"
done
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' ||
	die "python3 is $(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])'); nap-vm needs 3.11 or newer"

src=$(cd "$(dirname "$0")" && pwd -P)
[ -f "$src/MANIFEST" ] || die "MANIFEST not found next to install.sh ($src)"
case "${XDG_STATE_HOME:-}" in
/*) state="$XDG_STATE_HOME/nap-vm" ;;
*) state="$HOME/.local/state/nap-vm" ;;
esac
record="$state/install-record"
bundle="$prefix/share/nap-vm/bundle"
command_path="$prefix/bin/nap-vm"

if [ -f "$record" ]; then
	recorded_prefix=$(sed -n 's/^prefix=//p' "$record" | head -n 1)
	[ "$recorded_prefix" = "$prefix" ] ||
		die "nap-vm is already installed with --prefix '$recorded_prefix'; run its uninstall.sh first"
fi

sha() { sha256sum <"$1" | cut -d' ' -f1; }

# The hash install.sh recorded for a path, empty when it did not write it.
recorded() {
	[ -f "$record" ] || return 0
	awk -F '\t' -v p="$1" '$2 == p { print $1; exit }' "$record"
}

tmp_record=$(mktemp "${TMPDIR:-/tmp}/nap-vm-record.XXXXXX")
trap 'rm -f "$tmp_record" "$tmp_record.cmd"' EXIT INT TERM
printf 'prefix=%s\n' "$prefix" >"$tmp_record"

conflicts=0
changed=0

# place SOURCE DEST MODE PASS: PASS "check" only looks (and reports conflicts),
# PASS "apply" copies. Nothing is copied unless the whole check pass was clean.
place() {
	want=$(sha "$1")
	if [ -L "$2" ]; then
		[ "$4" = check ] && printf 'conflict: %s is a symlink nap-vm did not create\n' "$2" &&
			conflicts=$((conflicts + 1))
		return 0
	fi
	verb=create
	if [ -e "$2" ]; then
		have=$(sha "$2")
		was=$(recorded "$2")
		if [ -z "$was" ] || [ "$was" != "$have" ]; then
			if [ "$4" = check ]; then
				printf 'conflict: %s exists and was not written by install.sh (or was changed since)\n' "$2"
				conflicts=$((conflicts + 1))
			fi
			return 0
		fi
		if [ "$have" = "$want" ]; then
			[ "$4" = apply ] && printf '%s\t%s\n' "$want" "$2" >>"$tmp_record"
			return 0
		fi
		verb=update
	fi
	[ "$4" = check ] && return 0
	changed=$((changed + 1))
	printf '%s\t%s\n' "$want" "$2" >>"$tmp_record"
	if [ "$dry_run" = 1 ]; then
		printf 'would %s %s\n' "$verb" "$2"
		return 0
	fi
	mkdir -p "$(dirname "$2")"
	cp "$1" "$2.nap-vm-new"
	chmod "$3" "$2.nap-vm-new"
	mv -f "$2.nap-vm-new" "$2"
}

# The command: an absolute path to the bundle's Python entry point; -I keeps
# PYTHONPATH and the user site out, -B keeps .pyc files out of the bundle.
q() { printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"; }
{
	printf '#!/bin/sh\n'
	printf '# nap-vm command, written by install.sh; removed by uninstall.sh or nap-vm uninstall.\n'
	printf 'NAP_VM_SELF=%s\n' "$(q "$command_path")"
	printf 'export NAP_VM_SELF\n'
	printf 'exec python3 -I -B %s "$@"\n' "$(q "$bundle/libexec/nap-vm")"
} >"$tmp_record.cmd"

all() {
	while IFS= read -r rel; do
		case "$rel" in '' | '#'*) continue ;; esac
		[ -f "$src/$rel" ] || die "MANIFEST lists $rel, which is missing in $src"
		mode=644
		[ -x "$src/$rel" ] && mode=755
		place "$src/$rel" "$bundle/$rel" "$mode" "$1"
	done <"$src/MANIFEST"
	place "$tmp_record.cmd" "$command_path" 755 "$1"
}

all check
if [ "$conflicts" -gt 0 ]; then
	printf 'install.sh: %d conflict(s) above; nothing was changed. Move those files away and run it again.\n' \
		"$conflicts" >&2
	exit 1
fi
all apply

if [ "$dry_run" = 1 ]; then
	[ "$changed" -eq 0 ] && echo "nap-vm is installed and up to date: nothing would change."
	printf 'would record the installed files in %s\n' "$record"
	[ "$with_deps" = 1 ] && printf 'would run: %s doctor --install-missing\n' "$command_path"
	exit 0
fi

# Files from an older install that this version no longer has (unchanged ones only).
if [ -f "$record" ]; then
	awk -F '\t' 'NR == FNR { if (NF == 2) keep[$2] = 1; next } NF == 2 && !($2 in keep)' \
		"$tmp_record" "$record" | while IFS="$(printf '\t')" read -r h p; do
			if [ -f "$p" ] && [ ! -L "$p" ] && [ "$(sha "$p")" = "$h" ]; then
				rm -f "$p" && printf 'removed old %s\n' "$p"
			fi
		done
fi
mkdir -p "$state"
cp "$tmp_record" "$record"

if [ "$changed" -eq 0 ]; then
	echo "nap-vm is installed and up to date: nothing changed."
else
	printf 'Installed nap-vm to %s (%d file(s) written).\n' "$command_path" "$changed"
fi
case ":${PATH:-}:" in
*":$prefix/bin:"*) ;;
*) printf 'Note: %s is not on your PATH; run nap-vm as %s\n' "$prefix/bin" "$(q "$command_path")" ;;
esac
echo "Next: $(q "$command_path") doctor, then $(q "$command_path") install --iso /path/to/windows.iso"

if [ "$with_deps" = 1 ]; then
	"$command_path" doctor --install-missing
fi
