#!/usr/bin/env bash
set -euo pipefail

# Install/configure the Linux-only DynBench egress guard. Run as root on a host
# with Docker and the squid package repositories configured.
if [ "$(id -u)" -ne 0 ]; then
  echo "run as root" >&2
  exit 2
fi

apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y squid

docker network inspect dynbench-egress >/dev/null 2>&1 || \
  docker network create --driver bridge --subnet 172.30.0.0/24 --gateway 172.30.0.1 dynbench-egress >/dev/null

ALLOWED_DOMAINS="${DYNBENCH_ALLOWED_DOMAINS:-.openai.com .anthropic.com .deepseek.com .docker.io .docker.com}"

cat >/etc/squid/conf.d/dynbench-allowlist.conf <<SQUID
http_port 172.17.0.1:18080
http_port 172.30.0.1:18080
acl dynbench_docker_net src 172.17.0.0/16
acl dynbench_egress_net src 172.30.0.0/24
acl dynbench_allowed dstdomain ${ALLOWED_DOMAINS}
http_access allow dynbench_docker_net dynbench_allowed
http_access allow dynbench_egress_net dynbench_allowed
http_access deny all
cache deny all
access_log stdio:/var/log/squid/dynbench-access.log
SQUID

# Do not leave the distro's unrestricted default listener enabled.
sed -i 's/^http_port 3128/#http_port 3128/' /etc/squid/squid.conf
squid -k parse
systemctl enable squid >/dev/null
systemctl restart squid

network_id="$(docker network inspect dynbench-egress -f '{{.Id}}')"
bridge="br-${network_id:0:12}"

iptables -C DOCKER-USER -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT 2>/dev/null || \
  iptables -I DOCKER-USER 1 -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
iptables -C DOCKER-USER -s 172.30.0.0/24 -d 172.30.0.1 -p tcp --dport 18080 -j ACCEPT 2>/dev/null || \
  iptables -I DOCKER-USER 2 -s 172.30.0.0/24 -d 172.30.0.1 -p tcp --dport 18080 -j ACCEPT
iptables -C DOCKER-USER -s 172.30.0.0/24 -j DROP 2>/dev/null || \
  iptables -I DOCKER-USER 3 -s 172.30.0.0/24 -j DROP
iptables -C INPUT -i "$bridge" -s 172.30.0.0/24 -d 172.30.0.1 -p tcp --dport 18080 -j ACCEPT 2>/dev/null || \
  iptables -I INPUT 1 -i "$bridge" -s 172.30.0.0/24 -d 172.30.0.1 -p tcp --dport 18080 -j ACCEPT
iptables -C INPUT -i "$bridge" -s 172.30.0.0/24 -j DROP 2>/dev/null || \
  iptables -I INPUT 2 -i "$bridge" -s 172.30.0.0/24 -j DROP

echo "DynBench allowlist proxy ready on 172.30.0.1:18080"
