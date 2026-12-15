"""Single-node Proxmox VE 9 deployment. Never adopt, erase or recreate a VM."""
import argparse
import fcntl
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import time
import uuid

import images
from settings import (ROOT, GUEST, MAC, ROLES, WEBGL_KEYS, literal_env, private_file, render,
                      validate, outbound, require, seed, xray)

STATE = Path("/var/lib/desktop-automation")
HOST = Path("/etc/desktop-automation")
NET = Path("/etc/network/interfaces.d/desktop-automation")
UNIT = Path("/etc/systemd/system/desktop-auto@.service")
SYSCTL = Path("/etc/sysctl.d/90-desktop-automation.conf")
# Only fixed topology belongs in state.json. Never persist the installation password.
NON_TOPOLOGY = {"WEBRTC_UDP", "PANEL_ALLOW", "EXPECTED_EXIT_IP", "API_DOMAIN", "PANEL_DOMAIN",
                "DESKTOP_PASSWORD", "DESKTOP_CLIPBOARD", *WEBGL_KEYS}


def run(*args, data=None, timeout=300):
    proc = subprocess.run(args, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=timeout)
    if proc.returncode:
        raise RuntimeError(f"{args[0]} {args[1]}: " + proc.stderr.decode(errors="replace")[-1000:])
    return proc.stdout.decode().strip()


def save(path, text, mode=0o600):
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text)
    temp.chmod(mode)
    os.replace(temp, path)


def wait(label, check, seconds, interval=5):
    print(label, flush=True)
    until = time.monotonic() + seconds
    last = ""
    while time.monotonic() < until:
        try:
            if check():
                return
        except (ValueError, RuntimeError) as exc:
            last = str(exc)
        time.sleep(interval)
    raise RuntimeError(f"Тайм-аут. {label} {last}")


def bundle(c, role, names=None):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        for path in sorted((GUEST / role).iterdir()):
            if path.name.startswith(".") or not path.is_file() or (names and path.name not in names):
                continue
            require(not path.is_symlink() and re.fullmatch(r"[a-zA-Z0-9.-]+", path.name),
                    "Неожиданный файл сценария")
            body = render(path, c).encode()
            item = tarfile.TarInfo(path.name)
            item.size = len(body)
            archive.addfile(item, io.BytesIO(body))
    return stream.getvalue()


def preflight(c):
    for cmd in ("pveversion", "qm", "pvesh", "pvesm", "nft", "ip", "ss", "ifup", "ifquery",
                "openssl", "curl", "xorriso", "sysctl", "systemctl"):
        require(shutil.which(cmd), f"Не установлена команда {cmd}")
    require(run("pveversion").startswith("pve-manager/9."), "Требуется Proxmox VE 9")
    require(not Path("/etc/network/interfaces.new").exists(), "Есть неприменённые изменения сети")
    require("inet " + c["PUBLIC_IP"] + "/" in run("ip", "-4", "-o", "addr", "show", "dev", c["WAN_IF"]),
            "Адрес не назначен WAN_IF")
    require("dev " + c["WAN_IF"] + " " in run("ip", "-4", "route", "get", "1.1.1.1"),
            "Неверный WAN_IF для внешнего маршрута")
    for kind, key in [("images", "STORAGE"), ("iso", "ISO_STORAGE")]:
        rows = run("pvesm", "status", "--content", kind).splitlines()
        require(any(row.split()[0] == c[key] and row.split()[2] == "active" for row in rows if row),
                f"Проверьте хранилище {key} ({kind})")
    require(re.search(r"(?m)^\s*source(?:-directory)?\s+/etc/network/interfaces\.d(?:/\*)?\s*$",
                      Path("/etc/network/interfaces").read_text()), "Нет source /etc/network/interfaces.d/*")


