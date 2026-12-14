"""Generate local, CPU-specific artifacts. Do not distribute this directory."""
import hashlib
import json
import os
import time
from . import PythonSandbox


def prepare():
    start = time.perf_counter()
    box = PythonSandbox()
    box._prepared = {}
    box.prewarm_full_sessions()
    path = box._local
    path.mkdir(exist_ok=True)
    snapshot = b"".join(buf for _, buf in box.template)
    files = {"guest.cwasm": box.module.serialize(), "numeric.cwasm": box.numeric.serialize(),
             "template.bin": snapshot}
    meta = dict(layout=box._layout, version="0.4.0",
                snapshot=hashlib.sha256(snapshot).hexdigest())
    files["manifest.json"] = json.dumps(meta).encode()
    for name, data in files.items():
        tmp = path / (name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path / name)
    print(f"Prepared {sum(map(len,files.values()))/2**20:.1f} MiB in {time.perf_counter()-start:.3f}s")


if __name__ == "__main__":
    prepare()
