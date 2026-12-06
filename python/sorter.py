import base64
import json
import socket
import time
import requests
import ipaddress
import os
import maxminddb

from concurrent.futures import ThreadPoolExecutor
from threading import Lock, local
from urllib.parse import urlsplit, parse_qsl, unquote


# -----------------------------
# Configuration
# -----------------------------

INPUT_FILE = "input/proxies.txt"
OUTPUT_FILE = "output/converted.txt"

DATABASE_FILE = "databases/dbip-country-lite.mmdb"

TEMP_DIR = "temp"

TEMP0 = f"{TEMP_DIR}/temp0_configs.txt"
TEMP1 = f"{TEMP_DIR}/temp1_hosts.json"
TEMP2 = f"{TEMP_DIR}/temp2_ips.json"

REQUEST_DELAY = 1.5
MAX_API_ERRORS = 3

# Maximum number of concurrent DNS / country-lookup workers.
# API requests are still globally rate-limited by REQUEST_DELAY.
MAX_WORKERS = 16

API_SERVICES = [
    "ipwho.is",
    "ipapi.co",
    "ip-api.com",
    "ip.guide",
    "ip.sb"
]


# Each worker gets its own requests.Session.
_thread_local = local()

next_request_time = 0
proxy_counter = 0

dns_cache = {}
country_cache = {}
api_error_counter = {}
api_index = 0

# Locks protect shared state used by worker threads.
rate_lock = Lock()
dns_cache_lock = Lock()
country_cache_lock = Lock()
api_error_lock = Lock()
api_index_lock = Lock()

os.makedirs(TEMP_DIR, exist_ok=True)
os.makedirs("output", exist_ok=True)


# -----------------------------
# Thread-local HTTP session
# -----------------------------


def get_session():
    if not hasattr(_thread_local, "session"):
        _thread_local.session = requests.Session()
    return _thread_local.session


# -----------------------------
# Rate limiting
# -----------------------------


def wait_rate():
    """Schedule request starts at least REQUEST_DELAY seconds apart."""
    global next_request_time

    with rate_lock:
        now = time.monotonic()
        scheduled_time = max(now, next_request_time)
        next_request_time = scheduled_time + REQUEST_DELAY
        delay = scheduled_time - now

    if delay > 0:
        time.sleep(delay)


# -----------------------------
# IP validation
# -----------------------------


def is_private_ip(ip):
    try:
        addr = ipaddress.ip_address(ip)
        return (
            addr.is_private
            or addr.is_loopback
            or addr.is_reserved
            or addr.is_link_local
            or addr.is_multicast
        )
    except Exception:
        # A hostname is not itself a private IP. Resolve it before
        # deciding whether its destination address should be skipped.
        return False


# -----------------------------
# Configuration parsing / identity
# -----------------------------


