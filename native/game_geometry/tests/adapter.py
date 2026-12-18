"""Black-box checks against the compiled adapter, independent of the six assets."""
from pathlib import Path
import subprocess
import tempfile
import numpy as np
root = Path(__file__).resolve().parents[1]/"bin"
views = root/"views.txt"


def check(edges):
    # Two sheets meeting along a line of 'edges' overloaded edges.
    points, faces, owners = [], [], []
    for plane in range(2):
        base = len(points)
        for i in range(edges+1):
            for j in range(3):
                u, v = i/4, (j-1)/4
                owners.append(3*i+1 if j == 1 else len(points))
                points.append((u, 0, v) if plane else (u, v, 0))
                k = base+3*i+j
                if i < edges and j < 2:
                    faces.extend([(k, k+3, k+1), (k+1, k+3, k+4)])
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        with (folder/"input.bin").open("wb") as fp:
            np.array([len(points), len(faces)], "<i4").tofile(fp)
            np.array(points, "<f4").tofile(fp)
            np.array(faces, "<i4").tofile(fp)
        np.array(owners, "<i4").tofile(folder/"copies.bin")
        # No view file is available in the no-candidate case.
        path = views if edges > 1 else folder/"missing.txt"
        msg = subprocess.check_output([root/"route", path], cwd=folder, text=True, timeout=60)
        info = dict(item.split("=") for item in msg.split())
        assert info["route"] == "A" and int(info["overloaded"]) == edges
        assert int(info["candidates"]) == edges-1
        assert int(info["probes"]) == 2*(edges-1)
        assert int(info["maps"]) == (26 if edges > 1 else 0)
        assert (int(info["rays"]) > 0) == (edges > 1)
        assert info["pits"] == info["gaps"] == "0"
        print(msg.strip())


if __name__ == "__main__":
    for edges in (1, 2, 3):
        check(edges)
