"""Render literal settings. No shell evaluation, even for root-owned input."""
import ipaddress
import json
import os
import re
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOT = Path(__file__).resolve().parent
GUEST = ROOT / "guest"
ROLES = ("gateway", "desktop", "edge")
WEBGL_KEYS = ("FIREFOX_WEBGL_VENDOR", "FIREFOX_WEBGL_RENDERER")
MAC = {"gateway": ("02:76:00:00:00:02", "02:77:00:00:00:01"),
       "edge": ("02:76:00:00:00:03", "02:77:00:00:00:02"),
       "desktop": ("02:77:00:00:01:01",)}
DNS_NAME = r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}"


def require(test, message):
    if not test:
        raise ValueError(message)


def literal_env(data):
    result = {}
    for n, line in enumerate(data.splitlines(), 1):
        if not line or line.startswith("#"):
            continue
        key, eq, value = line.partition("=")
        require(eq and re.fullmatch("[A-Z_]+", key) and key not in result
                and (key == "DESKTOP_PASSWORD" or key in WEBGL_KEYS or not re.search(r"\s", value)),
                f"Ошибка в config.env, строка {n}")
        result[key] = value
    return result


def public(ip):
    addr = ipaddress.IPv4Address(ip)
    return addr.is_global and not addr.is_multicast


def validate(c):
    required = literal_env((ROOT / "config.env.example").read_text())
    # Optional desktop settings may be absent from older config.env files.
    c = {"DESKTOP_PASSWORD": "", "DESKTOP_CLIPBOARD": "true", **dict.fromkeys(WEBGL_KEYS, ""), **c}
    require(c.keys() == required.keys(), "Проверьте поля config.env: " +
            ", ".join(sorted(set(required) ^ set(c))))
    for key in ["PUBLIC_IP", "DNS", "EXPECTED_EXIT_IP"]:
        if key == "EXPECTED_EXIT_IP" and not c[key]:
            continue
        require(public(c[key]), f"Укажите публичный IPv4 для {key}")
    for key in ("API_DOMAIN", "PANEL_DOMAIN"):
        require(re.fullmatch(DNS_NAME, c[key]) and not c[key].endswith(".example.com"),
                f"Проверьте {key}")
    require(c["API_DOMAIN"] != c["PANEL_DOMAIN"], "Нужны два разных домена")
    for ip in c["PANEL_ALLOW"].split(","):
        net = ipaddress.IPv4Network(ip)
        require(net.prefixlen >= 16 and public(net.network_address), "Проверьте PANEL_ALLOW")
    for key in ("UPLINK", "LAN"):
        require(re.fullmatch(r"vmbr[0-9]{1,4}", c[key]), f"Проверьте {key}")
    require(re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_.-]{0,14}", c["WAN_IF"])
            and len({c["UPLINK"], c["LAN"], c["WAN_IF"]}) == 3, "Проверьте имена интерфейсов")
    for key in ("STORAGE", "ISO_STORAGE"):
        require(re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]*", c[key]), f"Проверьте {key}")
    ids = [c[r.upper() + "_ID"] for r in ROLES]
    require(len(set(ids)) == 3 and all(re.fullmatch(r"[1-9][0-9]{2,8}", i) for i in ids),
            "Нужны три разных VM ID от 100 до 999999999")
    for key, low, high in [("DESKTOP_CORES", 2, 128), ("DESKTOP_RAM", 4096, 524288),
                           ("DESKTOP_DISK", 40, 4096)]:
        require(re.fullmatch("[1-9][0-9]*", c[key]) and low <= int(c[key]) <= high,
                f"Проверьте {key}")
    require(re.fullmatch("[a-z][a-z0-9_-]{0,30}", c["DESKTOP_USER"])
            and c["DESKTOP_USER"] not in ("root", "cpamp", "proxyworker"), "Проверьте DESKTOP_USER")
    require(c["DESKTOP_CLIPBOARD"] in ("true", "false"), "DESKTOP_CLIPBOARD=true или false")
    require(bool(c["FIREFOX_WEBGL_VENDOR"]) == bool(c["FIREFOX_WEBGL_RENDERER"]),
            "Заполните FIREFOX_WEBGL_VENDOR и FIREFOX_WEBGL_RENDERER вместе или очистите оба")
    for key in ("DESKTOP_PASSWORD", *WEBGL_KEYS):
        value = c[key]
        require(not value or (value.isprintable() and value == value.strip() and len(value.encode()) <= 256),
                f"{key} должен занимать до 256 байт без управляющих символов и пробелов по краям")
    require(re.fullmatch(r"[a-z]{2}_[A-Z]{2}\.UTF-8", c["LOCALE"]), "Проверьте LOCALE")
    require(re.fullmatch(r"us(?:,[a-z]{2}){0,3}", c["KEYBOARD"]), "Проверьте KEYBOARD")
    require(re.fullmatch("[A-Za-z0-9/_+-]+", c["TIMEZONE"]), "Проверьте TIMEZONE")
    try:
        ZoneInfo(c["TIMEZONE"])
    except ZoneInfoNotFoundError:
        raise ValueError("Неизвестный TIMEZONE") from None
    require(c["WEBRTC_UDP"] in ("off", "vless"), "WEBRTC_UDP=off или vless")
    return c