def decode_base64_text(value):
    """Decode padded or unpadded standard / URL-safe Base64 text."""
    if not value:
        return None

    value = value.strip()

    try:
        padded = value + "=" * (-len(value) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        return decoded.decode("utf-8")
    except Exception:
        return None


def normalize_host(host):
    if host is None:
        return None

    host = str(host).strip()
    if not host:
        return None

    # IP literals are normalized to their compressed representation.
    try:
        return ipaddress.ip_address(host).compressed
    except ValueError:
        pass

    # DNS names are case-insensitive; do not resolve them here.
    host = host.rstrip(".")
    try:
        return host.encode("idna").decode("ascii").lower()
    except Exception:
        return host.lower()


def freeze_json(value):
    """Convert nested JSON values to a deterministic, hashable structure."""
    if isinstance(value, dict):
        return tuple(
            (str(key), freeze_json(value[key]))
            for key in sorted(value, key=lambda item: str(item))
        )
    if isinstance(value, list):
        return tuple(freeze_json(item) for item in value)
    return value


def normalized_query(query):
    """Make query-parameter order irrelevant while preserving all values."""
    try:
        return tuple(sorted(parse_qsl(query, keep_blank_values=True)))
    except Exception:
        return (("__raw_query__", query),)


def get_url_port(parts):
    try:
        return parts.port
    except ValueError:
        raise ValueError("Invalid port in proxy URI")


def parse_ss_identity(proxy):
    """Parse SIP002 and legacy Shadowsocks URI forms."""
    parts = urlsplit(proxy)

    # Legacy form: ss://BASE64(method:password@host:port)
    # In this form the whole authority may be Base64-encoded.
    if "@" not in parts.netloc:
        decoded_authority = decode_base64_text(parts.netloc)
        if decoded_authority and "@" in decoded_authority:
            suffix = ""
            if parts.path:
                suffix += parts.path
            if parts.query:
                suffix += "?" + parts.query
            nested = urlsplit("ss://" + decoded_authority + suffix)
            if nested.hostname:
                parts = nested

    host = normalize_host(parts.hostname)
    port = get_url_port(parts)

    username = unquote(parts.username or "")
    password = unquote(parts.password) if parts.password is not None else None

    # SIP002 form: ss://BASE64(method:password)@host:port
    if username and password is None:
        decoded_credentials = decode_base64_text(username)
        if decoded_credentials and ":" in decoded_credentials:
            method, _, decoded_password = decoded_credentials.partition(":")
            username = method
            password = decoded_password

    # Unencoded form: ss://method:password@host:port
    method = username
    query = normalized_query(parts.query)
    path = unquote(parts.path or "")

    identity = (
        "ss",
        method,
        password,
        host,
        port,
        path,
        query
    )

    return identity, host


def parse_proxy_identity(proxy):
    """
    Build a protocol-aware identity and extract the configured host.

    Remarks / URI fragments are deliberately excluded. All other parsed
    connection fields are retained, so credentials, transport, TLS,
    Reality, plugins, and other query parameters remain significant.
    """
    proxy = proxy.strip()
    scheme = proxy.partition("://")[0].lower()

    if not scheme or "://" not in proxy:
        return ("raw", proxy), None

    # VMess uses a Base64-encoded JSON document instead of a normal URL.
    if scheme == "vmess":
        encoded = proxy.partition("://")[2]
        decoded = decode_base64_text(encoded)
        if decoded is None:
            raise ValueError("Invalid VMess Base64 payload")

        data = json.loads(decoded)
        if not isinstance(data, dict):
            raise ValueError("VMess payload is not a JSON object")

        # 'ps' is the standard VMess remark. These other names are also
        # metadata-only variants used by some exporters.
        ignored_metadata = {"ps", "remark", "remarks"}
        connection_data = {
            key: value
            for key, value in data.items()
            if str(key).lower() not in ignored_metadata
        }

        # Normalize the server address and numeric fields because VMess
        # links commonly encode these with different casing / JSON types.
        for key in list(connection_data):
            key_lower = str(key).lower()
            if key_lower in {"add", "address"}:
                connection_data[key] = normalize_host(connection_data[key])
            elif key_lower in {"port", "aid"}:
                try:
                    connection_data[key] = int(connection_data[key])
                except (TypeError, ValueError):
                    pass

        host = normalize_host(data.get("add") or data.get("address"))
        identity = ("vmess", freeze_json(connection_data))
        return identity, host

    if scheme == "ss":
        return parse_ss_identity(proxy)

    parts = urlsplit(proxy)
    host = normalize_host(parts.hostname)
    port = get_url_port(parts)
    username = unquote(parts.username) if parts.username is not None else None
    password = unquote(parts.password) if parts.password is not None else None
    path = unquote(parts.path or "")
    query = normalized_query(parts.query)

    # hy2:// and hysteria2:// are aliases for the same protocol.
    identity_scheme = "hysteria2" if scheme == "hy2" else scheme

    supported_schemes = {
        "vless",
        "trojan",
        "hysteria2",
        "socks",
        "socks5",
        "socks5h"
    }

    if identity_scheme not in supported_schemes:
        # Preserve the original behavior for protocols this script does
        # not know how to parse: exact-string deduplication only.
        return ("raw", proxy), host

    identity = (
        identity_scheme,
        username,
        password,
        host,
        port,
        path,
        query
    )

    return identity, host


def deduplicate_configs(configs):
    """Keep the first config with each protocol-aware connection identity."""
    unique = []
    seen = set()

    for proxy in configs:
        try:
            identity, _ = parse_proxy_identity(proxy)
        except Exception as e:
            # Malformed links fall back to exact-string matching rather
            # than risking deletion of two different configurations.
            print(f"Config parse failed; using exact comparison: {e}")
            identity = ("raw", proxy)

        if identity not in seen:
            seen.add(identity)
            unique.append(proxy)

    return unique


# -----------------------------
# DNS
# -----------------------------


def resolve_hostname(host):
    with dns_cache_lock:
        if host in dns_cache:
            return dns_cache[host]

    try:
        ip = socket.gethostbyname(host)

        with dns_cache_lock:
            dns_cache[host] = ip

        return ip

    except Exception as e:
        print(f"DNS resolution failed: {host} | {e}")
        return None


# -----------------------------
# Local DB lookup
# -----------------------------


def lookup_local_database(ip):
    reader = None

    try:
        reader = maxminddb.open_database(DATABASE_FILE)
        result = reader.get(ip)

        if not result:
            return None

        country = (
            result
            .get("country", {})
            .get("iso_code")
        )

        if country:
            return country.upper()

    except Exception as e:
        print(f"Database lookup failed {ip}: {e}")

    finally:
        if reader is not None:
            try:
                reader.close()
            except Exception:
                pass

    return None


# -----------------------------
# API lookup
# -----------------------------


def api_lookup(ip):
    global api_index

    with api_error_lock:
        if api_error_counter.get(ip, 0) >= MAX_API_ERRORS:
            print(f"Skipping API lookup for {ip}")
            return None

    # Reserve a different starting provider for each IP. Each worker then
    # walks the full provider list in its own order, so concurrent workers
    # cannot accidentally query the same provider twice for one IP.
    with api_index_lock:
        start_index = api_index
        api_index = (api_index + 1) % len(API_SERVICES)

    for attempt in range(len(API_SERVICES)):
        service = API_SERVICES[(start_index + attempt) % len(API_SERVICES)]

        try:
            wait_rate()

            print(f"Querying API: {service} -> {ip}")
            session = get_session()

            if service == "ipwho.is":
                r = session.get(
                    f"https://ipwho.is/{ip}",
                    timeout=10
                )
                r.raise_for_status()
                data = r.json()
                country = data.get("country_code")

            elif service == "ipapi.co":
                r = session.get(
                    f"https://ipapi.co/{ip}/json/",
                    timeout=10
                )
                r.raise_for_status()
                data = r.json()
                country = data.get("country")

            elif service == "ip-api.com":
                r = session.get(
                    f"http://ip-api.com/json/{ip}",
                    timeout=10
                )
                r.raise_for_status()
                data = r.json()
                country = data.get("countryCode")

            elif service == "ip.guide":
                r = session.get(
                    f"https://ip.guide/{ip}",
                    timeout=10
                )
                r.raise_for_status()
                data = r.json()
                country = (
                    data
                    .get("location", {})
                    .get("country_code")
                )

            elif service == "ip.sb":
                r = session.get(
                    f"https://api.ip.sb/geoip/{ip}",
                    timeout=10
                )
                r.raise_for_status()
                data = r.json()
                country = data.get("country_code")

            else:
                country = None

            if country and len(country) == 2:
                return country.upper()

            raise Exception("No country returned")

        except Exception as e:
            print(f"API failed {service} {ip}: {e}")

            with api_error_lock:
                api_error_counter[ip] = api_error_counter.get(ip, 0) + 1

    return None


# -----------------------------
# Main country resolver
# -----------------------------


def get_country(ip):
    with country_cache_lock:
        if ip in country_cache:
            return country_cache[ip]

    if is_private_ip(ip):
        return None

    print(f"Querying local database: {ip}")
    country = lookup_local_database(ip)

    if country:
        with country_cache_lock:
            country_cache[ip] = country
        return country

    print(f"Local DB failed, using APIs: {ip}")
    country = api_lookup(ip)

    if country:
        with country_cache_lock:
            country_cache[ip] = country

    return country


# -----------------------------
# Extract hosts
# -----------------------------


def extract_host(proxy):
    try:
        _, host = parse_proxy_identity(proxy)
        return host
    except Exception as e:
        print(f"Extract host failed: {e}")
        return None


# -----------------------------
# temp0
# -----------------------------


with open(INPUT_FILE, encoding="utf-8") as f:
    original = [
        x.strip()
        for x in f
        if x.strip()
    ]

unique_configs = deduplicate_configs(original)

with open(TEMP0, "w", encoding="utf-8") as f:
    f.write("\n".join(unique_configs))

print("Configs deduplicated and saved temp0.")
print(f"Number of configs: {len(original)}")
print(f"Number deduplicated: {len(unique_configs)}")


# -----------------------------
# temp1
# -----------------------------


hosts = []

for i, proxy in enumerate(unique_configs):
    host = extract_host(proxy)

    if host:
        hosts.append({"id": i, "host": host})

with open(TEMP1, "w", encoding="utf-8") as f:
    json.dump(hosts, f, indent=2)

print(f"Extracted hosts: {len(hosts)}")


# -----------------------------
# temp2 - DNS resolution (multi-threaded)
# -----------------------------


def resolve_host_item(item):
    host = item["host"]

    try:
        # First distinguish an IP literal from a DNS name. The previous
        # implementation treated every hostname as private because
        # is_private_ip() cannot parse domain names.
        try:
            ipaddress.ip_address(host)
            ip = host
        except ValueError:
            ip = resolve_hostname(host)

        # This also skips domains that resolve to 127.0.0.1, private,
        # reserved, link-local, or multicast addresses.
        if ip and not is_private_ip(ip):
            return {"id": item["id"], "ip": ip}

    except Exception as e:
        print(f"IP resolution failed: {host} | {e}")

    return None


ips = []

with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
    for result in executor.map(resolve_host_item, hosts):
        if result:
            ips.append(result)

with open(TEMP2, "w", encoding="utf-8") as f:
    json.dump(ips, f, indent=2)

print(f"Resolved IPs saved temp2: {len(ips)}")


# -----------------------------
# Resolve countries (multi-threaded)
# -----------------------------


unique_ips = list(dict.fromkeys(item["ip"] for item in ips))

with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
    # executor.map preserves input order, while each lookup runs concurrently.
    list(executor.map(get_country, unique_ips))

print(f"Countries resolved: {len(country_cache)}")


# -----------------------------
# Build output
# -----------------------------


id_to_country = {}

for item in ips:
    country = country_cache.get(item["ip"])

    if country:
        id_to_country[item["id"]] = country


IR_OUTPUT_FILE = "output/IR.txt"
US_OUTPUT_FILE = "output/US.txt"


def build_config(proxy, country, counter):
    remark = (
        f"{''.join(chr(ord(c) + 127397) for c in country)}"
        f"{country}_{counter}_@Surfboardv2ray"
    )

    if proxy.startswith("vmess://"):
        encoded = proxy.split("://", 1)[1]
        encoded += "=" * (-len(encoded) % 4)

        data = json.loads(
            base64.urlsafe_b64decode(encoded).decode()
        )

        data["ps"] = remark

        encoded = base64.b64encode(
            json.dumps(data).encode()
        ).decode()

        return "vmess://" + encoded + "\n"

    else:
        return (
            proxy.split("#", 1)[0]
            + "#"
            + remark
            + "\n"
        )


proxy_counter = 0

# Open all three files in write mode. This ensures old IR/US
# configurations are removed every run.
with open(OUTPUT_FILE, "w", encoding="utf-8") as all_out, \
     open(IR_OUTPUT_FILE, "w", encoding="utf-8") as ir_out, \
     open(US_OUTPUT_FILE, "w", encoding="utf-8") as us_out:

    for index, proxy in enumerate(unique_configs):
        country = id_to_country.get(index)

        if not country:
            continue

        proxy_counter += 1

        config = build_config(
            proxy,
            country,
            proxy_counter
        )

        # All identified configurations
        all_out.write(config)

        # Country-specific configurations
        if country == "IR":
            ir_out.write(config)

        elif country == "US":
            us_out.write(config)


print(f"Finished. Total identified configs: {proxy_counter}")
print("IR and US configurations separated successfully.")
print(f"All configs: {OUTPUT_FILE}")
print(f"Iran configs: {IR_OUTPUT_FILE}")
print(f"US configs: {US_OUTPUT_FILE}")
