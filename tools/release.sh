#!/bin/sh
# Release check: what must be filled in before nap-vm is published.
#   ARTICLE_URL   README.md, the article link (required: the check fails while it is left)
#   CLAP rack     src/nap_vm/rack.py RACK_URL/RACK_SHA256 (optional: empty = the
#                 rack option says "not available yet"; listed, not a failure)
#
#   sh tools/release.sh check              fail while a required placeholder is left
#   sh tools/release.sh set ARTICLE_URL=https://...   fill in the article link, once
set -eu

repo=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
me="release.sh"

leftovers() {
	(cd "$repo" && grep -rnw --exclude-dir=.git --exclude-dir=target -e ARTICLE_URL . |
		grep -v -e '^\./tools/release\.sh:' -e '^\./Makefile:' -e '^\./CONTRIBUTING\.md:' \
			-e '^\./CHANGELOG\.md:' -e '^\./tests/' | sed 's#^\./#  #') || true
}

# Replace a literal token in one file (no regex or & surprises), atomically.
replace() { # file token value
	tmp=$(mktemp "$1.XXXXXX")
	TOKEN=$2 VALUE=$3 awk '{
        line = $0; out = ""
        while ((i = index(line, ENVIRON["TOKEN"])) > 0) {
            out = out substr(line, 1, i - 1) ENVIRON["VALUE"]; line = substr(line, i + length(ENVIRON["TOKEN"]))
        }
        print out line }' "$1" >"$tmp"
	chmod 644 "$tmp"
	mv -f -- "$tmp" "$1"
}

case ${1:-} in
check)
	if grep -q '^RACK_URL = ""' "$repo/src/nap_vm/rack.py"; then
		echo "$me: note: the CLAP rack has no release asset yet (option ships as 'not available yet')"
	fi
	left=$(leftovers)
	if [ -n "$left" ]; then
		echo "$me: release placeholders are still in:"
		printf '%s\n' "$left"
		echo "Fill in the article link with: sh tools/release.sh set ARTICLE_URL=https://..."
		exit 1
	fi
	echo "$me: no placeholders left"
	;;
set)
	shift
	[ $# -eq 1 ] || {
		echo "$me: give ARTICLE_URL=https://..." >&2
		exit 2
	}
	case $1 in
	ARTICLE_URL=*) url=${1#ARTICLE_URL=} ;;
	*)
		echo "$me: unknown argument '$1'" >&2
		exit 2
		;;
	esac
	case $url in
	https://*[[:space:]\(\)\<\>]* | *[[:cntrl:]]*)
		echo "$me: ARTICLE_URL must not contain spaces, brackets or control characters" >&2
		exit 2
		;;
	https://?*) ;;
	*)
		echo "$me: ARTICLE_URL must start with https://" >&2
		exit 2
		;;
	esac
	grep -qw ARTICLE_URL "$repo/README.md" || {
		echo "$me: ARTICLE_URL was already filled in (README.md)" >&2
		exit 1
	}
	replace "$repo/README.md" ARTICLE_URL "$url"
	echo "README.md: article link -> $url"
	;;
*)
	sed -n '2,8s/^# \{0,1\}//p' "$0"
	exit 2
	;;
esac
