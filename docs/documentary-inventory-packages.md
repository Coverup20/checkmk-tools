# Documentary inventory packages and executables

Inventory of installers, packages and executables for the documentary HW/SW
inventory and local check deployment. All paths are relative to the repository
root unless stated otherwise.

## Windows

- Package: `script-checkmk/full/packaging/windows/dist/documentary-inventory-agent-setup.exe`
  (version 0.3.0, sha256 sidecar alongside).
- Native EXE-only installer with GUI for schedule day, time and every N months.
- Bundles `mk_inventory.exe` and `documentary_services.exe` and installs them in
  the Checkmk Windows agent plugins directory.
- Requires the Checkmk Windows agent service already installed.

## Linux

### Standalone documentary inventory agent

- `script-checkmk/full/packaging/linux/dist/documentary-inventory-agent_0.3.0_all.deb`
  and `.sha256`.
- `script-checkmk/full/packaging/linux/dist/documentary-inventory-agent-0.3.0-1.noarch.rpm`
  and `.sha256`.
- Installs Checkmk Linux agent plugins (`documentary_services`, `mk_inventory`),
  the documentary collector, schedule configuration, CLI and systemd timer.
- Does not install the Checkmk agent package itself.
- Repository installer: `script-checkmk/full/packaging/linux/install-documentary-inventory-agent.sh`.

### Checkmk agent auto-deploy package (no FRPC)

- Base version 0.1.0:
  - `script-tools/full/deploy/packaging/linux/dist/checkmk-agent-auto-deploy_0.1.0_all.deb`
    (sha256 `9e62d34f3b036f3ee08ea05ce754324e01b6ec8801cec7032311d1286845fe1b`).
  - `script-tools/full/deploy/packaging/linux/dist/checkmk-agent-auto-deploy-0.1.0-1.noarch.rpm`
    (sha256 `31363494219646d5e02810d286a67b39375ef1e79eb592850ec7b3c217f6cc44`).
- Combined version 0.2.0 (adds the documentary HW/SW inventory components):
  - `script-tools/full/deploy/packaging/linux/dist/checkmk-agent-auto-deploy_0.2.0_all.deb`
    (sha256 `05035a7562e777cd35fcf3447545124cafd9677fbdbdb3195eeee1eedea98725`).
  - `script-tools/full/deploy/packaging/linux/dist/checkmk-agent-auto-deploy-0.2.0-1.noarch.rpm`
    (sha256 `19e072cdbf1ece7c3979ac3dfc22ae2e797dff9ce3dbf02beaaf8783d9b4f34a`).
- Non-interactive wrapper: `/usr/local/bin/checkmk-agent-auto-deploy`
  (installed by the package; source `script-tools/full/deploy/packaging/linux/bin/checkmk-agent-auto-deploy`).
- Bundles `script-tools/full/deploy/auto-deploy-checks.py` (v2.1.0) at
  `/usr/local/lib/checkmk-agent-auto-deploy/auto-deploy-checks.py`.
- Configuration: `/etc/checkmk-agent-auto-deploy.conf` (package config template
  in `script-tools/full/deploy/packaging/linux/config/checkmk-agent-auto-deploy.conf`).
  Keys: `CMK_AGENTS_URL`, `INSTALL_AGENT`, `REINSTALL_AGENT`, `DEPLOY_SCRIPTS`.
- Installs the Checkmk Linux agent package from `CMK_AGENTS_URL` when missing,
  then deploys Checkmk local check scripts from the public repository.
- Combined 0.2.0 also installs:
  - plugins `documentary_services`, `mk_inventory`, `documentary_inventory_json`
    in `/usr/lib/check_mk_agent/plugins/`;
  - collector 0.1.2 with package `install_date` at
    `/usr/local/lib/documentary-inventory/documentary_inventory_linux.sh`;
  - `collect.sh`, `schedule.sh`, `documentary-inventory-schedule` CLI;
  - `/etc/documentary-inventory-agent.conf` and `/etc/check_mk/*.cfg`;
  - systemd units `documentary-inventory-collect.service` and `.timer`.
- No FRPC support; no local repository checkout is required.

## NethSecurity 8

- Package: `script-checkmk/full/packaging/nsec8/dist/documentary-inventory-agent-0.5.0.apk`
  and `.sha256`.
- Signed feed: `script-checkmk/full/packaging/nsec8/dist/feed-ecdsa/`
  (`documentary-inventory-agent-0.5.0.apk`, `packages.adb`,
  `documentary-inventory-feed-ecdsa.pem`); ECDSA P-256, RSA feed remains in
  `dist/feed/`.
- Installer: `script-checkmk/full/packaging/nsec8/install-documentary-inventory-agent.sh`
  (feed URL, key URL or local key, offline APK mode, dry-run).
- On-device keyless integration: agent plugin `documentary_inventory_json`
  exposes the collector snapshot as Checkmk agent section; the server reads it
  from the Checkmk agent cache into the direct-collection directory.

## Sources

- `script-checkmk/full/documentary_inventory_linux.sh` (0.1.2, Linux collector
  including `install_date` for dpkg and rpm packages).
- `script-checkmk/full/run_documentary_inventory.py` (0.2.2, monthly report
  runner with optional mail delivery through `/usr/bin/mail` GNU Mailutils and
  client label from `DOCUMENTARY_CLIENT`).
- `script-checkmk/full/check_documentary_inventory.py` (0.3.1, inventory
  exporter).
- `script-checkmk/full/documentary_inventory_pdf.py` (0.4.0, monochrome PDF
  renderer with host KPI strip, client name in the title and data-protection
  notice).
- `script-tools/full/deploy/auto-deploy-checks.py` (2.1.0, script deploy core).
- `script-tools/full/installation/install-checkmk-agent-linux.py` (full
  installer with optional repo and auto-sync; not used by these packages).

## Notes

- Mail recipient, Checkmk URLs and allowed IPs are deployment configuration and
  are not stored in the repository.
- The standalone Linux documentary package is retained for compatibility; the
  combined auto-deploy 0.2.0 package supersedes it for new Linux hosts.
