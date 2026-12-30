# vanpi Ethernet profile

[Pi documentation index](../../README.md)

vanpi reaches the van LAN over `eth0` with the NetworkManager profile
`Wired connection 1`: IPv4 by DHCP (the router reserves `192.168.6.103`) and
IPv6 disabled.

The kernel boots with `ipv6.disable=1`, so the profile must not ask for IPv6.
With NetworkManager's generated default (`ipv6.method auto`) it retries a
link-local address the kernel can't hold and logs about 27,500 warnings a day.

## Set it

This is the Pi's only LAN link. Try the change in memory first, with a timer
that puts the old value back after three minutes:

```bash
ssh vanpi 'sudo systemd-run --on-active=180 --unit=eth0-ipv6-rollback /bin/sh -c "nmcli connection modify --temporary \"Wired connection 1\" ipv6.method auto && nmcli device reapply eth0" &&
  sudo nmcli connection modify --temporary "Wired connection 1" ipv6.method disabled &&
  sudo nmcli device reapply eth0'
```

A minute later, from a new login, check that the address is still
`192.168.6.103`, the default route is still there, and the last command prints 0:

```bash
ssh vanpi 'ip -4 -br addr show eth0; ip route show default; journalctl -u NetworkManager --since "-1min" --no-pager | grep -c do-add-ip6-address'
```

Only then cancel the timer and save the profile, which writes it to
`/etc/NetworkManager/system-connections/`:

```bash
ssh vanpi 'sudo systemctl stop eth0-ipv6-rollback.timer && sudo nmcli connection modify "Wired connection 1" ipv6.method disabled'
```

To undo it, run the `modify` command with `ipv6.method auto`, then
`sudo nmcli device reapply eth0`.
