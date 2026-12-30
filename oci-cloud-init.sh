#!/bin/bash
# ByteSwamp Cloud Browser: first boot on an Oracle Cloud server
# (Ubuntu 22.04+ or Oracle Linux 8+). Needs at least 4 GB of memory.
#
# Installs updates, Docker, swap, a firewall that allows only SSH, fail2ban and
# automatic security updates. The site needs no open ports: it's reached through
# Cloudflare Tunnel. Copying the files over and running setup is up to you.
#
# NOTE: This file uses cloud-init's "runcmd" via a bash heredoc approach.
# Paste the entire content into OCI's "Cloud-Init Script" field under
# "Advanced Options" when creating your instance.

# -- The actual script runs as root at first boot ---------------------

set -euo pipefail

LOG=/var/log/toast-browser-init.log
exec > >(tee -a "$LOG") 2>&1

echo "======================================================"
echo " Cloud Browser - OCI Cloud-Init Starting"
echo " $(date -u)"
echo "======================================================"

# ---------------------------------------------------------------------
# 0. Detect OS (Ubuntu vs Oracle Linux / RHEL)
# ---------------------------------------------------------------------
if [ -f /etc/os-release ]; then
  . /etc/os-release
  OS_ID="${ID}"          # ubuntu / ol / rhel / centos
  OS_VER="${VERSION_ID}" # 22.04 / 8 / 9 etc
else
  echo "ERROR: Cannot detect OS. Exiting."
  exit 1
fi

echo "Detected OS: ${OS_ID} ${OS_VER}"

# ---------------------------------------------------------------------
# 1. System update
# ---------------------------------------------------------------------
echo ">>> Step 1: System update"

if [[ "$OS_ID" == "ubuntu" ]]; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -y
  apt-get upgrade -y -o Dpkg::Options::="--force-confdef" -o Dpkg::Options::="--force-confold"
  apt-get install -y \
    ca-certificates \
    curl \
    gnupg \
    lsb-release \
    git \
    htop \
    vim \
    ufw \
    fail2ban \
    unattended-upgrades \
    apt-transport-https \
    software-properties-common \
    net-tools \
    jq \
    openssl

elif [[ "$OS_ID" == "ol" || "$OS_ID" == "rhel" || "$OS_ID" == "centos" || "$OS_ID" == "almalinux" ]]; then
  dnf update -y
  dnf install -y \
    ca-certificates \
    curl \
    gnupg2 \
    git \
    htop \
    vim \
    firewalld \
    fail2ban \
    net-tools \
    jq \
    openssl \
    dnf-automatic
fi

echo ">>> System update complete"

# ---------------------------------------------------------------------
# 2. Swap file - 2GB
#    OCI free tier RAM is shared with the OS. 6 browser containers
#    each using 300-600MB means swap is a safety net, not optional.
# ---------------------------------------------------------------------
echo ">>> Step 2: Creating 2GB swap"

SWAPFILE=/swapfile
if [ ! -f "$SWAPFILE" ]; then
  fallocate -l 2G "$SWAPFILE" || dd if=/dev/zero of="$SWAPFILE" bs=1M count=2048
  chmod 600 "$SWAPFILE"
  mkswap "$SWAPFILE"
  swapon "$SWAPFILE"
  echo "$SWAPFILE none swap sw 0 0" >> /etc/fstab
  echo "vm.swappiness=10"  >> /etc/sysctl.d/99-toast.conf
  echo "vm.vfs_cache_pressure=50" >> /etc/sysctl.d/99-toast.conf
  sysctl -p /etc/sysctl.d/99-toast.conf
  echo ">>> Swap created: $(swapon --show)"
else
  echo ">>> Swap already exists, skipping"
fi

# ---------------------------------------------------------------------
# 3. Install Docker CE
# ---------------------------------------------------------------------
echo ">>> Step 3: Installing Docker CE"

if command -v docker &>/dev/null; then
  echo ">>> Docker already installed: $(docker --version)"
