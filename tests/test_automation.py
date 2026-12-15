import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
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
    def test_desktop_options_and_legacy_config(self):
        c = example()
        del c["DESKTOP_PASSWORD"], c["DESKTOP_CLIPBOARD"]
        del c["FIREFOX_WEBGL_VENDOR"], c["FIREFOX_WEBGL_RENDERER"]
        self.assertEqual(validate(c), example())
        value = "test passphrase #$=! with spaces"
        c.update(literal_env("DESKTOP_PASSWORD=" + value))
        self.assertEqual(validate(c)["DESKTOP_PASSWORD"], value)
        for key, val in [("DESKTOP_CLIPBOARD", "maybe"), ("DESKTOP_PASSWORD", " trailing "),
                         ("DESKTOP_PASSWORD", "a\0b"), ("DESKTOP_PASSWORD", "x" * 257)]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate({**c, key: val})

    def test_webgl_config(self):
        c = example()
        renderer = "Mesa Intel(R) UHD Graphics 630 (CFL GT2)"
        c.update(literal_env("FIREFOX_WEBGL_VENDOR=Intel\nFIREFOX_WEBGL_RENDERER=" + renderer))
        self.assertEqual(validate(c)["FIREFOX_WEBGL_RENDERER"], renderer)
        for key in ("FIREFOX_WEBGL_VENDOR", "FIREFOX_WEBGL_RENDERER"):
            for value in ("", " padded", "tab\t", "a\0b", "x" * 257):
                with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, "WEBGL"):
                    validate({**c, key: value})
        with self.assertRaises(ValueError):
            literal_env("LOCALE=en US")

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


class DesktopTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch("pve.STATE", self.state))
        stack.enter_context(patch("pve.new_check"))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.c = dict(example(), DESKTOP_ID="321", DESKTOP_USER="tester")
        self.d = pve.Deployment(self.c, "deploy")
        self.d.stage("desktop", "ready")

    def test_initial_password_and_clipboard(self):
        secret = "test input #$= with spaces"
        for enabled in (True, False):
            c = dict(self.c, DESKTOP_PASSWORD=secret if enabled else "",
                     DESKTOP_CLIPBOARD="true" if enabled else "false")
            d = pve.Deployment(c, "deploy")
            with patch.object(d, "iso", return_value=("seed", self.state / "seed.iso")), \
                    patch.object(d, "owned"), patch("images.write_seed") as write_seed, \
                    patch("pve.run", return_value="test-hash") as cmd:
                d.create("desktop", None, "installer")
            self.assertNotIn(secret, d.file.read_text())
            self.assertNotIn(secret, str(write_seed.call_args))
            ai = write_seed.call_args.args[1]["user-data"]["autoinstall"]
            self.assertEqual(ai["identity"]["password"], "test-hash")
            self.assertEqual("spice-vdagent" in ai["packages"], enabled)
            hash_call, create = cmd.call_args_list
            self.assertEqual(hash_call.args, ("openssl", "passwd", "-6", "-stdin"))
            self.assertNotIn(secret, str(create))
            self.assertEqual(create.args[create.args.index("--vga") + 1],
                             "std,clipboard=vnc" if enabled else "std")
            initial = self.state / "desktop.password"
            if enabled:
                self.assertFalse(initial.exists())
                self.assertEqual(hash_call.kwargs["data"], (secret + "\n").encode())
            else:
                self.assertEqual(initial.read_bytes(), hash_call.kwargs["data"])
                self.assertEqual(initial.stat().st_mode & 0o777, 0o600)

    def test_interactive_password_success_and_failure(self):
        initial = self.state / "desktop.password"
        initial.write_text("initial")
        with patch("pve.sys.stdin.isatty", return_value=True), \
                patch.object(self.d, "active_desktop") as check, patch("pve.subprocess.run") as cmd:
            cmd.side_effect = subprocess.CalledProcessError(1, "qm")
            with self.assertRaises(subprocess.CalledProcessError):
                self.d.change_password()
            self.assertTrue(initial.exists())
            cmd.side_effect = None
            pve.operations(self.d, "password", None)
            check.assert_called()
            cmd.assert_called_with(["qm", "guest", "passwd", "321", "tester"], check=True)
            self.assertEqual(initial.read_text(), "initial")

    def test_desktop_commands_require_owned_running_vm(self):
        with patch("pve.sys.stdin.isatty", return_value=True), \
                patch("pve.subprocess.run") as cmd, patch.object(self.d, "owned") as owned, \
                patch.object(self.d, "running", return_value=False):
            for action in ("password", "clipboard", "webgl"):
                with self.assertRaisesRegex(ValueError, "Запустите Ubuntu"):
                    pve.operations(self.d, action, None)
                owned.assert_called_with("desktop")
            cmd.assert_not_called()

    def test_webgl_new_and_existing_vm(self):
        c = dict(self.c, FIREFOX_WEBGL_VENDOR="Intel", FIREFOX_WEBGL_RENDERER="Mesa Intel(R) UHD 630")
        d = pve.Deployment(c, "webgl")
        self.assertNotIn("WEBGL", d.file.read_text())
        with patch.object(d, "guest") as guest, patch.object(d, "active_desktop") as check:
            pve.operations(d, "webgl", None)
            check.assert_called_once_with()
            apply, page = guest.call_args_list
            self.assertEqual(apply.args[:-1], ("desktop", "runuser", "-u", "tester", "--",
                                               "python3", "-I", "-"))
            self.assertEqual(json.loads(apply.args[-1]), ["Intel", c["FIREFOX_WEBGL_RENDERER"]])
            self.assertEqual(apply.kwargs["data"], (ROOT / "guest/desktop/webgl.py").read_bytes())
            self.assertEqual(page.args[:5], ("desktop", "runuser", "-u", "tester", "--"))
            self.assertIn("$HOME/desktop-test.html", page.args[-1])
            self.assertIn(b"UNMASKED_RENDERER_WEBGL", page.kwargs["data"])
            guest.reset_mock()
            d.webgl(initial=True)
            self.assertEqual(guest.call_args_list, [apply, page])
            guest.reset_mock()
            d.c.update(FIREFOX_WEBGL_VENDOR="", FIREFOX_WEBGL_RENDERER="")
            d.webgl(initial=True)
            self.assertEqual(guest.call_args_list, [page])
            d.webgl()
            self.assertEqual(json.loads(guest.call_args_list[-2].args[-1]), ["", ""])

    def test_clipboard_preserves_display_and_pending_config(self):
        with patch.object(self.d, "active_desktop", return_value="vga: std,memory=64"), \
                patch.object(self.d, "guest") as guest, patch("pve.run") as cmd:
            cmd.return_value = "vga: std,memory=64"
            pve.operations(self.d, "clipboard", None)
            self.assertIn("spice-vdagent", guest.call_args.args[-1])
            cmd.assert_called_with("qm", "set", "321", "--vga", "std,memory=64,clipboard=vnc")
            cmd.reset_mock()
            cmd.return_value = "vga: std,clipboard=vnc,memory=64"
            self.d.clipboard()
            cmd.assert_called_once_with("qm", "config", "321")
            guest.reset_mock()
            self.c["DESKTOP_CLIPBOARD"] = "false"
            self.d.clipboard()
            guest.assert_not_called()
            cmd.assert_called_with("qm", "set", "321", "--vga", "std,memory=64")


class FirefoxTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.root = self.home / "snap/firefox/common/.mozilla/firefox"

    def apply(self, vendor="", renderer="", check=True):
        return subprocess.run([sys.executable, "-I", "-", json.dumps([vendor, renderer])],
                              input=(ROOT / "guest/desktop/webgl.py").read_bytes(),
                              env=dict(os.environ, HOME=str(self.home)), capture_output=True, check=check)

    def test_first_run_and_reset(self):
        self.apply()
        self.assertFalse(self.root.exists())
        renderer = 'Mesa Test "GPU", (A) \\ $HOME'
        self.apply("Test vendor", renderer)
        prefs, = self.root.glob("*/prefs.js")
        self.assertEqual(prefs.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.root / "profiles.ini").stat().st_mode & 0o777, 0o600)
        index = (self.root / "profiles.ini").read_text()
        self.assertIn("Path=" + prefs.parent.name, index)
        original = prefs.read_bytes()
        self.assertIn(json.dumps(renderer), original.decode())
        self.apply("Test vendor", renderer)
        self.assertEqual(prefs.read_bytes(), original)
        self.apply("Intel", "UHD")
        self.assertNotIn(b"Test", prefs.read_bytes())
        self.assertEqual(prefs.read_bytes().count(b"user_pref("), 2)
        self.apply()
        self.assertEqual(prefs.read_bytes(), b"")
        self.assertEqual((self.root / "profiles.ini").read_text(), index)

    def test_existing_profile_and_busy_firefox(self):
        profile = self.root / "main.default"
        profile.mkdir(parents=True)
        other = self.root / "old.default"
        other.mkdir()
        index = ("[Profile0]\nIsRelative=1\nPath=old.default\n\n"
                 "[Profile1]\nIsRelative=1\nPath=main.default\nDefault=1\n")
        (self.root / "profiles.ini").write_text(index)
        prefs = profile / "prefs.js"
        original = b'// Firefox\r\nuser_pref("some.key", 42);\r\n'
        prefs.write_bytes(original)
        with (profile / ".parentlock").open("a") as lock:
            fcntl.lockf(lock, fcntl.LOCK_EX)
            result = self.apply("Intel", "UHD", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("закройте Firefox", result.stderr.decode())
            self.assertEqual(prefs.read_bytes(), original)
        self.apply("Intel", "UHD")
        self.assertIn(b'"Intel"', prefs.read_bytes())
        self.apply()
        self.assertEqual(prefs.read_bytes(), original)
        self.assertFalse((other / "prefs.js").exists())
        self.assertEqual((self.root / "profiles.ini").read_text(), index)
        (profile / "user.js").write_text('user_pref( "webgl.override-unmasked-vendor", "custom");')
        result = self.apply("Intel", "UHD", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"user.js", result.stderr)
        self.assertEqual(prefs.read_bytes(), original)

    def test_ambiguous_default_and_external_profile(self):
        self.root.mkdir(parents=True)
        for index in ("[Profile0]\nIsRelative=1\nPath=..\n",
                      "[Profile0]\nIsRelative=1\nPath=a\n[Profile1]\nIsRelative=1\nPath=b\n"):
            with self.subTest(index=index):
                (self.root / "profiles.ini").write_text(index)
                result = self.apply("Intel", "UHD", check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"about:profiles", result.stderr)
                self.assertEqual(list(self.home.rglob("prefs.js")), [])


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
            c = dict(example(), FIREFOX_WEBGL_VENDOR="Intel", FIREFOX_WEBGL_RENDERER="UHD 630")
            for _ in range(2):
                pve.Deployment(c, "deploy").deploy(profile("socks"))
            self.assertEqual(sum(json.dumps(["Intel", "UHD 630"]) in a for a in calls), 1)
            self.assertEqual([a[2] for a in calls if a[:2] == ("qm", "create")], ["100","101","102"])
            self.assertNotIn("net1:", cfgs["101"])
            self.assertNotIn(c["UPLINK"], cfgs["101"])
            for vmid in ("100", "102"):
                self.assertIn("vga: std\n", cfgs[vmid])
                self.assertNotIn("clipboard=", cfgs[vmid])
            self.assertEqual(sum("/usr/local/sbin/desktop-outbound" in a for a in calls), 1)
            self.assertNotIn("TEST_PASSWORD", Path(tmp,"state.json").read_text())
            cfgs["100"] = cfgs["100"].replace("uuid=", "uuid=foreign-")
            with self.assertRaises(ValueError):
                pve.Deployment(c, "deploy").deploy(profile("socks"))
            with self.assertRaises(ValueError):
                pve.Deployment(dict(c, EDGE_ID="190"), "deploy")


if __name__ == "__main__":
    unittest.main()
