# Contributing

nap-vm has one job: a Windows VM for audio plugins that looks and feels like
Omarchy. Changes that keep it that small are welcome.

## Test environment

The suite runs with the Python standard library plus three pinned tools. The
reference environment (the one the test results in the release notes and CI
use):

```sh
python3 -m venv .venv                     # Python 3.11 or newer; 3.12 was used
.venv/bin/pip install -r requirements-dev.txt
PATH="$PWD/.venv/bin:$PATH" make lint test smoke
```

`make test` runs `python3 -m pytest -q` with whichever `python3` is first on
`PATH`, so put the venv first. Unix-socket tests use a short private folder in
`/tmp` (socket paths are limited to 107 bytes), and no test can reach your real
desktop notifications, so the suite runs from any checkout path. Every test
assumes an x86_64 host unless it says otherwise; the platform refusal has its
own tests. Also used: `shfmt` 3.15, Rust 1.100 (`cargo test`),
`desktop-file-validate` (desktop-file-utils), gitleaks 8.30.

## Before a pull request

```sh
make lint test smoke     # shellcheck, ruff, pytest, README quickstart in a temp HOME
make cargo-test          # window daemon and protocol (the agent needs the Windows target)
make containers          # optional: the same in Arch/Fedora/Ubuntu/Debian containers
make brand-scan BRAND_SCAN=/path/to/brand_scan.py   # rules: tools/brand-scan.toml
```

- Every file nap-vm writes goes through `nap_vm.owned` (never overwrite or
  delete what nap-vm did not write) and every command through `nap_vm.fx`
  (dry-run and the log).
- Everything that goes into Windows goes through `nap_vm.transfer` and
  `nap_vm.desktop.send.send_staged` (staged copy, SHA-256 checked in Windows
  before it runs); every download through `nap_vm.download` (pinned, HTTPS,
  bounded).
- A change to the host-agent wire format bumps `PROTO_VERSION`
  (`crates/nap-vm-proto`); the golden test says when.
- New files in `src/`, `data/`, `guest/` or `crates/`: run `make manifest`.
- No machine-specific values (paths, hostnames, hardware IDs, Windows
  editions). Everything configurable goes into `DEFAULTS_TOML` in
  `src/nap_vm/config.py` and `data/config.example` (a test keeps them equal).
- Claims in the README need a test or a real run behind them.

## Releasing

`make release-check` fails while the article link (`ARTICLE_URL` in the README)
is a placeholder; `sh tools/release.sh set ARTICLE_URL=https://...` fills it in.
A release that carries the CLAP rack sets `RACK_URL`/`RACK_SHA256` in
`src/nap_vm/rack.py`. Update `CHANGELOG.md` and the version in
`src/nap_vm/__init__.py` and `pyproject.toml`.