else

  if [[ "$OS_ID" == "ubuntu" ]]; then
    # Add Docker's official GPG key
    install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg \
      | gpg --dearmor -o /etc/apt/keyrings/docker.gpg
    chmod a+r /etc/apt/keyrings/docker.gpg

    # Add Docker repo
    echo \
      "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] \
      https://download.docker.com/linux/ubuntu \
      $(lsb_release -cs) stable" \
      > /etc/apt/sources.list.d/docker.list

    apt-get update -y
    apt-get install -y \
      docker-ce \
      docker-ce-cli \
      containerd.io \
      docker-buildx-plugin \
      docker-compose-plugin

  elif [[ "$OS_ID" == "ol" || "$OS_ID" == "rhel" || "$OS_ID" == "centos" || "$OS_ID" == "almalinux" ]]; then
    # Oracle Linux / RHEL family
    dnf config-manager --add-repo https://download.docker.com/linux/rhel/docker-ce.repo 2>/dev/null || \
    dnf config-manager --add-repo https://download.docker.com/linux/centos/docker-ce.repo
    dnf install -y \
      docker-ce \
      docker-ce-cli \
      containerd.io \
      docker-buildx-plugin \
      docker-compose-plugin
  fi

fi

# Enable + start Docker
systemctl enable docker
systemctl start docker

echo ">>> Docker installed: $(docker --version)"
echo ">>> Docker Compose: $(docker compose version)"

# ---------------------------------------------------------------------
# 4. Docker daemon tuning
#    - log rotation (containers log to json, unbounded by default)
#    - live-restore (containers survive daemon restart)
#    - no-new-privileges by default
# ---------------------------------------------------------------------
echo ">>> Step 4: Tuning Docker daemon"

mkdir -p /etc/docker
cat > /etc/docker/daemon.json << 'DOCKERD'
{
  "log-driver": "json-file",
  "log-opts": {
    "max-size": "10m",
    "max-file": "3"
  },
  "live-restore": true,
  "userland-proxy": false,
  "no-new-privileges": true,
  "storage-driver": "overlay2"
}
DOCKERD

systemctl reload docker || systemctl restart docker
echo ">>> Docker daemon configured"

# ---------------------------------------------------------------------
# 5. Create deploy user
#    Running everything as root is bad practice.
#    'toast' user owns the app and is in the docker group.
# ---------------------------------------------------------------------
echo ">>> Step 5: Creating deploy user 'toast'"

if ! id "toast" &>/dev/null; then
  useradd -m -s /bin/bash toast
  usermod -aG docker toast
  echo ">>> User 'toast' created and added to docker group"
else
  usermod -aG docker toast
  echo ">>> User 'toast' already exists, ensured docker group membership"
fi

# No other user joins the docker group: it is as powerful as root.

# ---------------------------------------------------------------------
# 6. Firewall configuration
#    OCI has TWO layers of firewalling:
#      a) OCI Security Lists / NSGs (cloud-level, configure in Console)
#      b) OS-level firewall (iptables / ufw / firewalld)
#
#    Only SSH is let in.
# ---------------------------------------------------------------------
echo ">>> Step 6: Configuring firewall"

if [[ "$OS_ID" == "ubuntu" ]]; then
  # UFW setup
  ufw --force reset
  ufw default deny incoming
  ufw default allow outgoing
  ufw allow 22/tcp   comment "SSH"
  # Containers get no way in either, except saved profiles to handibot's proxy.
  ufw allow in from 172.20.0.8/29 to 172.20.0.1 port 8889:8893 proto tcp
  ufw --force enable
  echo ">>> UFW configured"

elif [[ "$OS_ID" == "ol" || "$OS_ID" == "rhel" || "$OS_ID" == "centos" || "$OS_ID" == "almalinux" ]]; then
  # Use firewalld for clean rule management
  systemctl enable firewalld
  systemctl start firewalld
  firewall-cmd --permanent --add-service=ssh
  firewall-cmd --reload
  echo ">>> firewalld configured"
fi

# ---------------------------------------------------------------------
# 7. Kernel tuning for container workloads
# ---------------------------------------------------------------------
echo ">>> Step 7: Kernel / sysctl tuning"

cat > /etc/sysctl.d/99-toast-containers.conf << 'SYSCTL'
# Allow more simultaneous connections (browser containers open many)
net.core.somaxconn = 65535
net.ipv4.tcp_max_syn_backlog = 65535

# Increase file descriptor limits for KasmVNC streaming
fs.file-max = 1000000