def new_check(c):
    for p in (NET, UNIT, SYSCTL, HOST):
        require(not p.exists(), f"Существующий путь {p}")
    ids = {c[r.upper() + "_ID"] for r in ROLES}
    rows = json.loads(run("pvesh", "get", "/cluster/resources", "--type", "vm",
                          "--output-format", "json"))
    require(not ids.intersection(str(row["vmid"]) for row in rows), "VM ID уже занят ВМ или CT")
    names = run("ifquery", "--list").splitlines()
    for key in ("UPLINK", "LAN"):
        require(not Path("/sys/class/net", c[key]).exists() and c[key] not in names,
                f"Мост {c[key]} уже существует")
    import ipaddress
    for row in json.loads(run("ip", "-j", "-4", "route", "show", "table", "all")):
        if row.get("dst", "default") in ("default", "0.0.0.0/0"):
            continue
        net = ipaddress.ip_network(row["dst"], strict=False)
        require(not any(net.overlaps(ipaddress.ip_network(f"10.{i}.0.0/24")) for i in (76, 77)),
                f"Пересечение маршрутов с {net}")
    require(not re.search(r"table ip auto_(uplink|web)\b", run("nft", "list", "tables")),
            "Имена таблиц nftables заняты")
    free_web()


def free_web():
    require(not run("ss", "-H", "-ltn", "( sport = :80 or sport = :443 )"),
            "На узле уже занят TCP 80 или 443")
    # Numeric output renders the auto_uplink conntrack match as "ct status 0x20"
    # while preserving actual dnat and redirect statements.
    for rule in run("nft", "-n", "list", "ruleset").splitlines():
        if re.search(r"\b(dnat|redirect)\b", rule) and re.search(r"\b(80|443|http|https)\b", rule):
            raise ValueError("Обнаружен существующий DNAT/redirect 80 или 443. Проверьте nftables")


def display_options(config):
    line = next((l for l in config.splitlines() if l.startswith("vga: ")), None)
    require(line, "Отсутствует параметр vga в конфигурации Ubuntu")
    return line.removeprefix("vga: ").split(",")


