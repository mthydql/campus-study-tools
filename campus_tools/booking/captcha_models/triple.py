"""Independent three-glyph image matcher; all operations run offline."""
from __future__ import annotations

import io
from itertools import permutations
import math
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
import torch
from torch import nn
from torch.nn import functional as F

BACKGROUND_SIZE = (320, 160)
QUERY_SIZE = (36, 36)
ASSIGNMENTS = np.asarray(list(permutations(range(6), 3)), dtype=np.int64)


def foreground_box(image: Image.Image):
    gray = np.asarray(image.convert("L"))
    low, high = int(gray.min()), int(gray.max())
    if high - low < 3:
        raise ValueError("Hint has no visible foreground")
    mask = gray <= low + 0.65 * (high - low)
    yy, xx = np.where(mask)
    return mask, (int(xx.min()), int(yy.min()), int(xx.max()) + 1, int(yy.max()) + 1)


def split_hint(image: Image.Image) -> list[Image.Image]:
    """Separate three horizontally ordered glyphs using low-ink gaps."""
    rgb = image.convert("RGB")
    mask, (left, top, right, bottom) = foreground_box(rgb)
    width = right - left
    if width < 6:
        raise ValueError("Hint is too narrow for three glyphs")
    columns = mask[top:bottom].sum(0)
    cuts = [left]
    for part in (1, 2):
        expected = left + width * part / 3
        radius = max(1, int(width / 12))
        options = range(max(cuts[-1] + 2, int(expected) - radius), min(right - 1, int(expected) + radius + 1))
        cut = min(options, key=lambda x: (int(columns[x]), abs(x - expected)))
        cuts.append(cut)
    cuts.append(right)
    return [rgb.crop((cuts[i], max(0, top - 2), cuts[i + 1], min(rgb.height, bottom + 2))) for i in range(3)]


def prepare_image(image: Image.Image, *, query: bool) -> torch.Tensor:
    rgb = np.asarray(image.convert("RGB"))
    if query:
        _, (x0, y0, x1, y1) = foreground_box(image)
        rgb = rgb[max(0, y0 - 2):min(rgb.shape[0], y1 + 2), max(0, x0 - 2):min(rgb.shape[1], x1 + 2)]
    rgb = cv2.resize(rgb, QUERY_SIZE if query else BACKGROUND_SIZE, interpolation=cv2.INTER_AREA)
    contrast = np.linalg.norm(rgb.astype(np.float32) - cv2.medianBlur(rgb, 9).astype(np.float32), axis=2) / 255
    rgb = rgb.astype(np.float32) / 255
    dx = np.max(np.abs(cv2.Sobel(rgb, cv2.CV_32F, 1, 0, ksize=3)), axis=2)
    dy = np.max(np.abs(cv2.Sobel(rgb, cv2.CV_32F, 0, 1, ksize=3)), axis=2)
    return torch.from_numpy(np.stack([
        np.clip(plane / max(float(np.percentile(plane, 98)), 1e-3), 0, 1)
        for plane in (dx, dy, contrast)
    ]).copy())


def prepare_hint(image: Image.Image) -> torch.Tensor:
    return torch.stack([prepare_image(glyph, query=True) for glyph in split_hint(image)])


class ThreeGlyphMatcher(nn.Module):
    def __init__(self):
        super().__init__()
        self.encoder = nn.Sequential(
            nn.Conv2d(3, 12, 3, stride=2, padding=1), nn.GroupNorm(3, 12), nn.SiLU(),
            nn.Conv2d(12, 20, 3, stride=2, padding=1), nn.GroupNorm(4, 20), nn.SiLU(),
            nn.Conv2d(20, 20, 3, padding=1), nn.GroupNorm(4, 20), nn.SiLU(),
        )
        self.projection = nn.Conv2d(20, 48, 9)
        self.log_scale = nn.Parameter(torch.tensor(math.log(16.0)))

    def forward(self, backgrounds: torch.Tensor, hints: torch.Tensor) -> torch.Tensor:
        batch = len(backgrounds)
        if hints.shape[1] != 3:
            raise ValueError("Exactly three ordered hint glyphs are required")
        background_features = self.encoder(backgrounds)
        background_embeddings = F.normalize(F.silu(F.conv2d(
            background_features, self.projection.weight, self.projection.bias, padding=4)), dim=1)
        query_features = self.encoder(hints.flatten(0, 1))
        query_embeddings = F.normalize(F.silu(self.projection(query_features)), dim=1).reshape(batch, 3, self.projection.out_channels)
        return torch.einsum("bchw,btc->bthw", background_embeddings, query_embeddings) * self.log_scale.exp().clamp(max=80)