# IP forwarding required for Docker networking
net.ipv4.ip_forward = 1

# Reduce TIME_WAIT - KasmVNC opens many short-lived connections
net.ipv4.tcp_tw_reuse = 1
net.ipv4.tcp_fin_timeout = 15

# Shared memory - required for browser containers (shm_size: 512m)
kernel.shmmax = 536870912
kernel.shmall = 131072

# Make kernel bugs harder to use from inside a container
kernel.kptr_restrict = 2
kernel.dmesg_restrict = 1
kernel.unprivileged_bpf_disabled = 1
kernel.yama.ptrace_scope = 1
net.core.bpf_jit_harden = 2
fs.protected_fifos = 2
fs.protected_regular = 2
net.ipv4.conf.all.accept_redirects = 0
net.ipv4.conf.all.send_redirects = 0
net.ipv4.conf.all.accept_source_route = 0
net.ipv6.conf.all.accept_redirects = 0
SYSCTL

sysctl -p /etc/sysctl.d/99-toast-containers.conf
echo ">>> sysctl tuned"

# ---------------------------------------------------------------------
# 8. System limits - open files / processes for Docker + KasmVNC
# ---------------------------------------------------------------------
echo ">>> Step 8: System limits"

cat > /etc/security/limits.d/99-toast.conf << 'LIMITS'
*         soft  nofile    100000
*         hard  nofile    100000
root      soft  nofile    100000
root      hard  nofile    100000
toast     soft  nofile    100000
toast     hard  nofile    100000
LIMITS

# systemd unit override for Docker
mkdir -p /etc/systemd/system/docker.service.d
cat > /etc/systemd/system/docker.service.d/limits.conf << 'DLIMITS'
[Service]
LimitNOFILE=1048576
LimitNPROC=infinity
LimitCORE=0
DLIMITS

systemctl daemon-reload
systemctl restart docker
echo ">>> System limits configured"

# ---------------------------------------------------------------------
# 9. Fail2ban - basic SSH brute force protection
# ---------------------------------------------------------------------
echo ">>> Step 9: Configuring fail2ban"

cat > /etc/fail2ban/jail.local << 'F2B'
[DEFAULT]
bantime  = 1h
findtime = 10m
maxretry = 5
backend  = systemd

[sshd]
enabled = true
port    = ssh
logpath = %(sshd_log)s
F2B

systemctl enable fail2ban
systemctl start fail2ban || systemctl restart fail2ban
echo ">>> fail2ban enabled"

# ---------------------------------------------------------------------
# 10. Unattended security upgrades
# ---------------------------------------------------------------------
echo ">>> Step 10: Unattended security upgrades"

if [[ "$OS_ID" == "ubuntu" ]]; then
  cat > /etc/apt/apt.conf.d/20auto-upgrades << 'AU'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
APT::Periodic::AutocleanInterval "7";
AU

elif [[ "$OS_ID" == "ol" || "$OS_ID" == "rhel" || "$OS_ID" == "centos" || "$OS_ID" == "almalinux" ]]; then
  sed -i 's/^apply_updates.*/apply_updates = yes/' /etc/dnf/automatic.conf 2>/dev/null || true
  systemctl enable dnf-automatic.timer 2>/dev/null || true
fi

echo ">>> Auto security updates configured"

# ---------------------------------------------------------------------
# 11. Clone Cloud Browser repository
#     Clones into /opt/cloudbrowser, owned by the toast user
# ---------------------------------------------------------------------
echo ">>> Step 11: Setting up Cloud Browser directory"

toast_DIR=/opt/cloudbrowser

mkdir -p "$toast_DIR"
chown toast:toast "$toast_DIR"

# If you have a git repo, uncomment and replace URL:
# su - toast -c "git clone https://github.com/YOUR_USER/cloudbrowser.git $toast_DIR"

chown -R toast:toast "$toast_DIR"

# Create a README for the toast user
cat > "$toast_DIR/READY.txt" << 'READY'
Cloud Browser - OCI Instance Ready
===================================

This instance has been configured with:
  - Docker CE (latest)
  - Docker Compose v2 plugin
  - 2GB swap
  - Firewall (only port 22 open)
  - Kernel tuning for container workloads
  - fail2ban SSH protection
  - Auto security updates

