"""Update just the two about:config values in the desktop user's Firefox Snap."""
import configparser
import fcntl
import json
import os
from pathlib import Path
import re
import sys
import tempfile

WEBGL_PREF = re.compile(r"""^\s*user_pref\s*\(\s*["']webgl\.override-unmasked-(vendor|renderer)["']\s*,""")


def default_profile(root, create):
    index = root / "profiles.ini"
    if not index.exists():
        if not create:
            return None
        if any(root.glob("*/prefs.js")):
            sys.exit("Есть профили без profiles.ini. Проверьте about:profiles в Firefox.")
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        profile = Path(tempfile.mkdtemp(dir=root, suffix=".default"))
        # Snap uses the single legacy default, independent of the Snap revision.
        with index.open("x") as stream:
            stream.write("[General]\nStartWithLastProfile=1\nVersion=2\n\n"
                         f"[Profile0]\nName=default\nIsRelative=1\nPath={profile.name}\nDefault=1\n")
        return profile

    config = configparser.ConfigParser(interpolation=None)
    with index.open(encoding="utf-8-sig") as stream:
        config.read_file(stream)
    profiles = [config[k] for k in config.sections() if re.fullmatch(r"Profile\d+", k)]
    defaults = [p for p in profiles if p.get("Default") == "1"] or profiles
    if len(defaults) != 1:
        sys.exit("Выберите профиль по умолчанию в about:profiles и закройте Firefox.")
    entry = defaults[0]
    profile = root / entry["Path"]
    if (entry.get("IsRelative") != "1" or profile.parent != root or profile.name == ".."
            or profile.is_symlink() or not profile.is_dir()):
        sys.exit("Ожидается локальная папка профиля Firefox Snap. Проверьте about:profiles.")
    return profile


def update(profile, values):
    prefs = profile / "prefs.js"
    overrides = profile / "user.js"
    keys = ("webgl.override-unmasked-vendor", "webgl.override-unmasked-renderer")
    if overrides.exists() and any(WEBGL_PREF.match(line) for line in overrides.read_text().splitlines()):
        sys.exit("В user.js уже есть настройки WebGL. Уберите конфликтующие строки из user.js.")
    if prefs.is_symlink():
        sys.exit("Файл prefs.js является символической ссылкой. Проверьте профиль Firefox.")
    original = prefs.read_bytes().decode() if prefs.exists() else ""
    # Firefox saves one user_pref per line. Preserve all other lines verbatim.
    body = "".join(line for line in original.splitlines(keepends=True) if not WEBGL_PREF.match(line))
    if any(values):
        if body and not body.endswith("\n"):
            body += "\n"
        for key, value in zip(keys, values):
            body += f'user_pref("{key}", {json.dumps(value, ensure_ascii=False)});\n'
    if body != original:
        with tempfile.NamedTemporaryFile(dir=profile, delete=False) as tmp:
            tmp.write(body.encode())
        Path(tmp.name).replace(prefs)


def main():
    os.umask(0o077)
    values = json.loads(sys.argv[1])
    profile = default_profile(Path.home() / "snap/firefox/common/.mozilla/firefox", any(values))
    if profile:
        # Match Firefox's POSIX record lock. A stale .parentlock file is harmless.
        with (profile / ".parentlock").open("a") as lock:
            try:
                fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                sys.exit("Полностью закройте Firefox в Ubuntu и повторите ./deploy.sh webgl.")
            update(profile, values)
    print("Настройки WebGL в Firefox сохранены." if any(values) else "Настройки WebGL в Firefox сброшены.")


if __name__ == "__main__":
    main()