class Deployment:
    def __init__(self, c, action):
        self.c = c
        self.file = STATE / "state.json"
        fixed = {k: v for k, v in c.items() if k not in NON_TOPOLOGY}
        if self.file.exists():
            self.s = json.loads(self.file.read_text())
            require(fixed == self.s["config"], "Изменилась топология. Верните исходный config.env")
        else:
            require(action == "deploy", "Нет state.json этого развёртывания")
            new_check(c)
            self.s = {"config": fixed, "id": secrets.token_hex(6), "stages": {}}
            self.commit()

    def commit(self):
        save(self.file, json.dumps(self.s, indent=2) + "\n")

    def stage(self, role, value):
        self.s["stages"][role] = value
        self.commit()

    def vmid(self, role):
        return self.c[role.upper() + "_ID"]

    def name(self, role):
        return "desk-" + self.s["id"] + "-" + role

    def iso(self, filename):
        volume = self.c["ISO_STORAGE"] + ":iso/" + filename + ".iso"
        path = Path(run("pvesm", "path", volume))
        require(path.is_absolute() and path.suffix == ".iso", "Хранилище ISO должно быть файловым")
        path.parent.mkdir(parents=True, exist_ok=True)
        return volume, path

    def owned(self, role):
        vmid = self.vmid(role)
        cfg = run("qm", "config", vmid, "--current", "1")
        require(f"name: {self.name(role)}" in cfg.splitlines()
                and f"smbios1: uuid={self.s[role + '_uuid']}" in cfg.splitlines(),
                f"VM {vmid} не принадлежит этому развёртыванию")
        nets = [l for l in cfg.splitlines() if re.match(r"net\d+:", l)]
        require(len(nets) == len(MAC[role]), f"Изменились сетевые интерфейсы VM {vmid}")
        for i, mac in enumerate(MAC[role]):
            bridge = self.c["LAN" if i or role == "desktop" else "UPLINK"]
            require(any(l.lower().startswith(f"net{i}: virtio={mac.lower()},") and
                        f"bridge={bridge}" in l.split(",") for l in nets), f"Изменена сеть VM {vmid}")
        return cfg

    def firewall(self, name):
        path = HOST / (name + ".nft")
        save(path, render(ROOT / "host" / path.name, self.c))
        run("nft", "-c", "-f", path)
        unit = f"desktop-auto@{name}.service"
        run("systemctl", "enable", unit)
        run("systemctl", "reload-or-restart", unit)

    def network(self):
        body = render(ROOT / "host/interfaces", self.c)
        if not self.s.get("network"):
            print("Настройка изолированных мостов и исходящего NAT", flush=True)
            HOST.mkdir(mode=0o700, exist_ok=True)
            require(not NET.exists() or NET.read_text() == body, "Чужой файл сети")
            save(NET, body, 0o644)
            save(UNIT, (ROOT / "host/firewall.service").read_text(), 0o644)
            run("systemctl", "daemon-reload")
            self.firewall("network")
            for key in ("UPLINK", "LAN"):
                run("ifup", self.c[key])
            save(SYSCTL, "net.ipv4.ip_forward=1\n", 0o644)
            run("sysctl", "-p", SYSCTL)
            self.s["network"] = True
            self.commit()
        require(NET.read_text() == body and run("sysctl", "-n", "net.ipv4.ip_forward") == "1",
                "Сеть хоста изменилась")
        run("nft", "list", "table", "ip", "auto_uplink")
        require(not run("ip", "-4", "-o", "addr", "show", "dev", self.c["LAN"]),
                "Изолированный мост получил IPv4")

    def create(self, role, source, dvd=None):
        c, vmid = self.c, self.vmid(role)
        print(f"Создание VM {vmid} ({role})", flush=True)
        desktop = role == "desktop"
        iso, path = self.iso(self.name(role))
        custom = c["DESKTOP_PASSWORD"] if desktop else ""
        password = custom or secrets.token_hex(16)
        hashed = run("openssl", "passwd", "-6", "-stdin", data=(password + "\n").encode())
        if not custom:
            save(STATE / (role + ".password"), password + "\n")
        self.s[role + "_uuid"] = str(uuid.uuid4())
        self.stage(role, "creating")
        images.write_seed(path, seed(c, role, hashed, self.name(role)))
        args = ["qm", "create", vmid, "--name", self.name(role), "--ostype", "l26",
                "--smbios1", "uuid=" + self.s[role + "_uuid"], "--bios", "seabios",
                "--agent", "enabled=1", "--scsihw", "virtio-scsi-single", "--cpu", "host",
                "--balloon", "0", "--onboot", "0", "--ide0", iso + ",media=cdrom",
                "--serial0", "socket", "--vga",
                "std,clipboard=vnc" if desktop and c["DESKTOP_CLIPBOARD"] == "true" else "std",
                "--startup", f"order={ROLES.index(role)+1},up={45 if role == 'gateway' else 15}"]
        for i, mac in enumerate(MAC[role]):
            bridge = c["LAN" if i or desktop else "UPLINK"]
            args += ["--net" + str(i), f"virtio={mac},bridge={bridge}"]
        if desktop:
            args += ["--cores", c["DESKTOP_CORES"], "--memory", c["DESKTOP_RAM"],
                     "--scsi0", c["STORAGE"] + ":" + c["DESKTOP_DISK"],
                     "--ide2", dvd + ",media=cdrom", "--boot", "order=ide2;scsi0"]
        else:
            args += ["--cores", "2", "--memory", "2048" if role == "gateway" else "1024",
                     "--scsi0", c["STORAGE"] + ":0,import-from=" + str(source),
                     "--boot", "order=scsi0"]
        run(*args, timeout=1200)
        self.owned(role)
        if not desktop:
            run("qm", "disk", "resize", vmid, "scsi0", "24G")
        self.stage(role, "created")

    def running(self, role):
        return run("qm", "status", self.vmid(role)) == "status: running"

    def active_desktop(self):
        require(self.s["stages"].get("desktop") in ("installed", "ready"),
                "Сначала завершите установку Ubuntu")
        current = self.owned("desktop")
        require(self.running("desktop"), f"Запустите Ubuntu (VM {self.vmid('desktop')})")
        run("qm", "guest", "cmd", self.vmid("desktop"), "ping")
        return current

    def change_password(self):
        require(sys.stdin.isatty(), "Запустите password в интерактивном терминале Proxmox")
        self.active_desktop()
        vmid, user = self.vmid("desktop"), self.c["DESKTOP_USER"]
        print("Для ранее созданной связки ключей GNOME может понадобиться старый пароль.")
        print(f"Смена пароля Ubuntu для {user} (VM {vmid}). Введите новый пароль дважды.", flush=True)
        # qm reads and confirms the password on the terminal. Never pass it in argv.
        subprocess.run(["qm", "guest", "passwd", vmid, user], check=True)
        print("Пароль Ubuntu изменён. Новый пароль на узле не сохраняется.")
        if (STATE / "desktop.password").exists():
            print("В desktop.password остался первоначальный пароль. Удалите файл, когда он больше не нужен.")

    def clipboard(self):
        current = display_options(self.active_desktop())
        vmid = self.vmid("desktop")
        enabled = self.c["DESKTOP_CLIPBOARD"] == "true"
        # qm config without --current includes pending edits. Preserve display memory
        # and other options, and never apply unrelated pending changes by rebooting.
        planned = display_options(run("qm", "config", vmid))
        desired = [v for v in planned if not v.startswith("clipboard=")]
        if enabled:
            self.guest("desktop", "/bin/sh", "-ec", """
if ! dpkg-query -W -f='${Status}' spice-vdagent 2>/dev/null | grep -qx 'install ok installed'; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get -o Acquire::Retries=3 update
    apt-get -o Acquire::Retries=3 install -y spice-vdagent
fi
""", timeout=900)
            desired.append("clipboard=vnc")
        if sorted(desired) != sorted(planned):
            run("qm", "set", vmid, "--vga", ",".join(desired))
        if ("clipboard=vnc" in current) != enabled:
            print(f"VM {vmid}. Сохраните работу, полностью выключите Ubuntu и запустите ВМ "
                  "через Proxmox. Автоматического выключения не будет.")
        elif enabled:
            print("Буфер noVNC включён. При необходимости выйдите из сеанса Ubuntu и войдите снова.")
        else:
            print("Буфер noVNC отключён.")

    def webgl(self, *, initial=False):
        desktop = GUEST / "desktop"
        user = self.c["DESKTOP_USER"]
        as_user = ("runuser", "-u", user, "--")
        values = [self.c[key] for key in WEBGL_KEYS]
        # Send literal arguments, never insert browser settings into a shell script.
        if any(values) or not initial:
            print(self.guest("desktop", *as_user, "python3", "-I", "-", json.dumps(values),
                             data=(desktop / "webgl.py").read_bytes()))
        # Keep the local check accessible to the confined Firefox snap on upgrades too.
        self.guest("desktop", *as_user, "/bin/sh", "-ec", """
page=$(mktemp "$HOME/.desktop-test.XXXXXX")
trap 'rm -f "$page"' EXIT
cat > "$page"
mv -fT "$page" "$HOME/desktop-test.html"
""", data=(desktop / "browser.html").read_bytes())

    def guest(self, role, *cmd, data=None, timeout=60):
        args = ["qm", "guest", "exec", self.vmid(role), "--timeout", str(timeout)]
        if data is not None:
            args += ["--pass-stdin", "1"]
        result = json.loads(run(*args, "--", *cmd, data=data, timeout=timeout + 30))
        require(result.get("exited") and result.get("exitcode") == 0,
                f"{role}: " + (result.get("err-data") or "неуспешная команда QEMU Agent")[-650:])
        return result.get("out-data", "").strip()

    def script(self, role, script, names=None):
        # QGA transports a small tar via stdin. No network login, no secrets in arguments.
        cmd = """set -eu
umask 022
dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT
cd "$dir"
tar xzf -
bash "$1" </dev/null
"""
        return self.guest(role, "/bin/bash", "-c", cmd, "setup", script, data=bundle(self.c, role, names),
                          timeout=2400)

    def boot(self, role):
        vmid = self.vmid(role)
        desktop = role == "desktop"
        stage = self.s["stages"][role]
        require(stage != "creating", f"Проверьте прерванное создание VM {vmid} вручную")
        self.owned(role)
        if desktop and stage == "created":
            require(not self.running(role), "Установщик уже запущен вручную")
            cfg = self.owned(role)
            devices = [l.split(":")[0] for l in cfg.splitlines()
                       if re.match(r"(scsi|virtio|sata|ide)\d+:", l)]
            require(sorted(devices) == ["ide0", "ide2", "scsi0"]
                    and "media=cdrom" in next(l for l in cfg.splitlines() if l.startswith("ide0:"))
                    and "media=cdrom" in next(l for l in cfg.splitlines() if l.startswith("ide2:")),
                    "Неожиданная конфигурация дисков установщика")
            self.stage(role, "installing")
            run("qm", "start", vmid)
        if desktop and self.s["stages"][role] == "installing":
            wait("Ubuntu Autoinstall. Ожидание выключения, до 90 минут",
                 lambda: not self.running(role), 5400, 10)
            run("qm", "set", vmid, "--boot", "order=scsi0", "--delete", "ide2,ide0")
            self.iso(self.name("installer"))[1].unlink(missing_ok=True)
            self.stage(role, "installed")
        if not self.running(role):
            run("qm", "start", vmid)
        wait(f"VM {vmid}. Ожидание QEMU Guest Agent и cloud-init",
             lambda: run("qm", "guest", "cmd", vmid, "ping") is not None, 1200)
        self.guest(role, "/bin/sh", "-c",
                   "if command -v cloud-init >/dev/null; then cloud-init status --wait >/dev/null || [ $? = 2 ]; fi",
                   timeout=1200)
        if self.s["stages"][role] != "ready":
            if desktop:
                print(self.script(role, "netcheck.sh"))
            print(f"VM {vmid}. Установка служб", flush=True)
            self.script(role, "setup.sh")
            if desktop:
                self.webgl(initial=True)
            run("qm", "set", vmid, "--onboot", "1")
            if desktop:
                self.iso(self.name(role))[1].unlink(missing_ok=True)
            self.stage(role, "ready")

    def profile(self, out):
        self.owned("gateway")
        cmd = ["/usr/local/sbin/desktop-outbound"]
        data = None
        if out:
            if self.c["WEBRTC_UDP"] == "vless" and out["protocol"] == "vless":
                self.script("gateway", "udp.sh", ["udp.sh", "udp.nft", "udp.service"])
            data = json.dumps(xray(self.c, out)).encode()
        else:
            cmd.append("rollback")
        print(self.guest("gateway", *cmd, data=data, timeout=120), flush=True)

    def routes(self):
        self.owned("edge")
        self.script("edge", "routes.sh", ["Caddyfile", "routes.sh"])
        self.s["routes"] = {k: self.c[k] for k in ("API_DOMAIN", "PANEL_DOMAIN", "PANEL_ALLOW")}
        self.commit()

    def verify_internal(self):
        for role, services in [("gateway", "nftables dnsmasq xray"), ("desktop", "ufw cliproxyapi cpamp"),
                               ("edge", "nftables")]:
            self.owned(role)
            self.guest(role, "sh", "-ec", f"for unit in {services}; do systemctl is-active --quiet $unit; done")
        print(self.script("desktop", "netcheck.sh"))
        self.guest("desktop", "bash", "-ec", """
set -o pipefail
LC_ALL=C ufw status | grep -q 'Status: active'
printf 'Authorization: Bearer %s\\n' "$(cat /etc/cpamp/admin.key)" |
    curl -qfsS --max-time 10 -H @- -o /dev/null http://10.77.0.10:18317/v0/management/config
""")
        self.guest("edge", "bash", "-ec", """
test "$(curl -qsS -o /dev/null --max-time 8 -w '%{http_code}' http://10.77.0.10:8317/v1/models)" = 401
curl -qfsS --max-time 10 -o /dev/null http://10.77.0.10:18317/management.html
""")
        print("С edge доступны оба сервиса. API требует ключ.", flush=True)

    def deploy(self, out):
        stages = self.s["stages"]
        if any(role not in stages for role in ("gateway", "edge")):
            deb = images.fetch(images.DEBIAN, STATE)
        dvd, path = self.iso(self.name("installer"))
        if "desktop" not in stages:
            images.installer(images.fetch(images.UBUNTU, STATE), path)
        self.network()
        for role in ROLES:
            if role not in stages:
                self.create(role, None if role == "desktop" else deb, dvd)
            self.boot(role)
            if role == "gateway":
                if not self.s.get("outbound"):
                    self.profile(out)
                    self.s["outbound"] = True
                    self.commit()
                self.guest(role, "bash", "-ec", """
for unit in dnsmasq xray nftables; do systemctl is-active --quiet "$unit"; done
test "$(sysctl -n net.ipv4.ip_forward)" = 0
dig +short +tries=2 +time=5 @10.77.0.1 -p 1053 example.org A | grep -Eq '^[0-9]+\\.'
""")
        wait("Проверка служб на трёх ВМ", lambda: self.verify_internal() is None, 90)
        self.script("edge", "validate.sh", ["validate.sh", "Caddyfile"])
        if not self.s.get("web"):
            free_web()
            self.firewall("web")
            self.s["web"] = True
            self.commit()
        if self.s.get("routes"):
            update_manager(self)
        self.routes()
        print("Caddy запущен. Проверьте публичный HTTPS с внешнего устройства по README.")