class WideThreeGlyphMatcher(ThreeGlyphMatcher):
    def __init__(self):
        super().__init__()
        self.encoder = nn.Sequential(
            nn.Conv2d(3, 16, 3, stride=2, padding=1), nn.GroupNorm(4, 16), nn.SiLU(),
            nn.Conv2d(16, 32, 3, stride=2, padding=1), nn.GroupNorm(4, 32), nn.SiLU(),
            nn.Conv2d(32, 48, 3, padding=1), nn.GroupNorm(6, 48), nn.SiLU(),
            nn.Conv2d(48, 48, 3, padding=1), nn.GroupNorm(6, 48), nn.SiLU(),
            nn.Dropout2d(0.15),
        )
        self.projection = nn.Conv2d(48, 64, 9)


def ordered_points(maps: np.ndarray, size: tuple[int, int]) -> list[tuple[float, float]]:
    """Select separate spatial proposals and maximize the ordered assignment score."""
    if maps.shape != (3, 40, 80) or not np.isfinite(maps).all():
        raise ValueError("Invalid heatmaps")
    merged = maps.max(axis=0).copy()
    locations = []
    for _ in range(6):
        y, x = np.unravel_index(merged.argmax(), merged.shape)
        locations.append((int(x), int(y)))
        merged[max(0, y - 6):y + 7, max(0, x - 6):x + 7] = -np.inf
    xs, ys = np.asarray(locations).T
    scores = maps[:, ys, xs]
    totals = scores[0, ASSIGNMENTS[:, 0]] + scores[1, ASSIGNMENTS[:, 1]] + scores[2, ASSIGNMENTS[:, 2]]
    choice = ASSIGNMENTS[totals.argmax()]
    return [(min(size[0] - 1, float(xs[i]) * 4 * size[0] / BACKGROUND_SIZE[0]),
             min(size[1] - 1, float(ys[i]) * 4 * size[1] / BACKGROUND_SIZE[1])) for i in choice]


def save_weights(model: ThreeGlyphMatcher, path: Path):
    np.savez_compressed(path, **{name: value.detach().cpu().numpy() for name, value in model.state_dict().items()})


def load_weights(path: str | Path, device: str = "cpu") -> ThreeGlyphMatcher:
    with np.load(path, allow_pickle=False) as arrays:
        if "encoder.0.weight" in arrays and arrays["encoder.0.weight"].shape == (16, 3, 3, 3):
            model = WideThreeGlyphMatcher()
        else:
            model = ThreeGlyphMatcher()
        state = model.state_dict()
        if set(arrays.files) != set(state):
            raise ValueError("Unexpected model tensors")
        for name, tensor in state.items():
            array = arrays[name]
            if array.shape != tuple(tensor.shape) or array.dtype != np.float32 or not np.isfinite(array).all():
                raise ValueError("Invalid model tensor")
            state[name] = torch.from_numpy(array.copy())
    model.load_state_dict(state, strict=True)
    return model.to(device).eval()


class ThreeGlyphSolver:
    """Optional adapter for a caller-supplied booking framework."""

    def __init__(self, weights: str | Path, login_reader=None, device: str = "cpu"):
        self.model = load_weights(weights, device)
        self.device, self.login_reader = device, login_reader

    def solve_login_code(self, image_b64: str):
        return self.login_reader(image_b64) if self.login_reader else None

    @torch.inference_mode()
    def solve_click_points(self, word_bytes: bytes, bg_bytes: bytes, count: int):
        if count != 3:
            return None
        with Image.open(io.BytesIO(word_bytes)) as hint, Image.open(io.BytesIO(bg_bytes)) as background:
            if background.width * background.height > 4_000_000 or hint.width * hint.height > 1_000_000:
                raise ValueError("Image exceeds supported dimensions")
            hints = prepare_hint(hint).unsqueeze(0).to(self.device)
            images = prepare_image(background, query=False).unsqueeze(0).to(self.device)
            maps = self.model(images, hints)[0].cpu().numpy()
            return [(round(x, 2), round(y, 2)) for x, y in ordered_points(maps, background.size)]
