#!/bin/bash
# Give new TCP connections to the offsite NAS's Tailscale address BBR congestion
# control, through a /32 route in a private table. Everything else keeps the
# system default. Run by vanpi-nas-bbr-route.service; see
# pi/docs/networking/NAS_BBR_ROUTE.md.
# Usage: nas_bbr_route.sh start|stop|status
# Exit: 1 failed (worth retrying), 2 bad configuration or usage, 3 not active.
set -u

config=${NAS_BBR_CONFIG:-/etc/vanpi-nas-bbr-route.conf}
wait_seconds=${NAS_BBR_WAIT_SECONDS:-60}
dev=tailscale0
table=5199
# Ahead of tailscaled's own rules (5210-5270), outside the range it rewrites.
pref=5199

fail() {
  echo "nas-bbr-route: $1" >&2
  exit "${2:-1}"
}

# Sets address: exactly one IPv4 address in Tailscale's 100.64.0.0/10.
read_address() {
  local octet='(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])'
  local second='(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])'
  address=$(cat -- "$config") || fail "cannot read $config" 2
  [[ $address =~ ^100\.$second\.$octet\.$octet$ ]] ||
    fail "$config must hold one IPv4 address in 100.64.0.0/10" 2
}

# Rule first, so nothing ever looks up a half-emptied table.
remove() {
  local rules routes attempt
  # Bounded; a rule that will not go away is caught by the check below.
  for ((attempt = 0; attempt < 16; attempt++)); do
    ip -4 rule del pref "$pref" 2>/dev/null || break
  done
  # Flushing a table that was never created is an error, so verify instead.
  ip -4 route flush table "$table" 2>/dev/null
  rules=$(ip -4 rule show) || return 1
  routes=$(ip -4 route show table "$table" 2>/dev/null)
  ! grep -q "^$pref:" <<<"$rules" && [[ -z $routes ]]
}

# tailscaled reports ready before its interface necessarily has an address.
wait_for_interface() {
  local waited
  for ((waited = 0; ; waited++)); do
    [[ $(ip -o -4 addr show dev "$dev" up 2>/dev/null) == *"inet "* ]] && return 0
    ((waited < wait_seconds)) || return 1
    sleep 1
  done
}

abandon() {
  remove || echo "nas-bbr-route: cleanup incomplete; run: $0 stop" >&2
  fail "$1"
}

start() {
  # Clearing first makes start repeatable and drops a previous address.
  remove || fail "could not clear the previous rule and table"
  read_address
  modprobe tcp_bbr || fail "cannot load tcp_bbr"
  wait_for_interface || fail "$dev is not up with an IPv4 address after ${wait_seconds}s"
  # Route before rule: the rule must never point at a missing or partial route.
  ip -4 route replace "$address" dev "$dev" table "$table" congctl bbr ||
    abandon "could not add the route"
  ip -4 rule add to "$address" lookup "$table" pref "$pref" ||
    abandon "could not add the rule"
}

status() {
  local rules routes
  read_address
  rules=$(ip -4 rule show) || fail "cannot list rules"
  routes=$(ip -4 route show table "$table" 2>/dev/null)
  if [[ $(grep -c "^$pref:" <<<"$rules") == 1 ]] &&
    grep -Eq "^$pref:[[:space:]]+from all to ${address//./\\.} lookup $table *$" <<<"$rules" &&
    [[ " $routes " == " $address dev $dev "* && " $routes " == *" congctl bbr "* ]]; then
    echo "active"
    return 0
  fi
  echo "inactive"
  return 3
}

case "$#:${1:-}" in
  1:start) start ;;
  1:stop) remove || fail "rule or table $table is still present" ;;
  1:status) status ;;
  *) fail "usage: $0 start|stop|status" 2 ;;
esac