def operations(d, action, out):
    if action == "deploy":
        d.deploy(out)
    elif action == "password":
        d.change_password()
    elif action == "clipboard":
        d.clipboard()
    elif action == "webgl":
        d.active_desktop()
        d.webgl()
    elif action == "status":
        for role in ROLES:
            stage = d.s["stages"].get(role)
            if stage and stage != "creating":
                d.owned(role)
                print(d.vmid(role), role, stage, run("qm", "status", d.vmid(role)))
            else:
                print(role, stage or "не создана")
    elif action in ("proxy", "rollback"):
        d.profile(out)
        if d.s["stages"].get("desktop") == "ready":
            d.owned("desktop")
            try:
                print(d.script("desktop", "netcheck.sh"))
            except (ValueError, RuntimeError) as e:
                raise RuntimeError(f"{e}. DNS проверен, профиль применён. Для отката: ./deploy.sh rollback") from e
    elif action == "routes":
        require(d.s.get("web"), "Сначала завершите deploy")
        update_manager(d)
        d.routes()
    elif action == "verify":
        d.verify_internal()
        run("nft", "list", "table", "ip", "auto_web")
        d.guest("edge", "systemctl", "is-active", "caddy")
        print("Управление CPA по localhost и DNAT проверены. TLS проверяется извне.")
    elif action == "isolation":
        d.verify_internal()
        d.guest("desktop", "curl", "-q4fsS", "--max-time", "10", "-o", "/dev/null",
                "https://1.1.1.1/cdn-cgi/trace")
        # Schedule a restart in the guest even if the host terminal disconnects.
        d.guest("gateway", "systemd-run", "--on-active=90s", "/usr/bin/systemctl", "start", "xray")
        try:
            d.guest("gateway", "systemctl", "stop", "xray")
            d.guest("desktop", "bash", "-ec", """
for url in https://api.ipify.org https://1.1.1.1/cdn-cgi/trace; do
    if curl -q4s --max-time 10 --noproxy '*' -o /dev/null "$url"; then
        echo "Обнаружен выход при выключенном Xray" >&2
        exit 1
    fi
done
""")
        finally:
            d.guest("gateway", "systemctl", "start", "xray")
        print(d.script("desktop", "netcheck.sh"))
        print("При остановке Xray оба запроса завершились ошибкой. Xray снова запущен.")


