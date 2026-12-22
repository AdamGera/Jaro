"""Build the Jaro desktop package for Debian, Ubuntu, or Fedora."""

import argparse
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from package_files import ROOT, install, release_metadata, stage_workspace

APP_ID = "local.jardaudio.desktop"
PACKAGE_ROOT = "/usr/lib/jaro"
PYTHON_VERSION = f"{sys.version_info[0]}.{sys.version_info[1]}"
SYSTEM_PYTHON = Path(f"/usr/bin/python{PYTHON_VERSION}")
SUPPORTED_TARGETS = {
    ("ubuntu", "24.04"): (3, 12),
    ("debian", "13"): (3, 13),
    ("fedora", "44"): (3, 13),
    ("fedora", "45"): (3, 13),
}
ARCHITECTURES = {"x86_64": "amd64", "aarch64": "arm64"}
ELF_MACHINES = {"amd64": b"\x3e\x00", "arm64": b"\xb7\x00"}
RPM_ARCHITECTURES = {"amd64": "x86_64", "arm64": "aarch64"}


def stage_runtime(target, wheelhouse):
    venv = target / "venv"
    binary = venv / "bin/python"
    binary.parent.mkdir(parents=True)
    binary.symlink_to(SYSTEM_PYTHON)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\ninclude-system-site-packages = false\n")
    packages = venv / f"lib/python{PYTHON_VERSION}/site-packages"
    source = ["--no-index", "--find-links", wheelhouse] if wheelhouse else [
        "--index-url", "https://pypi.org/simple", "--find-links", "https://download.pytorch.org/whl/cpu/torch/",
    ]
    subprocess.run([sys.executable, "-m", "pip", "--isolated", "install", *source,
                    "--only-binary=:all:", "--require-hashes", "--no-deps", "--no-compile",
                    "--target", packages, "-r", HERE / "requirements.txt"], check=True)
    # The package only exposes the Jaro commands, never the wheel entry points.
    wheel_scripts = packages / "bin"
    if wheel_scripts.is_dir():
        shutil.rmtree(wheel_scripts)
    environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    subprocess.run([sys.executable, "-m", "pip", "--python", binary, "check"], check=True, env=environment)
    subprocess.run([binary, "-IsB", "-c",
                    "import torch, fastapi, dbus_fast, Xlib; assert torch.version.cuda is None"],
                   check=True, env=environment)


def require_native_binary(path, architecture):
    with path.open("rb") as binary:
        header = binary.read(20)
    if not header.startswith(b"\x7fELF\x02\x01") or header[18:20] != ELF_MACHINES[architecture]:
        raise ValueError(f"Build {path.name} for Linux {architecture} before packaging.")


def stage_host(target, host, architecture):
    binaries = {
        "jaro": host,
        **{name: host.with_name(name) for name in (
            "jaro-pen", "jaro-indicator", "jaro-call-surface", "jaro-focused-window",
            "jaro-airpods", "jaro-compositor-keys", "jaro-wayland-clipboard", "jaro-save-video", "jaro-video", "jaro-library", "jaro-desktop.so", "jaro-pulse-capture",
        )},
    }
    for name, path in binaries.items():
        require_native_binary(path, architecture)
        install(path, target / "bin" / name, 0o755)


def build_deb(stage, work, version, architecture, kind):
    control = stage / "DEBIAN"
    control.mkdir()
    for hook in ("preinst", "prerm", "postinst", "postrm"):
        install(HERE / hook, control / hook, 0o755)
    installed_kib = subprocess.check_output(["du", "-sk", stage], text=True).split()[0]
    layer_shell_dependency = ", libgtk4-layer-shell0" if kind == "debian" else ""
    (control / "control").write_text(
        f"""Package: jaro
Version: {version}
Architecture: {architecture}
Maintainer: Jard <support@jard.ai>
Section: sound
Priority: optional
Installed-Size: {installed_kib}
Depends: python{PYTHON_VERSION}, ffmpeg, libpulse0, pulseaudio-utils, libgtk-4-1, libwebkitgtk-6.0-4, libglib2.0-bin,
 python3-gi, gir1.2-gstreamer-1.0, gstreamer1.0-tools, gstreamer1.0-pipewire, gstreamer1.0-gl,
 gstreamer1.0-plugins-good, gstreamer1.0-plugins-bad,
 libgcc-s1, libstdc++6, libgomp1{layer_shell_dependency}, libx11-6, libxext6, libwayland-client0, libxkbcommon0,
 ca-certificates, curl, openssl, util-linux,
 xclip, wl-clipboard
Recommends: xdg-desktop-portal, at-spi2-core, wtype, pipewire-bin
Homepage: https://www.jard.ai/
Description: Local audio recording, transcription, and dictation
 Jaro records audio and transcribes it on this computer with local models.
"""
    )
    suffix = "_ubuntu24.04" if kind == "ubuntu" else ""
    artifact = work / f"jaro_{version}{suffix}_{architecture}.deb"
    subprocess.run(["dpkg-deb", "--root-owner-group", "-Zzstd", "-z9", "--build", stage, artifact], check=True)
    return artifact


