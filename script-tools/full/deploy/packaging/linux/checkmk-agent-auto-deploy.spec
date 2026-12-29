# SPDX-License-Identifier: GPL-2.0-only
# Version must match build.sh VERSION and debian/control Version.

# Fallbacks for build hosts without systemd-rpm-macros.
%{!?systemd_post:%global systemd_post() /bin/true}
%{!?systemd_preun:%global systemd_preun() /bin/true}
%{!?systemd_postun:%global systemd_postun() /bin/true}
%{!?_unitdir:%global _unitdir /usr/lib/systemd/system}

Name:           checkmk-agent-auto-deploy
Version:        0.2.0
Release:        1
Summary:        Non-interactive Checkmk agent, local checks and documentary inventory deploy
License:        GPL-2.0-only
BuildArch:      noarch
Source0:        %{name}-%{version}.tar.gz
Requires:       python3

%description
Installs the Checkmk Linux agent package when missing, deploys the repository
Checkmk local check scripts, and installs the documentary hardware/software
inventory plugins, collector, schedule timer and configuration. No FRPC support.

%prep
%setup -q

%build
# Nothing to build.

%install
install -d -m 0755 %{buildroot}/usr/local/bin
install -m 0755 payload/usr/local/bin/checkmk-agent-auto-deploy %{buildroot}/usr/local/bin/checkmk-agent-auto-deploy
install -m 0755 payload/usr/local/bin/documentary-inventory-schedule %{buildroot}/usr/local/bin/documentary-inventory-schedule
install -d -m 0755 %{buildroot}/usr/local/lib/checkmk-agent-auto-deploy
install -m 0644 payload/usr/local/lib/checkmk-agent-auto-deploy/auto-deploy-checks.py %{buildroot}/usr/local/lib/checkmk-agent-auto-deploy/auto-deploy-checks.py
install -d -m 0755 %{buildroot}/usr/local/lib/documentary-inventory
install -m 0755 payload/usr/local/lib/documentary-inventory/documentary_inventory_linux.sh %{buildroot}/usr/local/lib/documentary-inventory/documentary_inventory_linux.sh
install -m 0755 payload/usr/local/lib/documentary-inventory/collect.sh %{buildroot}/usr/local/lib/documentary-inventory/collect.sh
install -m 0755 payload/usr/local/lib/documentary-inventory/schedule.sh %{buildroot}/usr/local/lib/documentary-inventory/schedule.sh
install -d -m 0755 %{buildroot}/usr/lib/check_mk_agent/plugins
install -m 0755 payload/usr/lib/check_mk_agent/plugins/documentary_services %{buildroot}/usr/lib/check_mk_agent/plugins/documentary_services
install -m 0755 payload/usr/lib/check_mk_agent/plugins/mk_inventory %{buildroot}/usr/lib/check_mk_agent/plugins/mk_inventory
install -m 0755 payload/usr/lib/check_mk_agent/plugins/documentary_inventory_json %{buildroot}/usr/lib/check_mk_agent/plugins/documentary_inventory_json
install -d -m 0755 %{buildroot}/etc/check_mk
install -m 0644 payload/etc/checkmk-agent-auto-deploy.conf %{buildroot}/etc/checkmk-agent-auto-deploy.conf
install -m 0644 payload/etc/check_mk/documentary_services.cfg %{buildroot}/etc/check_mk/documentary_services.cfg
install -m 0644 payload/etc/check_mk/mk_inventory.cfg %{buildroot}/etc/check_mk/mk_inventory.cfg
install -m 0644 payload/etc/documentary-inventory-agent.conf %{buildroot}/etc/documentary-inventory-agent.conf
install -d -m 0755 %{buildroot}%{_unitdir}
install -m 0644 payload/systemd/documentary-inventory-collect.service %{buildroot}%{_unitdir}/documentary-inventory-collect.service
install -m 0644 payload/systemd/documentary-inventory-collect.timer %{buildroot}%{_unitdir}/documentary-inventory-collect.timer

%post
LOG=/var/log/checkmk-agent-auto-deploy.log
mkdir -p /var/log
touch "$LOG"
chmod 0644 "$LOG"
if [ -x /usr/local/bin/checkmk-agent-auto-deploy ]; then
    if command -v timeout >/dev/null 2>&1; then
        timeout 300 /usr/local/bin/checkmk-agent-auto-deploy install >> "$LOG" 2>&1 || :
    else
        /usr/local/bin/checkmk-agent-auto-deploy install >> "$LOG" 2>&1 || :
    fi
fi
install -d -m 0755 /var/lib/check_mk_agent/documentary_services
install -d -m 0755 /var/lib/documentary-inventory
%systemd_post documentary-inventory-collect.timer
if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
    if [ "$1" -eq 1 ]; then
        systemctl enable --now documentary-inventory-collect.timer >/dev/null 2>&1 || :
    elif [ "$1" -gt 1 ]; then
        systemctl try-restart documentary-inventory-collect.timer >/dev/null 2>&1 || :
    fi
fi

%preun
%systemd_preun documentary-inventory-collect.timer

%postun
%systemd_postun documentary-inventory-collect.timer
if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
    systemctl daemon-reload >/dev/null 2>&1 || :
fi

%files
%dir /usr/local/lib/checkmk-agent-auto-deploy
%dir /usr/local/lib/documentary-inventory
%dir /usr/lib/check_mk_agent
%dir /usr/lib/check_mk_agent/plugins
%dir /etc/check_mk
%attr(0755,root,root) /usr/local/bin/checkmk-agent-auto-deploy
%attr(0755,root,root) /usr/local/bin/documentary-inventory-schedule
%attr(0644,root,root) /usr/local/lib/checkmk-agent-auto-deploy/auto-deploy-checks.py
%attr(0755,root,root) /usr/local/lib/documentary-inventory/documentary_inventory_linux.sh
%attr(0755,root,root) /usr/local/lib/documentary-inventory/collect.sh
%attr(0755,root,root) /usr/local/lib/documentary-inventory/schedule.sh
%attr(0755,root,root) /usr/lib/check_mk_agent/plugins/documentary_services
%attr(0755,root,root) /usr/lib/check_mk_agent/plugins/mk_inventory
%attr(0755,root,root) /usr/lib/check_mk_agent/plugins/documentary_inventory_json
%config(noreplace) %attr(0644,root,root) /etc/checkmk-agent-auto-deploy.conf
%config(noreplace) %attr(0644,root,root) /etc/check_mk/documentary_services.cfg
%config(noreplace) %attr(0644,root,root) /etc/check_mk/mk_inventory.cfg
%config(noreplace) %attr(0644,root,root) /etc/documentary-inventory-agent.conf
%attr(0644,root,root) %{_unitdir}/documentary-inventory-collect.service
%attr(0644,root,root) %{_unitdir}/documentary-inventory-collect.timer
