"""Pick a preview image for a 3D-print model set.

Preference order: the sidecar image (put there deliberately), then the best
image inside the ZIP, then a render of the largest .stl in the ZIP (3MF and OBJ
are not rendered), else None.
"""

import io
import re
import zipfile
from pathlib import Path, PurePosixPath

import numpy as np

from ebook_indexer.covers import thumbnail_webp

MODEL_EXTS = {".stl", ".3mf", ".obj"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}

MIN_IMAGE_BYTES = 10 * 1024
MAX_TRIANGLES = 200_000
MAX_STL_BYTES = 500 * 1024 * 1024  # don't load absurdly large meshes into memory
_KEYWORDS = ("render", "preview", "cover")


def _norm(s: str) -> str:
    return re.sub(r"[\W_]+", "", s).lower()


def _ext(name: str) -> str:
    return PurePosixPath(name).suffix.lower()


def _usable(info: zipfile.ZipInfo) -> bool:
    parts = PurePosixPath(info.filename).parts
    return not info.is_dir() and "__MACOSX" not in parts and not parts[-1].startswith("._")


def _image_candidates(zf: zipfile.ZipFile, set_name: str) -> list[zipfile.ZipInfo]:
    want = _norm(set_name)
    cands = [
        i
        for i in zf.infolist()
        if _usable(i) and _ext(i.filename) in IMAGE_EXTS and i.file_size >= MIN_IMAGE_BYTES
    ]

    def preferred(i: zipfile.ZipInfo) -> bool:
        stem = _norm(PurePosixPath(i.filename).stem)
        return any(k in stem for k in _KEYWORDS) or bool(want and want in stem)

    cands.sort(key=lambda i: (not preferred(i), -i.file_size))
    return cands


def _render_png(triangles: np.ndarray) -> bytes:
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from mpl_toolkits.mplot3d.art3d import Poly3DCollection

    fig = Figure(figsize=(8, 8), dpi=100)
    try:
        FigureCanvasAgg(fig)
        ax = fig.add_subplot(111, projection="3d")
        ax.add_collection3d(
            Poly3DCollection(
                triangles, facecolors="#b0b0b0", edgecolors="#707070", linewidths=0.1
            )
        )
        pts = triangles.reshape(-1, 3)
        lo, hi = pts.min(axis=0), pts.max(axis=0)
        center = (lo + hi) / 2
        half = max(float((hi - lo).max()) / 2, 1e-9)
        ax.set_xlim(center[0] - half, center[0] + half)
        ax.set_ylim(center[1] - half, center[1] + half)
        ax.set_zlim(center[2] - half, center[2] + half)
        ax.set_box_aspect((1, 1, 1))
        ax.view_init(elev=25, azim=-60)
        ax.set_axis_off()
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=100)
        return buf.getvalue()
    finally:
        fig.clear()


def _render_stl(data: bytes) -> bytes | None:
    from stl import mesh

    m = mesh.Mesh.from_file("model.stl", fh=io.BytesIO(data))
    tris = np.asarray(m.vectors, dtype=float)
    if len(tris) == 0:
        return None
    if len(tris) > MAX_TRIANGLES:
        idx = np.linspace(0, len(tris) - 1, MAX_TRIANGLES).astype(int)
        tris = tris[idx]
    return thumbnail_webp(_render_png(tris))


def pick_preview(zip_path: Path, set_name: str, sidecar: Path | None) -> bytes | None:
    """Sidecar image first (put there deliberately), then best in-ZIP image, then an STL render."""
    if sidecar is not None:
        try:
            out = thumbnail_webp(Path(sidecar).read_bytes())
            if out:
                return out
        except Exception:
            pass

    try:
        with zipfile.ZipFile(zip_path) as zf:
            for info in _image_candidates(zf, set_name):
                try:
                    out = thumbnail_webp(zf.read(info))
                except Exception:
                    continue
                if out:
                    return out
    except Exception:
        pass

    try:
        with zipfile.ZipFile(zip_path) as zf:
            stls = sorted(
                (
                    i
                    for i in zf.infolist()
                    if _usable(i) and _ext(i.filename) == ".stl" and i.file_size <= MAX_STL_BYTES
                ),
                key=lambda i: -i.file_size,
            )
            if stls:
                return _render_stl(zf.read(stls[0]))
    except Exception:
        pass
    return None
