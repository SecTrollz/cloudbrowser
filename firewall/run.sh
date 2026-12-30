#!/bin/sh
# Customer browsers (10.213.0.0/16) may reach the internet, not this server,
# its local network, other containers, or a cloud provider's metadata address.
# Re-applied every 30 seconds, because restarting Docker can drop the rules.
FROM=10.213.0.0/16
# The gateway's address on every browser network: the 14th of each /28.
# Browsers can't take it, they have no right to change their address.
GATEWAY=10.213.0.14/255.255.0.15

ipt=iptables
if ! iptables -S DOCKER-USER >/dev/null 2>&1 && iptables-legacy -S DOCKER-USER >/dev/null 2>&1; then
  ipt=iptables-legacy
fi

# First run puts our own chain in place; after that the rules inside it never change.
apply() {
  chain=$1; shift
  $ipt -N "$chain" 2>/dev/null
  $ipt -F "$chain" &&
  $ipt -A "$chain" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN &&
  $ipt -A "$chain" -s $GATEWAY -j RETURN || return 1
  for to in "$@"; do $ipt -A "$chain" -d "$to" -j DROP || return 1; done
}
hook() { $ipt -C "$2" -s $FROM -j "$1" 2>/dev/null || $ipt -I "$2" -s $FROM -j "$1"; }

ready=
while true; do
  if [ -z "$ready" ] || ! $ipt -S TOAST-FWD >/dev/null 2>&1 || ! $ipt -S TOAST-IN >/dev/null 2>&1; then
    apply TOAST-FWD 0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12 192.168.0.0/16 224.0.0.0/3 &&
    apply TOAST-IN 0.0.0.0/0 && ready=1
  fi
  if [ -n "$ready" ] && hook TOAST-FWD DOCKER-USER && hook TOAST-IN INPUT; then touch /tmp/ok; else rm -f /tmp/ok; ready=; fi
  sleep 30
done
