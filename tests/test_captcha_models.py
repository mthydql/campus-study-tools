"""Offline model loading and inference; all images below are synthetic."""
from __future__ import annotations

import base64
import io
import socket

import pytest

np = pytest.importorskip("numpy")
torch = pytest.importorskip("torch")
pytest.importorskip("cv2")
pytest.importorskip("onnxruntime")
pytest.importorskip("PIL")
from PIL import Image, ImageDraw, ImageFont

from campus_tools.booking.captcha_models import ASSETS, BundledCaptchaSolver
from campus_tools.booking.captcha_models.login import LoginCodeSolver, decode_ctc
from campus_tools.booking.captcha_models import single, triple


def png(image):
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


def hint(text):
    image = Image.new("RGB", (48 * len(text), 48), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=36)
    for index, char in enumerate(text):
        draw.text((index * 48 + 5, 0), char, font=font, fill="black")
    return png(image)


def test_ctc_preserves_repeats_separated_by_blank():
    values = np.full((7, 3), -5, dtype=np.float32)
    values[np.arange(7), [1, 1, 0, 1, 2, 2, 0]] = 5
    for output in (values, values[:, None], values[None]):
        assert decode_ctc(output, ["", "a", "b"]) == "aab"
    with pytest.raises(ValueError):
        decode_ctc(np.full((2, 3), np.nan), ["", "a", "b"])


def test_real_bundled_models_infer_without_network(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("Model inference must remain offline")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    threads = torch.get_num_threads()
    torch.set_num_threads(1)
    try:
        solver = BundledCaptchaSolver()
        assert solver._login is None and solver._click == {}
        assert solver.solve_click_points(b"", b"", 2) is None
        assert solver._click == {}
        encoded = base64.b64encode(hint("aB37")).decode("ascii")
        text = solver.solve_login_code(encoded)
        assert isinstance(text, str) and text
        assert solver.solve_login_code("data:image/png;base64," + encoded) == text
        assert solver._click == {}
        background = Image.new("RGB", (320, 160), "lightgray")
        draw = ImageDraw.Draw(background)
        font = ImageFont.load_default(size=36)
        for char, point in zip("ABC", [(15, 15), (130, 90), (260, 30)]):
            draw.text(point, char, font=font, fill="black")
        for count, text in [(1, "A"), (3, "ABC")]:
            points = solver.solve_click_points(hint(text), png(background), count)
            assert len(points) == count
            assert all(0 <= x < 320 and 0 <= y < 160 for x, y in points)
        assert len(set(points)) == 3
        assert isinstance(solver._click[1].model, single.TinyMatcher)
        assert isinstance(solver._click[3].model, triple.WideThreeGlyphMatcher)
        assert sum(p.numel() for p in solver._click[1].model.parameters()) == 84049
        assert sum(p.numel() for p in solver._click[3].model.parameters()) == 288929
    finally:
        torch.set_num_threads(threads)


@pytest.mark.parametrize("value", ["%%%", "", "data:image/png;base64,bm90LWFuLWltYWdl", None])
def test_bad_login_images_return_none(value):
    solver = LoginCodeSolver(ASSETS / "login")
    assert solver.solve_login_code(value) is None


@pytest.mark.parametrize("module,asset", [(single, "single/baseline.npz"), (triple, "triple/click3.npz")])
def test_numpy_models_reject_pickled_tensors(module, asset, tmp_path):
    with np.load(ASSETS / asset, allow_pickle=False) as original:
        arrays = {name: original[name].copy() for name in original.files}
    arrays["log_scale"] = np.asarray({"untrusted": True}, dtype=object)
    target = tmp_path / "invalid.npz"
    np.savez_compressed(target, **arrays)
    with pytest.raises(ValueError):
        module.load_weights(target)
