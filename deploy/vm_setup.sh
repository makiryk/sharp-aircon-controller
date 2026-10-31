#!/bin/bash
# OCI の Ubuntu 24.04 VM を sharp-aircon-controller 用に整える（何度実行してもよい）。
# 使い方: scp deploy/vm_setup.sh oci-aircon:/tmp/ && ssh oci-aircon sudo bash /tmp/vm_setup.sh
#（Windows の PowerShell からパイプで渡すと改行が CRLF になって壊れるため、ファイルで送る）
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
LOGIN_USER="${SUDO_USER:-ubuntu}"

echo "== apt"
apt-get update -q
apt-get -y -q -o Dpkg::Options::=--force-confold upgrade
apt-get -y -q install strongswan-swanctl charon-systemd iptables-persistent curl

echo "== swap（メモリ 2GB 未満のときだけ）"
if [ "$(awk '/MemTotal/{print $2}' /proc/meminfo)" -lt 2000000 ] && [ ! -f /swapfile ]; then
    fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
    echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

echo "== Docker"
if ! command -v docker >/dev/null; then
    curl -fsSL https://get.docker.com | sh
fi
usermod -aG docker "$LOGIN_USER"
systemctl enable --now docker

echo "== Tailscale（ログインは別途 tailscale up。--accept-routes は付けない）"
if ! command -v tailscale >/dev/null; then
    curl -fsSL https://tailscale.com/install.sh | sh
fi
# tailnet の DNS（Pi-hole など自宅の機器）が落ちていると VM の名前解決が全部止まり、
# docker build もできなくなる（2026-11-01 に発生）。VM は OCI の DNS だけを使う。
tailscale set --accept-dns=false 2>/dev/null || true

echo "== iptables（OCI のイメージは 22 以外を REJECT するので、IKE と ESP を REJECT の前に入れる）"
allow() {
    if ! iptables -C INPUT "$@" -j ACCEPT 2>/dev/null; then
        pos=$(iptables -L INPUT --line-numbers -n | awk '$2=="REJECT"{print $1; exit}')
        iptables -I INPUT "${pos:-1}" "$@" -j ACCEPT
    fi
}
allow -p udp --dport 500
allow -p udp --dport 4500
allow -p esp
netfilter-persistent save

echo "== strongSwan"
systemctl enable --now strongswan
echo "done"
