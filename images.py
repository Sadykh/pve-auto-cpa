"""Pinned installation media, per-instance NoCloud disks, and Ubuntu BIOS boot menu."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile

from settings import require

DEBIAN = ("https://cloud.debian.org/images/cloud/trixie/20261209-2687/"
          "debian-13-generic-amd64-20261209-2687.qcow2",
          "57c43b80ddfa1d097bbc97d4cade1b13e6804bbd292e529354a5abe492e43a4f"
          "9b215f38ec6229cd517621caa2970fba7905a3df5b7869de26faa42e5ad77795")
UBUNTU = ("https://releases.ubuntu.com/24.04/ubuntu-24.04.5.1-desktop-amd64.iso",
          "4da4a0c9035da8e68a59a838674f403f0a54472c78a83b4fb7f78d03588f85a7")


def fetch(media, directory):
    url, expected = media
    path = directory / url.split("/")[-1]
    temp = path.with_suffix(".part")
    if not path.exists():
        print("Загрузка", path.name, flush=True)
        subprocess.run(["curl", "-q", "-fL", "--proto", "=https", "--proto-redir", "=https",
                        "--retry", "3", "-o", temp, url], check=True)
    src = path if path.exists() else temp
    with src.open("rb") as f:
        digest = hashlib.file_digest(f, "sha256" if len(expected) == 64 else "sha512")
    require(digest.hexdigest() == expected, f"Не совпала контрольная сумма {src}")
    if src != path:
        os.replace(src, path)
    return path


def write_seed(path, fields):
    with tempfile.TemporaryDirectory() as tmp:
        for name, value in fields.items():
            header = "#cloud-config\n" if name == "user-data" else ""
            Path(tmp, name).write_text(header + json.dumps(value, indent=2) + "\n")
        output = path.with_suffix(".part")
        subprocess.run(["xorriso", "-as", "mkisofs", "-quiet", "-J", "-r", "-V", "cidata",
                        "-o", output, tmp], check=True)
        output.chmod(0o600)
        os.replace(output, path)


def installer(source, target):
    # Keep the stock El Torito/partition metadata, replace only the GRUB menu + its checksum.
    partial = target.with_suffix(".part")
    partial.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        grub, sums = Path(tmp, "grub.cfg"), Path(tmp, "md5sum.txt")
        subprocess.run(["xorriso", "-osirrox", "on", "-indev", source,
                        "-extract", "/boot/grub/grub.cfg", grub,
                        "-extract", "/md5sum.txt", sums], check=True)
        require("/casper/vmlinuz" in grub.read_text() and "/casper/initrd" in grub.read_text(),
                "Неожиданная структура Ubuntu ISO")
        grub.chmod(0o644)
        grub.write_text("""set default=0
set timeout=1
menuentry "Ubuntu Desktop automated installation" {
    linux /casper/vmlinuz autoinstall noprompt ---
    initrd /casper/initrd
}
""")
        # ISO's md5sum.txt is a boot-time media check only. The original is pinned by SHA256.
        md5 = hashlib.md5(grub.read_bytes(), usedforsecurity=False).hexdigest()
        sums.chmod(0o644)
        sums.write_text("".join(md5 + line[32:] if line.rstrip().endswith("/boot/grub/grub.cfg")
                                else line for line in sums.read_text().splitlines(True)))
        subprocess.run(["xorriso", "-indev", source, "-outdev", partial,
                        "-map", grub, "/boot/grub/grub.cfg", "-map", sums, "/md5sum.txt",
                        "-boot_image", "any", "replay", "-commit", "-end"], check=True)
        os.replace(partial, target)
