#!/bin/sh
# Browsers may reach the internet, not this server, its local network, other
# containers, or a cloud provider's metadata address.
# Re-applied every 30 seconds, because restarting Docker can drop the rules.

# Throwaway browsers. The gateway joins each one's network as the 14th address
# of its /28. Browsers can't take it, they have no right to change their address.
SESSIONS=10.213.0.0/16
GATEWAY=10.213.0.14/255.255.0.15
# Saved profiles: .8 to .15 on their shared network. While handibot's proxy is
# on, they reach it on the server at these ports, and nothing else there.
PROFILES=172.20.0.8/29
HANDIBOT="-d 172.20.0.1 -p tcp --dport 8889:8893"
PRIVATE="0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12 192.168.0.0/16 224.0.0.0/3"

ipt=iptables
if ! iptables -S DOCKER-USER >/dev/null 2>&1 && iptables-legacy -S DOCKER-USER >/dev/null 2>&1; then
  ipt=iptables-legacy
fi

# First run puts our own chains in place; after that the rules inside them never change.
apply() {
  chain=$1; shift
  $ipt -N "$chain" 2>/dev/null
  $ipt -F "$chain" &&
  $ipt -A "$chain" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN &&
  $ipt -A "$chain" -s $GATEWAY -j RETURN &&
  $ipt -A "$chain" -s $PROFILES $HANDIBOT -j RETURN || return 1
  for to in "$@"; do $ipt -A "$chain" -d "$to" -j DROP || return 1; done
}
hook() { $ipt -C "$2" -s "$3" -j "$1" 2>/dev/null || $ipt -I "$2" -s "$3" -j "$1"; }

ready=
while true; do
  if [ -z "$ready" ] || ! $ipt -S TOAST-FWD >/dev/null 2>&1 || ! $ipt -S TOAST-IN >/dev/null 2>&1; then
    apply TOAST-FWD $PRIVATE && apply TOAST-IN 0.0.0.0/0 && ready=1
  fi
  ok=$ready
  for from in $SESSIONS $PROFILES; do
    [ -n "$ok" ] && hook TOAST-FWD DOCKER-USER $from && hook TOAST-IN INPUT $from || ok=
  done
  if [ -n "$ok" ]; then touch /tmp/ok; else rm -f /tmp/ok; ready=; fi
  sleep 30
done
