# nap-vm OEM payload

Files in this directory are staged onto the unattended-install media
(`nap-vm install --iso …`, see `src/nap_vm/vm/install.py`) and run from the
`NAP_VM` CD at first logon.

| File | Purpose |
|------|---------|
| `vm-firstlogon.ps1` | One-shot first-logon configurator (drivers, MttVDD display, firewall, power plan, telemetry lockdown, Defender exclusion, agent install). Idempotent, runs elevated from the media. |
| `install-agent.ps1` | Installs/restarts the Rust guest agent: hands off to `agent-restart.ps1` in a detached process so the exec that triggered the install returns before the agent stops. |
| `agent-restart.ps1` | Stop → copy → re-register the `NapVmAgent` scheduled task → start. Also opens the firewall port. |
| `vdd-install.ps1` | Installs the signed MttVDD virtual display driver from the media. |
| `virtiofs-setup.ps1` | virtiofs shares: WinFsp (`winfsp.msi` on the media), `virtiofs.exe`, WinFsp launcher registration, boot task `NapVmShares`. Also sent by `nap-vm vm start` to apply the configured drive letters. |
