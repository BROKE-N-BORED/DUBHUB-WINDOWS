"""Build a release zip with real file-type bits (0o100755 / 0o100644),
so GUI extractors keep the installer and .desktop executable. The user
zip carries no tests or build script, files keep their real dates,
and a checksum file is written beside it for you to see."""
import hashlib, sys, time, zipfile
from pathlib import Path
HERE = Path(__file__).parent
INCLUDE = ["agent_farm", "installer.py", "uninstaller.py", "install.sh",
           "Install-DUBHUB.desktop", "pyproject.toml",
           "README.md", "CHANGELOG.md", "icon.png"]
def build(out):
    out = Path(out)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name in INCLUDE:
            p = HERE / name
            files = sorted(p.rglob("*")) if p.is_dir() else [p]
            for f in files:
                if not f.is_file() or "__pycache__" in f.parts: continue
                info = zipfile.ZipInfo(
                    "dubhub/" + str(f.relative_to(HERE)),
                    date_time=time.localtime(f.stat().st_mtime)[:6])
                mode = 0o100755 if f.suffix in (".sh", ".desktop") else 0o100644
                info.external_attr = mode << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                z.writestr(info, f.read_bytes())
    with zipfile.ZipFile(out) as z:
        assert z.testzip() is None
        for i in z.infolist():
            mode = i.external_attr >> 16
            assert mode in (0o100755, 0o100644), (i.filename, oct(mode))
            assert "/tests/" not in i.filename and not i.filename.endswith("build_zip.py")
    digest = hashlib.sha256(out.read_bytes()).hexdigest()
    sidecar = out.with_suffix(out.suffix + ".sha256")
    sidecar.write_text("%s  %s\n" % (digest, out.name))
    print("Checksum (SHA-256): %s\nSaved beside the zip: %s" % (digest, sidecar))
    return out
if __name__ == "__main__":
    print(build(sys.argv[1] if len(sys.argv) > 1 else HERE / "DUBHUB-v2.4.14.zip"))
