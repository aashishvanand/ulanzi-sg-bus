from PIL import Image, ImageDraw

import generate_transport_icon as gen


def test_generator_writes_both_sizes_from_a_synthetic_image(monkeypatch, tmp_path):
    # a yellow ellipse on teal, not the real (trademarked) mark
    src = Image.new("RGB", (186, 100), (0, 110, 110))
    ImageDraw.Draw(src).ellipse((20, 15, 165, 85), fill=(255, 209, 77))
    src.save(tmp_path / "icon.jpeg")
    out = tmp_path / "icons"
    monkeypatch.setattr(gen, "SRC", str(tmp_path / "icon.jpeg"))
    monkeypatch.setattr(gen, "OUT_DIR", str(out))
    gen.main()
    for size in (8, 16):
        with Image.open(out / f"transport_icon_{size}.gif") as img:
            assert img.format == "GIF" and img.size == (size, size)
            assert len(img.convert("RGB").getcolors()) == 2  # mark and background both present
