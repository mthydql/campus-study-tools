"""Minimal offline inference for the bundled, unmodified ddddocr OCR asset."""
from __future__ import annotations

import base64
import binascii
from io import BytesIO
import json
from pathlib import Path

import numpy as np
import onnxruntime as ort
from PIL import Image, UnidentifiedImageError


def decode_ctc(output: np.ndarray, charset: list[str]) -> str:
    """Collapse repeated labels and blanks in single-image CTC logits."""
    values = np.asarray(output)
    if values.ndim == 3 and values.shape[1] == 1:
        values = values[:, 0, :]
    elif values.ndim == 3 and values.shape[0] == 1:
        values = values[0]
    if values.ndim != 2 or values.shape[1] != len(charset) or not np.isfinite(values).all():
        raise ValueError("Unexpected OCR output")
    previous = None
    text = []
    for value in values.argmax(axis=1):
        index = int(value)
        if index != previous and index != 0:
            text.append(charset[index])
        previous = index
    return "".join(text)


class LoginCodeSolver:
    """Read a base64 image with the generic OCR model."""

    def __init__(self, assets: str | Path):
        assets = Path(assets)
        self.charset = json.loads((assets / "charset_old.json").read_text(encoding="utf-8"))
        if (not isinstance(self.charset, list) or len(self.charset) != 8210
                or self.charset[0] != "" or not all(isinstance(x, str) for x in self.charset)):
            raise ValueError("Invalid OCR charset")
        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        options.log_severity_level = 3
        self.session = ort.InferenceSession(
            str(assets / "common_old.onnx"), sess_options=options,
            providers=["CPUExecutionProvider"],
        )
        self.input_name = self.session.get_inputs()[0].name

    def solve_login_code(self, image_b64: str) -> str | None:
        if not isinstance(image_b64, str) or len(image_b64) > 8_000_000:
            return None
        body = image_b64.split(",", 1)[-1] if image_b64.startswith("data:") else image_b64
        try:
            data = base64.b64decode(body, validate=True)
            with Image.open(BytesIO(data)) as image:
                width, height = image.size
                if width < 1 or height < 1 or width * height > 1_000_000:
                    return None
                target_width = min(512, max(1, int(width * 64 / height)))
                image = image.resize((target_width, 64), Image.Resampling.LANCZOS).convert("L")
                tensor = np.asarray(image, dtype=np.float32)[None, None] / 255.0
        except (binascii.Error, ValueError, OSError, UnidentifiedImageError, Image.DecompressionBombError):
            return None
        result = self.session.run(None, {self.input_name: tensor})[0]
        return decode_ctc(result, self.charset).strip() or None