def update_manager(d):
    if d.s.get("routes", {}).get("PANEL_DOMAIN") != d.c["PANEL_DOMAIN"]:
        d.owned("desktop")
        d.script("desktop", "origin.sh", ["origin.sh", "manager.json"])


def main():
    parser = argparse.ArgumentParser(prog="./deploy.sh", description="Proxmox Desktop automation")
    parser.add_argument("action", nargs="?", default="deploy",
                        choices=["plan", "check", "deploy", "status", "proxy", "rollback",
                                 "routes", "verify", "isolation", "password", "clipboard", "webgl"])
    action = parser.parse_args().action
    try:
        c = validate(literal_env(private_file(ROOT / "config.env")))
        out = None
        if action in ("deploy", "check", "plan", "proxy"):
            out = outbound(private_file(ROOT / "outbound.json"))
            print(f"VM {c['GATEWAY_ID']} → Xray {out['protocol']}, VM {c['DESKTOP_ID']} → Ubuntu "
                  f"{c['LOCALE']} {c['TIMEZONE']}, VM {c['EDGE_ID']} → Caddy", flush=True)
            print(f"{c['API_DOMAIN']} → CPA, {c['PANEL_DOMAIN']} → CPAMP", flush=True)
            if action == "plan":
                return
        require(os.geteuid() == 0, "Запускайте на Proxmox от root")
        if action not in ("password", "clipboard", "webgl"):
            preflight(c)
        if action == "check" and not (STATE / "state.json").exists():
            new_check(c)
            print("Предварительные проверки пройдены")
            return
        STATE.mkdir(mode=0o700, exist_ok=True)
        with (STATE / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            d = Deployment(c, action)
            if action == "check":
                for role in d.s["stages"]:
                    d.owned(role)
                print("Проверена принадлежность существующих ВМ")
                return
            operations(d, action, out)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError, KeyError) as exc:
        sys.exit("Остановлено: " + str(exc))
