# BBR to the offsite NAS

`vanpi-nas-bbr-route.service` gives new TCP connections from vanpi to the
offsite NAS's Tailscale address BBR congestion control. Everything else keeps
the system default (cubic).

## Why

The path is Starlink, about 100 ms round trip, with roughly 0.2-3% loss and
reordering. Cubic collapses there to 4-6 Mbit/s; BBR on the same live sockets
carried 11-19 Mbit/s.

Cost: BBR resent about 10-14% of the data on this path, cubic about 2%.
Starlink is metered, so those resends count against the plan. Stop the unit if
that matters more than speed.

## How it works

`pi/scripts/nas_bbr_route.sh` loads `tcp_bbr` and adds:

```
ip route replace <NAS> dev tailscale0 table 5199 congctl bbr
ip rule add to <NAS> lookup 5199 pref 5199
```

The rule sits ahead of Tailscale's own (5210-5270). `ip route get <NAS>` still
reports `dev tailscale0`, which is what the offsite backup checks. The choice
is made when a connection opens, so running transfers never change.

If the module or interface is missing or a command fails, neither the rule nor
the route is left behind. An empty table 5199 falls through to Tailscale's
table 52, so routing stays normal.

The unit restarts with `tailscaled`, which recreates `tailscale0`, and retries
every minute until the interface has an address. `tailscale down` followed by
`tailscale up` also drops the route but does not restart the unit: connections
then use cubic until `sudo systemctl restart vanpi-nas-bbr-route`.

## Configuration

`/etc/vanpi-nas-bbr-route.conf` holds the NAS's Tailscale IPv4 address and
nothing else. The address stays on the host, out of Git. Without the file the
unit is skipped. `tailscale status` on the Pi lists peer addresses.

## Install

From the repository root on the Mac, with `<NAS>` replaced by the address:

```bash
scp pi/scripts/nas_bbr_route.sh pi/services/vanpi-nas-bbr-route.service vanpi:/tmp/
ssh vanpi 'sudo install -o pi -g pi -m 0770 /tmp/nas_bbr_route.sh /home/pi/scripts/ &&
  sudo install -m 0644 /tmp/vanpi-nas-bbr-route.service /etc/systemd/system/ &&
  echo <NAS> | sudo tee /etc/vanpi-nas-bbr-route.conf >/dev/null &&
  sudo systemctl daemon-reload &&
  sudo systemctl enable --now vanpi-nas-bbr-route.service'
```

The broad sync (`pi/sync_scripts.sh`) also ships both files and enables the
unit, which stays skipped on a host without the configuration file.

## Check

```bash
ssh vanpi '/home/pi/scripts/nas_bbr_route.sh status'
ssh vanpi 'ip route get <NAS>; systemctl status vanpi-nas-bbr-route --no-pager'
```

`status` prints `active` (exit 0) or `inactive` (exit 3). On a live connection,
`ss -ti dst <NAS>` shows `bbr`.

## Undo

Stopping removes the rule and the route; disabling keeps it off:

```bash
ssh vanpi 'sudo systemctl disable --now vanpi-nas-bbr-route.service'
```

To remove it entirely, also delete the unit, script and configuration file and
run `sudo systemctl daemon-reload`. `tcp_bbr` stays loaded until reboot and
affects nothing without the route.
