"""Download MediaMTX (MIT), the WebRTC server video.py runs: one pinned version,
checked against its SHA-256. Used by the Dockerfile and install.sh:

    python getmediamtx.py <folder>      # puts mediamtx and its LICENSE there

Standard library only: it runs before PrintWarden's own packages are there."""

import hashlib
import io
import os
import platform
import sys
import tarfile
import urllib.request
from pathlib import Path

VERSION = "v1.23.0"
SHA256 = {
    "amd64": "cd82c51ba450f2a495a54e3a2780c63cfe06fc2686ef453171b71759f1c30bbc",
    "arm64": "012019f4a4b63f3b6a0fded157ec849b0731e16a650e074ce0111f6769dbb8ef",
}
ARCH = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}


def main(folder: str) -> int:
    dest = Path(folder)
    stamp = dest / "mediamtx.version"
    arch = ARCH.get(platform.machine().lower())
    if arch is None:
        print(f"no MediaMTX build for {platform.machine()}", file=sys.stderr)
        return 1
    want = f"{VERSION} {arch}"
    if (dest / "mediamtx").is_file() and stamp.is_file() and stamp.read_text().strip() == want:
        return 0
    url = (f"https://github.com/bluenviron/mediamtx/releases/download/{VERSION}/"
           f"mediamtx_{VERSION}_linux_{arch}.tar.gz")
    with urllib.request.urlopen(url, timeout=60) as r:
        data = r.read()
    if hashlib.sha256(data).hexdigest() != SHA256[arch]:
        print("MediaMTX: the download doesn't match its checksum", file=sys.stderr)
        return 1
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        for member, name, mode in (("mediamtx", "mediamtx", 0o755),
                                   ("LICENSE", "mediamtx.LICENSE", 0o644)):
            tmp = dest / (name + ".new")
            tmp.write_bytes(tar.extractfile(member).read())
            tmp.chmod(mode)
            os.replace(tmp, dest / name)      # works while the old one runs
    stamp.write_text(want + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
