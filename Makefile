# Convenience targets; install.sh / uninstall.sh and the nap-vm CLI do the real work.
SH_SCRIPTS = install.sh uninstall.sh tests/smoke-quickstart.sh tests/containers.sh \
             tests/ci-deps.sh tools/release.sh
PYTHON ?= python3

.PHONY: lint lint-sh lint-py test smoke cargo-test check containers manifest release-check brand-scan

lint: lint-sh lint-py

lint-sh:
	@command -v shellcheck >/dev/null 2>&1 || { echo "lint: shellcheck is not installed (required)"; exit 1; }
	shellcheck -s sh -S style $(SH_SCRIPTS)

lint-py:
	ruff check src tests tools libexec/nap-vm
	ruff format --check src tests tools

test:
	$(PYTHON) -m pytest -q

smoke:
	sh tests/smoke-quickstart.sh

# The window daemon and the protocol build on Linux; the guest agent needs the
# x86_64-pc-windows-gnu target (CI builds it).
cargo-test:
	cargo test --workspace

check: lint test smoke

containers:
	sh tests/containers.sh

manifest:
	$(PYTHON) -I tools/gen_manifest.py > MANIFEST

# The Not A Phase Audio brand scan (lives in the site repo) with this repo's rules and
# allow list (tools/brand-scan.toml); strict over every file, tracked or not.
BRAND_SCAN ?= ../../site/tools/brand-scan/brand_scan.py
brand-scan:
	@test -f "$(BRAND_SCAN)" || { echo "brand-scan: set BRAND_SCAN=<path to brand_scan.py>"; exit 2; }
	$(PYTHON) -I "$(BRAND_SCAN)" --rules tools/brand-scan.toml --dir .

# Fails while the article link (ARTICLE_URL) is still a placeholder.
release-check:
	sh tools/release.sh check