def private_file(path):
    st = path.stat()
    require(path.is_file() and not path.is_symlink() and st.st_uid == os.geteuid()
            and not st.st_mode & 0o077, f"{path.name} должен принадлежать вам с правами 600")
    return path.read_text()


def outbound(data):
    require(len(data) < 65536, "Слишком большой outbound.json")
    obj = json.loads(data)
    if isinstance(obj, dict) and set(obj) == {"outbounds"}:
        require(isinstance(obj["outbounds"], list) and len(obj["outbounds"]) == 1,
                "Нужен один outbound")
        obj = obj["outbounds"][0]
    require(isinstance(obj, dict) and obj.get("protocol") in ("socks", "vless")
            and obj.keys() <= {"tag", "protocol", "settings", "streamSettings", "mux"},
            "Нужен один объект socks или vless без других выходов и маршрутов")
    require('"dialerProxy"' not in json.dumps(obj) and "REPLACE_" not in data,
            "Уберите dialerProxy и значения REPLACE_")
    settings = obj.get("settings")
    require(isinstance(settings, dict), "Нет settings")
    endpoints = settings.get("vnext", settings.get("servers", [settings]))
    require(isinstance(endpoints, list) and len(endpoints) == 1 and isinstance(endpoints[0], dict),
            "Укажите один узел в settings, vnext или servers")
    node = endpoints[0]
    addr, port = node.get("address"), node.get("port")
    require(isinstance(addr, str) and ((re.fullmatch(DNS_NAME, addr) and not addr.endswith(".example.com")) or public(addr))
            and type(port) is int and 0 < port < 65536, "Проверьте адрес и порт узла")
    if obj["protocol"] == "vless":
        require('"id"' in json.dumps(node) and "12345678-1234-4abc-8def-0123456789ab" not in data,
                "Укажите ID VLESS")
    return dict(obj, tag="isp")


def xray(c, out):
    cfg = json.loads((GUEST / "gateway/xray.json").read_text())
    cfg["outbounds"].insert(0, out)
    if c["WEBRTC_UDP"] == "vless" and out["protocol"] == "vless":
        cfg["inbounds"].append({
            "tag": "lan-udp", "listen": "0.0.0.0", "port": 12346, "protocol": "tunnel",
            "settings": {"allowedNetwork": "udp", "followRedirect": True},
            "streamSettings": {"sockopt": {"tproxy": "tproxy"}}})
        cfg["routing"]["rules"][1]["inboundTag"].append("lan-udp")
    return cfg


def seed(c, role, password_hash, iid):
    name = "auto-" + role
    meta = {"instance-id": iid, "local-hostname": name}
    if role == "desktop":
        ai = {
            "version": 1, "source": {"id": "ubuntu-desktop-minimal"}, "locale": c["LOCALE"], "timezone": c["TIMEZONE"],
            "keyboard": {"layout": c["KEYBOARD"]},
            "identity": {"hostname": name, "username": c["DESKTOP_USER"], "password": password_hash},
            "storage": {"layout": {"name": "direct"}},
            "refresh-installer": {"update": False},
            "apt": {"geoip": False, "preserve_sources_list": False,
                    "primary": [{"arches": ["amd64"], "uri": "http://archive.ubuntu.com/ubuntu"}]},
            "packages": ["qemu-guest-agent", "ca-certificates", "curl"], "shutdown": "poweroff",
            "user-data": {"ssh_pwauth": False, "runcmd": [
                ["systemctl", "start", "qemu-guest-agent.service"]]},
        }
        if c["DESKTOP_CLIPBOARD"] == "true":
            ai["packages"].append("spice-vdagent")
        return {"meta-data": meta, "user-data": {"autoinstall": ai}}
    wan, lan = ("2", "1") if role == "gateway" else ("3", "2")
    interfaces = []
    for i, ip in enumerate(["10.76.0." + wan, "10.77.0." + lan]):
        subnet = {"type": "static", "address": ip + "/24"}
        if not i:
            subnet.update(gateway="10.76.0.1", dns_nameservers=[c["DNS"]])
        interfaces.append({"type": "physical", "name": ["wan0", "lan0"][i],
                           "mac_address": MAC[role][i], "subnets": [subnet]})
    user = {"hostname": name, "ssh_pwauth": False, "disable_root": True,
            "users": [{"name": "ops", "groups": ["sudo"], "shell": "/bin/bash",
                       "lock_passwd": False, "passwd": password_hash}],
            "bootcmd": [["sh", "-c", "systemctl disable --now ssh.socket ssh.service 2>/dev/null || true"]],
            "package_update": True, "packages": ["qemu-guest-agent", "sudo"],
            "runcmd": [["systemctl", "start", "qemu-guest-agent.service"]]}
    return {"user-data": user, "meta-data": meta,
            "network-config": {"version": 1, "config": interfaces}}


def render(path, c):
    content = path.read_text()
    for key in ("API_DOMAIN", "PANEL_DOMAIN", "PANEL_ALLOW", "UPLINK", "LAN", "WAN_IF",
                "PUBLIC_IP", "LOCALE", "WEBRTC_UDP", "EXPECTED_EXIT_IP", "DESKTOP_USER"):
        content = content.replace("@@" + key + "@@", c[key].replace(",", " "))
    require("@@" not in content, f"Незаполненный шаблон {path.name}")
    return content
