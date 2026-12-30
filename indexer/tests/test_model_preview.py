import io
import os
import zipfile

import numpy as np
from stl import Mode, mesh

from ebook_indexer import model_preview
from ebook_indexer.model_preview import pick_preview
from tests.conftest import jpeg_bytes


def noise_png(n_bytes: int, seed: int = 0) -> bytes:
    """Valid PNG of roughly n_bytes (incompressible noise)."""
    from PIL import Image

    side = max(8, int((n_bytes / 3) ** 0.5))
    rng = np.random.default_rng(seed)
    arr = rng.integers(0, 256, (side, side, 3), dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, format="PNG")
    return buf.getvalue()


def stl_bytes(n_triangles: int = 12, ascii_mode: bool = False) -> bytes:
    rng = np.random.default_rng(1)
    m = mesh.Mesh(np.zeros(n_triangles, dtype=mesh.Mesh.dtype))
    if n_triangles == 12:
        cube = np.array(
            [[x, y, z] for x in (0, 1) for y in (0, 1) for z in (0, 1)], dtype=float
        )
        faces = [
            (0, 1, 3), (0, 3, 2), (4, 6, 7), (4, 7, 5), (0, 4, 5), (0, 5, 1),
            (2, 3, 7), (2, 7, 6), (0, 2, 6), (0, 6, 4), (1, 5, 7), (1, 7, 3),
        ]
        for i, f in enumerate(faces):
            m.vectors[i] = cube[list(f)]
    else:
        m.vectors[:] = rng.random((n_triangles, 3, 3))
    buf = io.BytesIO()
    m.save("x.stl", fh=buf, mode=Mode.ASCII if ascii_mode else Mode.BINARY)
    return buf.getvalue()


def make_zip(tmp_path, files: dict[str, bytes]):
    p = tmp_path / "set.zip"
    with zipfile.ZipFile(p, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return p


def capture(monkeypatch):
    seen = []

    def fake(image_bytes, width=400):
        seen.append(image_bytes)
        return b"RIFFxxxxWEBP"

    monkeypatch.setattr(model_preview, "thumbnail_webp", fake)
    return seen


def test_prefers_named_render_over_larger_image(tmp_path, monkeypatch):
    seen = capture(monkeypatch)
    big, render = noise_png(50_000, 1), noise_png(20_000, 2)
    z = make_zip(tmp_path, {"big.png": big, "Goblin_render.jpg": render})
    assert pick_preview(z, "Goblin", None)
    assert seen == [render]


def test_set_name_match_ignores_punctuation(tmp_path, monkeypatch):
    seen = capture(monkeypatch)
    big, named = noise_png(50_000, 1), noise_png(20_000, 2)
    z = make_zip(tmp_path, {"big.png": big, "dragon-lord.png": named})
    assert pick_preview(z, "Dragon Lord!", None)
    assert seen == [named]


def test_largest_wins_among_equals_and_small_ignored(tmp_path, monkeypatch):
    seen = capture(monkeypatch)
    a, b, tiny = noise_png(15_000, 1), noise_png(30_000, 2), jpeg_bytes(size=(10, 10))
    z = make_zip(tmp_path, {"a.png": a, "b.png": b, "tiny_render.png": tiny})
    assert pick_preview(z, "Other", None)
    assert seen == [b]


def test_uses_sidecar_when_zip_has_no_images(tmp_path, monkeypatch):
    seen = capture(monkeypatch)
    z = make_zip(tmp_path, {"part.3mf": b"x", "readme.txt": b"hi"})
    side = tmp_path / "side.png"
    side.write_bytes(noise_png(20_000, 3))
    assert pick_preview(z, "S", side)
    assert seen == [side.read_bytes()]


def test_renders_largest_stl_when_no_images(tmp_path):
    z = make_zip(tmp_path, {"small.stl": stl_bytes(12)[:134], "cube.stl": stl_bytes(12)})
    out = pick_preview(z, "S", None)
    assert out[:4] == b"RIFF" and b"WEBP" in out[:16]


def test_renders_ascii_stl(tmp_path):
    z = make_zip(tmp_path, {"cube.stl": stl_bytes(12, ascii_mode=True)})
    out = pick_preview(z, "S", None)
    assert out[:4] == b"RIFF" and b"WEBP" in out[:16]


def test_returns_none_for_unrenderable_set(tmp_path):
    z = make_zip(tmp_path, {"part.3mf": b"x", "readme.txt": b"hi"})
    assert pick_preview(z, "S", None) is None


def test_corrupt_image_is_skipped(tmp_path):
    z = make_zip(
        tmp_path,
        {"cover.png": os.urandom(30_000), "other.png": noise_png(20_000, 4)},
    )
    out = pick_preview(z, "S", None)
    assert out[:4] == b"RIFF"


def test_corrupt_zip_falls_through_to_sidecar(tmp_path, monkeypatch):
    seen = capture(monkeypatch)
    z = tmp_path / "bad.zip"
    z.write_bytes(b"not a zip")
    side = tmp_path / "side.jpg"
    side.write_bytes(noise_png(20_000, 5))
    assert pick_preview(z, "S", side)
    assert len(seen) == 1


def test_huge_stl_is_sampled(tmp_path, monkeypatch):
    monkeypatch.setattr(model_preview, "MAX_TRIANGLES", 50)
    counts = []
    real = model_preview._render_png

    def spy(tris):
        counts.append(len(tris))
        return real(tris)

    monkeypatch.setattr(model_preview, "_render_png", spy)
    z = make_zip(tmp_path, {"big.stl": stl_bytes(500)})
    out = pick_preview(z, "S", None)
    assert out[:4] == b"RIFF"
    assert counts and counts[0] <= 50


def test_sidecar_wins_over_zip_image(tmp_path, monkeypatch):
    seen = capture(monkeypatch)
    z = make_zip(tmp_path, {"Goblin_render.png": noise_png(30_000, 1)})
    side = tmp_path / "side.png"
    side.write_bytes(noise_png(20_000, 3))
    assert pick_preview(z, "Goblin", side)
    assert seen == [side.read_bytes()]


def test_unreadable_sidecar_falls_through_to_zip_image(tmp_path, monkeypatch):
    seen = capture(monkeypatch)
    img = noise_png(30_000, 1)
    z = make_zip(tmp_path, {"Goblin_render.png": img})
    side = tmp_path / "side.png"
    side.write_bytes(b"not an image")
    monkeypatch.setattr(model_preview, "thumbnail_webp",
                        lambda b, width=400: None if b == b"not an image" else b"RIFFxxxxWEBP")
    assert pick_preview(z, "Goblin", side)
