import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import images
import pve
from settings import (ROOT, MAC, ROLES, literal_env, validate, outbound, xray, seed,
                      private_file, render)


def example():
    c = literal_env((ROOT / "config.env.example").read_text())
    return validate(dict(c, API_DOMAIN="api.test.dev", PANEL_DOMAIN="panel.test.dev",
                         PUBLIC_IP="8.8.4.4", PANEL_ALLOW="1.1.1.1/32,8.8.8.8"))


def profile(proto):
    body = (ROOT / "examples" / (proto + ".json")).read_text()
    return outbound(body.replace("192.0.2.10", "8.8.8.8").replace("REPLACE_", "TEST_")
                    .replace("12345678-", "01238126-"))


class ConfigTests(unittest.TestCase):
    def test_invalid_input(self):
        c = example()
        for key, value in [("LOCALE", "$(touch /tmp/bad)"), ("EDGE_ID", c["DESKTOP_ID"]),
                           ("API_DOMAIN", "x.y{"), ("PANEL_ALLOW", "0.0.0.0/0"),
                           ("KEYBOARD", "bad"), ("PUBLIC_IP", "127.0.0.1"), ("TIMEZONE", "../tmp"),
                           ("STORAGE", "bad,extra=arg"), ("LAN", c["WAN_IF"])]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate({**c, key: value})
        with self.assertRaises(ValueError):
            literal_env("KEY=x\nKEY=b")
        with self.assertRaises(ValueError):
            validate(literal_env((ROOT / "config.env.example").read_text()))

    def test_private_permissions(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp, "file")
            path.write_text("data")
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                private_file(path)
            path.chmod(0o600)
            self.assertEqual(private_file(path), "data")

    def test_single_outbound_only(self):
        p = profile("socks")
        for obj in [dict(p, protocol="freedom"), {"outbounds": [p, p]}, dict(p, proxySettings={}),
                    dict(p, streamSettings={"sockopt": {"dialerProxy": "direct"}}),
                    dict(p, routing={}), {}, {"outbounds": []}]:
            with self.assertRaises(ValueError):
                outbound(json.dumps(obj))
        old = {"protocol": "socks", "settings": {"servers": [p["settings"]]}}
        self.assertEqual(outbound(json.dumps({"outbounds": [old]}))["tag"], "isp")

    def test_protocols(self):
        for proto in ("socks", "vless"):
            for mode in ("off", "vless"):
                c = dict(example(), WEBRTC_UDP=mode)
                cfg = xray(c, profile(proto))
                self.assertEqual([o["protocol"] for o in cfg["outbounds"]], [proto, "dns"])
                udp = mode == proto == "vless"
                self.assertEqual("lan-udp" in cfg["routing"]["rules"][1]["inboundTag"], udp)
                self.assertEqual(len(cfg["inbounds"]), 3 if udp else 2)
                if shutil.which("xray"):
                    subprocess.run(["xray", "run", "-test", "-config", "stdin:"],
                                   check=True, input=json.dumps(cfg).encode())

    def test_seed_and_scripts(self):
        c = example()
        for role in ROLES:
            obj = seed(c, role, "hash", "unique-id")
            self.assertNotIn("TEST_PASSWORD", json.dumps(obj))
            if role == "desktop":
                ai = obj["user-data"]["autoinstall"]
                self.assertEqual(ai["shutdown"], "poweroff")
                self.assertEqual(ai["locale"], c["LOCALE"])
            else:
                nets = obj["network-config"]["config"]
                self.assertEqual(tuple(n["mac_address"] for n in nets), MAC[role])
                self.assertNotIn("gateway", nets[1]["subnets"][0])
            data = pve.bundle(c, role)
            self.assertLess(len(data), 1024**2)
            with tarfile.open(fileobj=io.BytesIO(data)) as tar:
                for name in tar.getnames():
                    if name.endswith(".sh"):
                        subprocess.run(["bash", "-n"], input=tar.extractfile(name).read(), check=True)
        caddy = render(ROOT / "guest/edge/Caddyfile", c)
        self.assertIn("remote_ip 1.1.1.1/32 8.8.8.8", caddy)
        self.assertNotIn("/management", caddy)
        self.assertIn(MAC["desktop"][0], (ROOT / "guest/gateway/dnsmasq.conf").read_text())

    @unittest.skipUnless(shutil.which("xorriso"), "optional xorriso")
    def test_seed_iso(self):
        with tempfile.TemporaryDirectory() as tmp:
            iso, extracted = Path(tmp, "seed.iso"), Path(tmp, "out")
            for role in ROLES:
                data = seed(example(), role, "hash", "iid")
                images.write_seed(iso, data)
                subprocess.run(["xorriso", "-osirrox", "on", "-indev", iso, "-extract", "/", extracted],
                               stderr=subprocess.PIPE, check=True)
                raw = (extracted / "user-data").read_text()
                self.assertTrue(raw.startswith("#cloud-config\n"))
                self.assertEqual(json.loads(raw.split("\n", 1)[1]), data["user-data"])
                self.assertEqual({p.name for p in extracted.iterdir()}, set(data))
                shutil.rmtree(extracted)


