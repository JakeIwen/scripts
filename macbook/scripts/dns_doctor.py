#!/usr/bin/python3
"""Compare macOS's resolver with its configured DNS servers, on demand."""
import argparse
import datetime
import ipaddress
import os
import re
import shlex
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

NAMES = ("www.google.com", "amazon.com", "api.anthropic.com")
TIMEOUT = 4
PUBLIC_DNS = "1.1.1.1"
HTTPS_URL = "https://" + NAMES[0] + "/generate_204"
LOOKUP_FAILED = 10
MANUAL_REFRESH = 3
REFRESH_COMMAND = ("/usr/bin/sudo", "/usr/bin/killall", "-HUP", "mDNSResponder")


@dataclass(frozen=True)
class Endpoint:
    address: str
    port: int = 53

    def __str__(self):
        host = "[{}]".format(self.address) if ":" in self.address else self.address
        return "{}:{}".format(host, self.port)


@dataclass(frozen=True)
class Config:
    endpoints: tuple
    issues: tuple

    @property
    def repairable(self):
        return len(self.endpoints) == 1 and not self.issues


def command(args, timeout=TIMEOUT, env=None):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env)
        return result.returncode == 0, (result.stdout + result.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)


def resolver_endpoints(section):
    fields = re.findall(r"(?m)^[ \t]*(port|if_index)[ \t]*:[ \t]*(.*)$", section)
    values = dict(fields)
    if len(values) != len(fields):
        raise ValueError("duplicate port or interface scope")
    port = values.get("port", "53").strip()
    interface = values.get("if_index", "").strip()
    match = re.fullmatch(r"([1-9][0-9]*)(?:[ \t]+\(([\w.-]+)\))?", interface, re.ASCII)
    if "if_index" in values and not match:
        raise ValueError("invalid interface scope")
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        raise ValueError("invalid DNS port")
    scope = match[1] if match else ""
    endpoints, issues = [], []
    for raw in re.findall(r"(?m)^[ \t]*nameserver\[\d+\][ \t]*:[ \t]*(.*)$", section):
        try:
            host, sep, zone = raw.strip().partition("%")
            address = ipaddress.ip_address(host)
            if address.version == 6 and address.is_link_local:
                if sep and match and zone not in match.groups():
                    raise ValueError("address and interface scopes disagree")
                zone = scope or zone
                if not re.fullmatch(r"[\w.-]+", zone, re.ASCII):
                    raise ValueError("missing or invalid link-local scope")
                host = str(address) + "%" + zone
            elif sep:
                raise ValueError("dig cannot probe this interface-bound address exactly")
            else:
                host = str(address)
            endpoints.append(Endpoint(host, int(port)))
        except ValueError as exc:
            issues.append(str(exc))
    return tuple(dict.fromkeys(endpoints)), scope, issues


def resolver_config(output):
    """Keep probeable endpoints even when other routes prevent a full comparison."""
    tables = output.split("DNS configuration (for scoped queries)", 1)
    endpoints, issues, primary = [], [], None
    for scoped_table, table in enumerate(tables):
        for section in re.split(r"(?m)^resolver #\d+[ \t]*$", table)[1:]:
            domain = re.search(r"(?mi)^[ \t]*domain[ \t]*:[ \t]*(\S+)", section)
            if domain:
                suffix = domain[1].lower().rstrip(".")
                if suffix and not any(name == suffix or name.endswith("." + suffix) for name in NAMES):
                    continue
            scoped = scoped_table or re.search(r"(?mi)^[ \t]*flags[ \t]*:.*\bScoped\b", section)
            try:
                servers, interface, invalid = resolver_endpoints(section)
            except ValueError as exc:
                issues.append(str(exc))
                continue
            issues.extend(invalid)
            if not servers:
                issues.append("public-name resolver has no usable endpoint")
                continue
            if scoped:
                # A scoped duplicate adds no new endpoint to test. Link-local zones
                # are part of endpoint identity because the address can recur on each link.
                default_servers = primary[0] if primary else ()
                different = tuple(server for server in servers if server not in default_servers)
                if different:
                    issues.append("conflicting scoped DNS endpoint")
                    # dig can select a link-local zone, but cannot bind another scoped route.
                    endpoints.extend(server for server in different if "%" in server.address)
                continue
            if not domain and primary is None:
                primary = servers, interface
            elif (servers, interface) != primary:
                issues.append("conflicting default or public-name resolver")
            endpoints.extend(servers)
    if primary is None:
        issues.append("missing unscoped default resolver")
    return Config(tuple(dict.fromkeys(endpoints)), tuple(dict.fromkeys(issues)))


def native(name):
    try:
        result = subprocess.run([sys.executable, __file__, "--native-lookup", name],
                                capture_output=True, text=True, timeout=TIMEOUT)
        status = {0: True, LOOKUP_FAILED: False}.get(result.returncode)
        return status, (result.stdout + result.stderr).strip()
    except subprocess.TimeoutExpired:
        return None, "lookup timed out; outcome unknown"
    except OSError as exc:
        return None, "probe could not run: " + str(exc)


