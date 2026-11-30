"""Check the update operations on disposable bundles without changing the installed app."""
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile


def sign(path, identifier):
    requirements = f'=designated => identifier "{identifier}"'
    subprocess.run(["codesign", "--force", "--sign", "-", "--identifier", identifier, "-r", requirements, str(path)],
                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True)


def bundle(folder, identifier, version, *, capture="jard-capture"):
    app = folder / "Fixture.app"
    macos = app / "Contents/MacOS"
    macos.mkdir(parents=True)
    binary = macos / "fixture"
    shutil.copyfile("/usr/bin/true", binary)
    binary.chmod(0o755)
    (app / "Contents/Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": identifier, "CFBundleVersion": version,
        "CFBundleExecutable": "fixture", "CFBundlePackageType": "APPL",
    }))
    if capture:
        helper = app / "Contents/Helpers/jard-capture"
        helper.parent.mkdir()
        shutil.copyfile("/usr/bin/true", helper)
        helper.chmod(0o755)
        sign(helper, capture)
    sign(app, identifier)
    subprocess.run(["codesign", "--verify", "--deep", "--strict", str(app)], check=True)
    return app


with tempfile.TemporaryDirectory(prefix="update-bundle-") as work:
    root = Path(work)
    identity = "local.jardaudio.update-fixture"
    current = bundle(root / "current", identity, "1.1.0")
    candidate = bundle(root / "candidate", identity, "1.2.0")
    foreign = bundle(root / "foreign", "local.other.fixture", "1.2.0")
    tampered = bundle(root / "tampered", identity, "1.2.0")
    changed_helper = bundle(root / "changed-helper", identity, "1.2.0", capture="other-capture")
    missing_helper = bundle(root / "missing-helper", identity, "1.2.0", capture=None)
    legacy = bundle(root / "legacy", identity, "1.1.0", capture=None)
    (tampered / "Contents/Resources").mkdir()
    with (tampered / "Contents/MacOS/fixture").open("ab") as binary:
        binary.write(b"tampered")
    subprocess.run([sys.argv[1], current, candidate, foreign, tampered, changed_helper, missing_helper, legacy], check=True)
