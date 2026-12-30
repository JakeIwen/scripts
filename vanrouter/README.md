# Dendelion OpenWrt configuration

This directory contains reviewed, credential-free artifacts for the Linksys
E8450. Live UCI configuration remains authoritative and must be inspected before
deployment.

The source patch and staged recovery procedure for the shared-radio 0 dBm
failure are under [kernel-5ghz-power](kernel-5ghz-power/README.md). Creating or
testing those artifacts does not change the live router.

## Clientwan path monitoring

`clientwan-path-monitor` probes the active `clientwan` gateway and two public
addresses independently every five seconds. It logs state changes immediately
and aggregate success counts once per minute under the `clientwan-path` syslog
tag. The existing remote logger retains those records on vanpi, allowing a
future incident to distinguish a Wi-Fi/hotspot gateway failure from loss beyond
the phone.

The live `clientwan` mwan3 tracker is deliberately slow to give up: five failed
rounds mark it offline and three successful recovery rounds bring it back
(two-down/one-up was too aggressive). This avoids withdrawing the only
usable default route and flushing connection tracking for very short cellular
or hotspot interruptions.

Recovery rounds are one second apart (`recovery_interval`). At the earlier five
seconds, clients got "unreachable" for a median of 9 seconds after the hotspot
was already passing traffic again (26 outages, December 25-30, 2026). The
policy's `last_resort` stays `unreachable`, so clients fail at once when there is
no uplink; with `default` they would wait about four seconds on the idle antenna.

```sh
ssh root@192.168.6.1 'uci set mwan3.clientwan.recovery_interval=1 && uci commit mwan3 && /etc/init.d/mwan3 restart'
```

The restart interrupts routing for a moment. To undo it, run the same command
with `recovery_interval=5`.

## Hotspot TTL

`/etc/firewall.ttl-clientwan.nft` fixes the IPv4 TTL of traffic to the phone's
hotspot, so the carrier counts it as the phone's own. The router reaches the
phone two ways, and both must arrive with the same TTL:

- 5 GHz, through the router's own client (`wl1-sta0`): set to 68.
- 2.4 GHz, through the antenna (`wan`): set to 69, because the antenna routes the
  packets and takes one off. Jacob switches the phone to 2.4 GHz when he is
  outside the van, and the antenna picks it up.

The `wan` rule also covers whatever else the antenna joins, such as Starlink,
where it has no effect beyond breaking `traceroute` through that uplink. The
UCI section `firewall.ttl_clientwan` includes the file at the end of fw4's
`mangle_postrouting` chain. Deploy from the repository root:

```sh
scp -O vanrouter/etc/firewall.ttl-clientwan.nft root@192.168.6.1:/etc/firewall.ttl-clientwan.nft
ssh root@192.168.6.1 'fw4 check && /etc/init.d/firewall reload && nft list chain inet fw4 mangle_postrouting'
```

To undo the antenna half, delete the `wan` line and run the second command again.

Inspect the current router-side log and durable vanpi history with:

```sh
ssh root@192.168.6.1 'logread -e clientwan-path'
ssh pi@vanpi "sudo grep 'clientwan-path' /var/log/openwrt/dendelion.log | tail -n 30"
```

## Connection-tracking cleanup

mwan3's built-in `flush_conntrack` empties the whole connection-tracking table,
including sessions on healthy uplinks. All three uplinks' lists are therefore
empty. `/etc/mwan3.user` instead handles only `disconnected`: after rechecking
that mwan3 still excludes the interface (`offline`), it writes the failed
uplink's validated IPv4 address to OpenWrt's selective conntrack cleanup API.
It skips missing addresses and addresses shared with another interface, so it
does not delete a healthy uplink's sessions. `ifdown` is left to the kernel's
masquerade notifier, which cleans up when the address or device disappears.
No uplink has IPv6; the hook handles IPv4 only.

The kernel's proc handler treats every write(2) that lacks a `.` or `:` as a
flush of the whole table, including a newline arriving on its own. Write the
address in one write with no newline: `echo addr > /proc/net/nf_conntrack`
happens to be safe with BusyBox, but `printf '%s\n'` is not, because musl's
`writev` reaches the proc file as two writes. Test any change to the write in
an isolated network namespace on the router, never against the live table.

The address match also deletes the router's own sessions from that IP and LAN
sessions to that uplink's subnet, such as SSH to the UBNT at `192.168.8.20`.
Those TCP sessions usually survive anyway: `nf_conntrack_tcp_loose=1` lets the
router pick them back up if the LAN side sends next. If the far side sends
first, the router resets them.

Inspect cleanup and skip records with `logread -e mwan3-conntrack` on the router.
Deploy from the repository root, with the three `flush_conntrack` lists empty:

```sh
scp -O vanrouter/etc/mwan3.user root@192.168.6.1:/etc/mwan3.user
ssh root@192.168.6.1 'chmod 755 /etc/mwan3.user'
```

To roll back, restore the matching router backups
`/etc/mwan3.user.pre-selective-ct-*` to `/etc/mwan3.user` and
`/etc/config/mwan3.pre-selective-ct-*` to `/etc/config/mwan3`, and keep the hook
executable (`chmod 755 /etc/mwan3.user`). The `15-mwan3` hotplug script reloads
configuration on each link event; no mwan3 restart is needed. Live UCI config
is not tracked here (`vanrouter/etc/config/*` is ignored).

