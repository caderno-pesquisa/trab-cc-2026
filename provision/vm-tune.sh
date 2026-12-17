#!/usr/bin/env bash
set -euo pipefail
# Do not permanently disable security updates or break snap-installed tools.
# If update activity is a concern, schedule an approved maintenance window and
# record it in the campaign notes; this script only changes benchmark sysctls.

# nf_conntrack_max lives under /proc/sys/net/netfilter, which does not exist until the
# module is loaded. systemd-sysctl runs After=systemd-modules-load, but *before* Docker
# pulls conntrack in, so without this the sysctl.d entry below is skipped at every boot
# with "cannot stat" and the value silently reverts to the kernel default.
sudo tee /etc/modules-load.d/nf_conntrack.conf >/dev/null <<'EOF'
nf_conntrack
EOF
sudo modprobe nf_conntrack 2>/dev/null || true

sudo tee /etc/sysctl.d/99-bench.conf >/dev/null <<'EOF'
net.core.somaxconn = 65535
net.ipv4.tcp_tw_reuse = 1
net.ipv4.ip_local_port_range = 1024 65535
net.netfilter.nf_conntrack_max = 1048576
EOF
sudo sysctl --system >/dev/null 2>&1

sudo tee /etc/security/limits.d/99-bench.conf >/dev/null <<'EOF'
* soft nofile 1048576
* hard nofile 1048576
EOF
echo "TUNE_DONE"