def build_rpm(stage, work, version, revision, architecture, fedora_version):
    arch = RPM_ARCHITECTURES[architecture]
    release = f"{revision}.fc{fedora_version}"
    rpm_dir = work / "rpm"
    subprocess.run([
        "rpmbuild", "-bb", "--target", arch, "--define", f"_topdir {rpm_dir}",
        "--define", f"jaro_payload {stage}", "--define", f"jaro_version {version}",
        "--define", f"jaro_release {release}", str(HERE / "jaro.spec"),
    ], check=True)
    return rpm_dir / "RPMS" / arch / f"jaro-{version}-{release}.{arch}.rpm"


def build(host, dist, output, revision, wheelhouse, sdk):
    release = platform.freedesktop_os_release() if sys.platform == "linux" else {}
    target_os = (release.get("ID"), release.get("VERSION_ID"))
    expected_python = SUPPORTED_TARGETS.get(target_os)
    architecture = ARCHITECTURES.get(platform.machine())
    if (sys.platform != "linux" or architecture is None
            or expected_python is None or sys.version_info[:2] != expected_python):
        raise ValueError("Build on amd64 or arm64 Ubuntu 24.04 with Python 3.12, or Debian 13 or Fedora 44/45 with Python 3.13.")
    version = json.loads((HERE.parent / "app.json").read_bytes())["version"]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("The portable app version must use major.minor.patch.")
    sdk_metadata = json.loads((sdk / "package.json").read_bytes())
    if (sdk_metadata.get("name"), sdk_metadata.get("version")) != ("@native-sdk/cli", "0.11.1"):
        raise ValueError("Supply the pinned Native SDK 0.11.1 package.")
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".jaro-package-", dir=output) as work:
        stage = Path(work) / "package"
        target = stage / PACKAGE_ROOT.removeprefix("/")
        stage_host(target, host, architecture)
        stage_workspace(target, dist)
        kind = target_os[0]
        if kind == "ubuntu":
            library = host.parent.parent / "lib"
            require_native_binary(library / "libgtk4-layer-shell.so.0", architecture)
            install(library / "libgtk4-layer-shell.so.0", target / "lib/libgtk4-layer-shell.so.0")
            install(library / "gtk4-layer-shell-LICENSE", stage / "usr/share/doc/jaro/gtk4-layer-shell-LICENSE")
        release_kind = f"fedora{target_os[1]}" if kind == "fedora" else kind
        release_metadata(target, release_kind, version, revision)
        stage_runtime(target, wheelhouse)
        install(HERE / "launch", target / "bin/launch", 0o755)
        (target / "in-use").touch()
        commands = stage / "usr/bin"
        commands.mkdir(parents=True)
        for name in ("jaro", "jardctl"):
            (commands / name).symlink_to(f"{PACKAGE_ROOT}/bin/launch")
        application = stage / f"usr/share/applications/{APP_ID}.desktop"
        install(HERE / f"{APP_ID}.desktop", application)
        kde_shortcuts_entry = application.with_name(APP_ID)
        kde_shortcuts_entry.write_text(application.read_text(encoding="utf-8") + "NoDisplay=true\n", encoding="utf-8")
        subprocess.run(["desktop-file-validate", application, kde_shortcuts_entry], check=True)
        install(ROOT / "desktop/assets/icon.png", stage / f"usr/share/icons/hicolor/512x512/apps/{APP_ID}.png")
        for name in ("LICENSE", "NOTICE"):
            install(ROOT / name, stage / "usr/share/doc/jaro" / name)
        shutil.copytree(ROOT / "licenses", stage / "usr/share/doc/jaro/licenses")
        for protocol in (HERE / "protocols").glob("*.xml"):
            install(protocol, stage / "usr/share/doc/jaro/licenses/wayland" / protocol.name)
        shutil.copytree(ROOT / "engine/stupase_model/licenses", stage / "usr/share/doc/jaro/licenses/stupase")
        install(ROOT / "engine/stupase_model/NOTICE.md", stage / "usr/share/doc/jaro/licenses/stupase/NOTICE.md")
        install(ROOT / "desktop/build-tools/MODEL-NOTICES.txt", stage / "usr/share/doc/jaro/MODEL-NOTICES.txt")
        install(sdk / "LICENSE", stage / "usr/share/doc/jaro/Native-SDK-LICENSE")
        if kind == "fedora":
            artifact = build_rpm(stage, Path(work), version, revision, architecture, target_os[1])
        else:
            artifact = build_deb(stage, Path(work), f"{version}-{revision}", architecture, kind)
        result = output / artifact.name
        artifact.replace(result)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", type=Path, required=True, help="Built Linux Native SDK executable")
    parser.add_argument("--sdk", type=Path, required=True, help="The pinned @native-sdk/cli package directory")
    parser.add_argument("--dist", type=Path, default=ROOT / "dist", help="Built React workspace")
    parser.add_argument("--out", type=Path, default=ROOT / "desktop/out/portable/linux")
    parser.add_argument("--revision", type=int, default=1, help="Package revision")
    parser.add_argument("--wheelhouse", type=Path, help="Use a local wheelhouse without downloading wheels")
    args = parser.parse_args()
    if args.revision < 1:
        parser.error("The package revision must be positive.")
    os.umask(0o022)
    try:
        print(build(args.host, args.dist, args.out, args.revision, args.wheelhouse, args.sdk))
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