NEXT STEPS:
-----------
1. Copy your Cloud Browser files to this directory:
     scp -r ./cloudbrowser/* toast@YOUR_IP:/opt/cloudbrowser/

2. Run setup:
     chmod +x setup.sh toast.sh
     ./setup.sh

3. To put it online, follow "Putting it on the internet" in README.md.
   Don't open any ports for it.

READY

chown toast:toast "$toast_DIR/READY.txt"
echo ">>> Cloud Browser directory ready at $toast_DIR"

# ---------------------------------------------------------------------
# 12. Pull KasmVNC images in background
#     Pulls while you're logging in and configuring - saves time.
#     Runs as a systemd oneshot so it doesn't block boot.
# ---------------------------------------------------------------------
echo ">>> Step 12: Scheduling background image pull"

cat > /etc/systemd/system/toast-image-pull.service << 'UNIT'
[Unit]
Description=Cloud Browser - Pre-pull KasmVNC images
After=docker.service network-online.target
Wants=network-online.target
ConditionPathExists=!/var/lib/toast-images-pulled

[Service]
Type=oneshot
RemainAfterExit=yes
User=root
ExecStart=/bin/bash -c '\
  for img in \
    "kasmweb/chrome:1.18.0-rolling-weekly" \
    "kasmweb/firefox:1.18.0-rolling-weekly" \
    "kasmweb/chromium:1.18.0-rolling-weekly" \
    "kasmweb/tor-browser:1.18.0-rolling-weekly"; do \
      echo "Pulling $img..." >> /var/log/toast-pull.log 2>&1; \
      docker pull "$img" >> /var/log/toast-pull.log 2>&1 || true; \
  done; \
  touch /var/lib/toast-images-pulled; \
  echo "All images pulled at $(date)" >> /var/log/toast-pull.log'
TimeoutStartSec=900
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable toast-image-pull.service
systemctl start toast-image-pull.service &   # background - don't block boot
echo ">>> Image pre-pull started in background (check: journalctl -u toast-image-pull -f)"

# ---------------------------------------------------------------------
# 13. Set hostname
# ---------------------------------------------------------------------
echo ">>> Step 13: Setting hostname"
hostnamectl set-hostname toast-browser 2>/dev/null || hostname toast-browser
echo ">>> Hostname set to toast-browser"

# ---------------------------------------------------------------------
# 14. SSH hardening (optional but recommended)
# ---------------------------------------------------------------------
echo ">>> Step 14: SSH hardening"

# A file of its own, read before the others: cloud images ship one that would
# otherwise win over /etc/ssh/sshd_config.
mkdir -p /etc/ssh/sshd_config.d
cat > /etc/ssh/sshd_config.d/00-cloudbrowser.conf << 'SSHD'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
X11Forwarding no
MaxAuthTries 3
LoginGraceTime 30
ClientAliveInterval 60
ClientAliveCountMax 3
SSHD
grep -q '^Include /etc/ssh/sshd_config.d/' /etc/ssh/sshd_config || \
  sed -i '1i Include /etc/ssh/sshd_config.d/*.conf' /etc/ssh/sshd_config

mkdir -p /run/sshd
sshd -t
systemctl reload sshd || systemctl reload ssh
echo ">>> SSH hardened (key-only, no root login)"

# ---------------------------------------------------------------------
# 15. Final summary
# ---------------------------------------------------------------------
echo ""
echo "======================================================"
echo " Cloud Browser OCI Init - COMPLETE"
echo " $(date -u)"
echo "======================================================"
echo ""
echo " OS:           ${OS_ID} ${OS_VER}"
echo " Docker:       $(docker --version)"
echo " Compose:      $(docker compose version)"
echo " Swap:         $(swapon --show --noheadings | awk '{print $3}')"
echo " Firewall:     active (only 22 open)"
echo " App dir:      /opt/cloudbrowser"
echo " Pull log:     /var/log/toast-pull.log"
echo " Init log:     /var/log/toast-browser-init.log"
echo ""
echo " NEXT: scp your files, then ./setup.sh"
echo " See:  /opt/cloudbrowser/READY.txt"
echo "======================================================"