class WebPortTests(unittest.TestCase):
    def test_uplink_conntrack_status_is_not_a_dnat_rule(self):
        uplink = render(ROOT / "host/network.nft", example())
        self.assertIn("ct status dnat accept", uplink)

        def run(*args):
            if args[0] == "ss":
                return ""
            if "-n" in args:
                return uplink.replace("ct status dnat", "ct status 0x20")
            return uplink

        with patch("pve.run", side_effect=run):
            pve.free_web()

    def test_existing_web_nat_blocks_deployment(self):
        for rule in (render(ROOT / "host/web.nft", example()),
                     "tcp dport 80 redirect to :8080",
                     "tcp dport 443 dnat ip to 10.76.0.5"):
            with self.subTest(rule=rule), patch("pve.run", side_effect=["", rule]):
                with self.assertRaisesRegex(ValueError, "DNAT/redirect"):
                    pve.free_web()

    def test_web_listener_blocks_deployment(self):
        with patch("pve.run", return_value="LISTEN 0 511 0.0.0.0:443 0.0.0.0:*"):
            with self.assertRaisesRegex(ValueError, "занят TCP"):
                pve.free_web()


class DeploymentTests(unittest.TestCase):
    def test_qga_exit_and_stdin(self):
        d = object.__new__(pve.Deployment)
        d.c = example()
        with patch("pve.run", return_value='{"exited":1,"exitcode":1}') as run:
            with self.assertRaises(ValueError):
                d.guest("gateway", "test", data=b"sensitive")
            self.assertNotIn("sensitive", str(run.call_args.args))
            self.assertEqual(run.call_args.kwargs["data"], b"sensitive")
        with patch("pve.run", return_value='{"pid":100}'), self.assertRaises(ValueError):
            d.guest("gateway", "test")

    def test_deploy_and_repeat(self):
        with tempfile.TemporaryDirectory() as tmp, patch("pve.STATE", Path(tmp)), \
                patch("pve.new_check"), patch("pve.free_web"), patch.object(images, "fetch"), \
                patch.object(images, "installer"), patch.object(images, "write_seed"), \
                patch.object(pve.Deployment, "network"), patch.object(pve.Deployment, "firewall"), \
                patch("pve.run") as cmd, contextlib.redirect_stdout(io.StringIO()):
            cfgs, running, calls = {}, set(), []

            def run(*args, **kw):
                calls.append(args)
                if args[:2] == ("pvesm", "path"):
                    return str(Path(tmp, args[2].split("/")[-1]))
                if args[:2] == ("qm", "create"):
                    self.assertNotIn(args[2], cfgs)
                    cfgs[args[2]] = "\n".join(a[2:] + ": " + args[i+1]
                                               for i, a in enumerate(args) if a.startswith("--"))
                if args[:2] == ("qm", "config"):
                    return cfgs[args[2]]
                if args[:2] == ("qm", "start"):
                    running.add(args[2])
                if args[:2] == ("qm", "status"):
                    if args[2] == "101" and "ide2:" in cfgs["101"]:
                        running.discard("101")
                    return "status: running" if args[2] in running else "status: stopped"
                if args[:2] == ("qm", "set") and "--delete" in args:
                    cfgs["101"] = cfgs["101"].replace("ide2:", "removed:")
                if args[:3] == ("qm", "guest", "exec"):
                    return '{"exited":1,"exitcode":0}'
                return ""

            cmd.side_effect = run
            c = example()
            for _ in range(2):
                pve.Deployment(c, "deploy").deploy(profile("socks"))
            self.assertEqual([a[2] for a in calls if a[:2] == ("qm", "create")], ["100","101","102"])
            self.assertNotIn("net1:", cfgs["101"])
            self.assertNotIn(c["UPLINK"], cfgs["101"])
            self.assertEqual(sum("/usr/local/sbin/desktop-outbound" in a for a in calls), 1)
            self.assertNotIn("TEST_PASSWORD", Path(tmp,"state.json").read_text())
            cfgs["100"] = cfgs["100"].replace("uuid=", "uuid=foreign-")
            with self.assertRaises(ValueError):
                pve.Deployment(c, "deploy").deploy(profile("socks"))
            with self.assertRaises(ValueError):
                pve.Deployment(dict(c, EDGE_ID="190"), "deploy")


if __name__ == "__main__":
    unittest.main()