## HTTPS uplink health

`uplink-https-monitor` runs one procd worker per configured van uplink. Each
worker checks Google and Cloudflare HTTPS 204 endpoints, with certificate
verification, no redirects or proxies, four-second connect and eight-second
request limits, then waits 30 seconds. Down interfaces send no probes. Both
successes mean `online`, one means `degraded`, and neither means `offline`.
Missing dependencies or unreadable interface state mean `unknown`.

Each request uses `mwan3 use <interface>` to set both device and socket mark;
`curl --interface` alone is insufficient under mwan3 OUTPUT rules. DNS still
uses the router's shared resolver, so these are per-uplink HTTPS checks, not
isolated per-uplink DNS checks. Two reachable providers cannot guarantee that
every website, IPv6 path, VPN, or client application works.

Atomic `/tmp/uplink-https/<interface>` snapshots feed the dashboard's existing
SSH query; results older than 90 seconds are ignored. The collector preserves
raw `mwan_state`, effective display `state`, and structured `https` results.
Route membership still comes directly from mwan3. No probe changes routes,
firewall rules, link state, or connection tracking. State changes and periodic
summaries use the `uplink-https` syslog tag, retained by the existing vanpi
receiver. Snapshot columns are interface, Unix time, state, Google HTTP status,
Google curl exit code, Cloudflare HTTP status, and Cloudflare curl exit code.

```sh
ssh root@192.168.6.1 'cat /tmp/uplink-https/*; logread -e uplink-https'
ssh pi@vanpi "sudo grep 'uplink-https' /var/log/openwrt/dendelion.log | tail -n 30"
python3 vanrouter/tests/test_uplink_https_monitor.py
python3 -m unittest pi.tests.network.test_connectivity_status
```

mwan3 itself tracks by ping, with one reachable target sufficient for online
(checked during the September 17 website outage), so it can call an uplink online
while websites fail. The cause of that outage was not established: later WAN tests,
properly pinned to the uplink, passed Reddit, Google, Cloudflare and public DNS
queries. This history records such cases without changing failover policy on an
unproven cause.

## Simultaneous 5 GHz AP and client

`deploy-5ghz-ap.sh` stages a temporary helper on the router. The helper adds a
named `dendelion_5g` AP to `radio1` while the existing `wifinet4` client remains
attached to `clientwan`.

The AP copies the SSID, encryption mode, and key from the existing 2.4 GHz
`wifinet3` AP entirely on the router. Credentials are not stored in this
checkout, passed in process arguments, or printed. Only the new UCI section is
changed; the helper itself is removed from `/tmp` after every operation.

This is same-radio AP+STA operation:

- The 5 GHz AP and upstream client must share the hotspot's channel.
- Airtime and the configured channel width are shared.
- The hotspot must be associated when deploying and testing.
- The 5 GHz AP may become unavailable when the hotspot disconnects.
- `radio0` is not reloaded, so the 2.4 GHz management path remains available.

Before applying, connect through the 2.4 GHz LAN or Ethernet, ensure the iPhone
hotspot is available, and verify the read-only preflight:

```sh
./vanrouter/deploy-5ghz-ap.sh --check
```

Apply and run the AP/STA canary:

```sh
./vanrouter/deploy-5ghz-ap.sh --apply
```

The apply operation waits for both the 5 GHz client and new AP to become
operational. If that does not happen, it deletes only `dendelion_5g`, commits
the rollback, and reloads `radio1`.

After the AP is operational, enable Wi-Fi 6 with an 80 MHz channel and run the
same AP/STA recovery canary:

```sh
./vanrouter/deploy-5ghz-ap.sh --optimize
```

Optimization changes `radio1.htmode` to `HE80` and sets
`radio1.he_bss_color_enabled` to `0`. If the AP and client do not both recover,
or the deployment shell disconnects, the helper restores both previous values
and reloads only `radio1`.

BSS coloring stays off because of a hostapd failure seen dozens of times since
September 2026: a color change (CCA) that a hotspot disconnect cuts short leaves
hostapd refusing every later beacon update (`Cannot set beacons during CCA
period`). After the client reconnects, `ubus call hostapd.wl1-ap0 get_status`
still reports `ENABLED`, but `iw dev wl1-ap0 info` shows no `ssid` and nothing
can join 5 GHz until `radio1` reloads. On November 3, 2026 the live router got
`he_bss_color_enabled=0` (backup `/etc/config/wireless.pre-bss-color-20261103`),
and `get_status` now reports `bss_color: -1`. `macbook/scripts/pause_24g.zsh`
checks the kernel's view of the AP before removing the Mac from 2.4 GHz.

Inspect or deliberately remove the added section:

```sh
./vanrouter/deploy-5ghz-ap.sh --status
./vanrouter/deploy-5ghz-ap.sh --remove
```

An alternate SSH target can be supplied as the second argument.

## Tests

```sh
./vanrouter/tests/test_openwrt_5ghz_ap.sh
./vanrouter/tests/test_clientwan_path_monitor.sh
./vanrouter/tests/test_mwan3_user.sh
./vanrouter/tests/test_kernel_5ghz_power.sh
```