def dns_records(output, section):
    active = False
    for line in output.splitlines():
        if line.startswith(";;"):
            active = line == ";; " + section + " SECTION:"
        elif active:
            fields = line.split()
            if len(fields) >= 5 and fields[2] == "IN":
                yield fields[0].lower().rstrip("."), fields[3], fields[4:]


def address_answer(name, record_type, output):
    """Only use addresses on the queried owner's CNAME chain."""
    records = list(dns_records(output, "ANSWER"))
    owner, seen = name.lower().rstrip("."), set()
    while owner not in seen:
        seen.add(owner)
        aliases = {data[0].lower().rstrip(".") for key, kind, data in records
                   if key == owner and kind == "CNAME" and len(data) == 1}
        values = [data[0] for key, kind, data in records
                  if key == owner and kind == record_type and len(data) == 1]
        if not aliases:
            break
        if len(aliases) != 1 or values:
            return False, "conflicting CNAME records"
        owner = aliases.pop()
    else:
        return False, "CNAME loop"
    if values:
        parse = ipaddress.IPv4Address if record_type == "A" else ipaddress.IPv6Address
        try:
            return True, ", ".join(str(parse(value)) for value in values)
        except ValueError:
            return False, "invalid address in answer"
    if any(kind == "SOA" and len(data) == 7 and
           (not key or owner == key or owner.endswith("." + key))
           for key, kind, data in dns_records(output, "AUTHORITY")):
        return None, "NODATA (no {} record)".format(record_type)
    return False, "NOERROR without a usable answer or negative proof"


def direct(name, endpoint):
    results, details = [], []
    for kind in ("A", "AAAA"):
        # The Mac's dig lacks -r; avoid ~/.digrc overriding the comparison.
        ok, output = command(["/usr/bin/dig", "@" + endpoint.address, name + ".", kind,
                              "-p", str(endpoint.port), "+time=2", "+tries=1", "+noall",
                              "+answer", "+authority", "+comments"],
                             env=dict(os.environ, HOME="/var/empty", LC_ALL="C"))
        rcode = re.search(r"(?m)^;; ->>HEADER<<- .*status: (\w+),", output)
        if ok and rcode and rcode[1] == "NOERROR":
            usable, detail = address_answer(name, kind, output)
        else:
            usable, detail = False, "DNS " + rcode[1] if ok and rcode else output or "no reply"
        results.append(usable)
        details.append("{} {}".format(kind, detail))
    # An explicit negative for one family is fine, but at least one must have an address.
    return True in results and False not in results, "; ".join(details)


def ip_transport():
    try:
        with socket.create_connection((PUBLIC_DNS, 443), timeout=TIMEOUT):
            return True, "TCP {}:443 connected".format(PUBLIC_DNS)
    except OSError as exc:
        return False, str(exc)


def https_control():
    ok, output = command(["/usr/bin/curl", "--disable", "--noproxy", "*", "--silent",
                          "--show-error", "--output", "/dev/null", "--write-out", "HTTP %{http_code}\n",
                          "--max-time", "5", HTTPS_URL], timeout=6)
    return ok and output == "HTTP 204", output or "no HTTP response"


def emit(label, ok, detail):
    now = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    status = {True: "OK", False: "FAIL", None: "UNKNOWN"}[ok]
    print("{} {} {}: {}".format(now, label, status, detail), flush=True)


def read_config():
    ok, output = command(["/usr/sbin/scutil", "--dns"])
    config = resolver_config(output) if ok else Config((), ("scutil failed: " + output,))
    detail = "; ".join([str(server) for server in config.endpoints] + list(config.issues))
    emit("resolver configuration", None if config.issues else True, detail)
    return config, output if ok else None


def sample(name, endpoints):
    native_result = native(name)
    # Collect fresh direct evidence after each native lookup, never before it.
    return native_result, [direct(name, endpoint) for endpoint in endpoints]


def check(endpoints, attempts=(1, 2)):
    native_results = {name: [] for name in NAMES}
    dns_results = {name: [] for name in NAMES}
    with ThreadPoolExecutor(max_workers=len(NAMES)) as probes:
        for attempt in attempts:
            jobs = {name: probes.submit(sample, name, endpoints) for name in NAMES}
            for name, job in jobs.items():
                (ok, detail), answers = job.result()
                emit("native {} #{}".format(name, attempt), ok, detail)
                native_results[name].append(ok)
                for endpoint, (answered, response) in zip(endpoints, answers):
                    emit("configured DNS {} {} #{}".format(endpoint, name, attempt), answered, response)
                    dns_results[name].append(answered)
    return native_results, dns_results


