"""Started by MediaMTX when somebody opens a camera: becomes the ffmpeg that
sends it in. video.py wrote the command to <folder>/<path>.json; MediaMTX gives
the path's name in MTX_PATH. Keeping the command in a file means no camera
address ever passes through MediaMTX's own command line parsing."""

import json
import os
import re
import sys
from pathlib import Path

if __name__ == "__main__":
    name = os.environ.get("MTX_PATH", "")
    if not re.fullmatch(r"[0-9a-f]{20}", name):
        sys.exit("bad path")
    cmd = json.loads((Path(__file__).parent if len(sys.argv) < 2 else Path(sys.argv[1]))
                     .joinpath(name + ".json").read_text(encoding="utf-8"))
    os.execvp(cmd[0], cmd)