def dns_answered(dns_results):
    return all(answers and all(answers) for answers in dns_results.values())


def discrepancies(native_results, dns_results):
    return {name for name, results in native_results.items()
            if all(ok is False for ok in results) and dns_results[name] and all(dns_results[name])}


def refresh(config, initial_output, candidates):
    # Recheck both the live resolver route and the discrepancy before asking sudo to act.
    current, output = read_config()
    if current != config or output != initial_output:
        emit("cache refresh", False, "resolver configuration changed during diagnosis")
        return 1
    native_now, dns_now = check(config.endpoints, attempts=("confirmation",))
    if not dns_answered(dns_now) or len(candidates & discrepancies(native_now, dns_now)) < 2:
        emit("cache refresh", False, "the repeated Mac-side discrepancy did not reconfirm")
        return 1
    ok, output = command(["/usr/sbin/scutil", "--dns"])
    if not ok or output != initial_output:
        emit("cache refresh", False, "resolver configuration changed during confirmation")
        return 1
    args = [REFRESH_COMMAND[0], "-n", *REFRESH_COMMAND[1:]]
    ok, detail = command(args, env=dict(os.environ, LC_ALL="C"))
    emit("cache refresh", ok, detail or ("completed" if ok else "command failed"))
    if ok:
        return 0
    if any(line.startswith(("sudo:", "Sorry, user ")) and any(phrase in line for phrase in (
            "password is required", "not allowed", "not in the sudoers", "authentication is required",
            "may not run sudo", "terminal is required")) for line in detail.splitlines()):
        print("Noninteractive authorization unavailable. If the confirmed failure persists, run:")
        print(shlex.join(REFRESH_COMMAND))
        return MANUAL_REFRESH
    return 1


def summarize(config, native_results, dns_results, ip_ok, https_ok):
    native_ok = all(all(results) for results in native_results.values())
    print("Applications currently work for the probes." if native_ok and https_ok else
          "Application checks failed or were inconclusive (native lookups or Google HTTPS).")
    answered = dns_answered(dns_results)
    if config.issues:
        print("Configured DNS comparison is incomplete.")
    if config.endpoints and not answered:
        print("Configured DNS comparison failed for at least one probe.")
    if answered and not config.issues:
        print("Configured DNS verified for the tested names and endpoints.")
    return 0 if native_ok and https_ok and ip_ok and answered and not config.issues else 1


def public_comparison(dns_results):
    for name, answers in dns_results.items():
        if not answers or not all(answers):
            ok, detail = direct(name, Endpoint(PUBLIC_DNS))
            emit("public DNS {}".format(name), ok, detail)
            if answers and ok:
                print("The configured DNS failed while public DNS answered for " + name + ".")


def diagnose(fix):
    config, output = read_config()
    with ThreadPoolExecutor(max_workers=2) as probes:
        ip = probes.submit(ip_transport)
        https = probes.submit(https_control)
        native_results, dns_results = check(config.endpoints)
        ip_ok, detail = ip.result()
        emit("IP transport", ip_ok, detail)
        https_ok, detail = https.result()
        emit(HTTPS_URL, https_ok, detail)
    public_comparison(dns_results)
    status = summarize(config, native_results, dns_results, ip_ok, https_ok)
    candidates = discrepancies(native_results, dns_results)
    justified = config.repairable and ip_ok and dns_answered(dns_results) and len(candidates) >= 2
    if not justified:
        if fix:
            print("Skipped cache refresh; no confirmed failure on an unambiguous resolver.")
        return status
    print("Mac lookups repeatedly failed for names the configured DNS server resolved.")
    if not fix:
        print("Run again with --fix if the failure persists.")
        return status
    refreshed = refresh(config, output, candidates)
    if refreshed:
        return refreshed
    print("Verifying current connectivity after the refresh.")
    config, _ = read_config()
    after_native, after_dns = check(config.endpoints)
    post_ip_ok, detail = ip_transport()
    emit("IP transport", post_ip_ok, detail)
    post_https_ok, detail = https_control()
    emit(HTTPS_URL, post_https_ok, detail)
    public_comparison(after_dns)
    return summarize(config, after_native, after_dns, post_ip_ok, post_https_ok)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fix", action="store_true", help="refresh the DNS cache only when evidence supports it")
    parser.add_argument("--native-lookup", choices=NAMES, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.native_lookup:
        try:
            records = socket.getaddrinfo(args.native_lookup, 443, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            print(exc, file=sys.stderr)
            if exc.errno in (socket.EAI_NONAME, socket.EAI_AGAIN, socket.EAI_FAIL, socket.EAI_NODATA):
                return LOOKUP_FAILED
            return 1
        print(", ".join(sorted({str(item[4][0]) for item in records})))
        return 0 if records else LOOKUP_FAILED
    return diagnose(args.fix)


if __name__ == "__main__":
    raise SystemExit(main())
