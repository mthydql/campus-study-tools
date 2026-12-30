"""Small, independently initialized image-to-image localization experiment.

No network access, pretrained weights, site protocol, or scheduling logic.
"""
from __future__ import annotations

import io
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


def prepare_image(image: Image.Image, *, query: bool) -> torch.Tensor:
    rgb = np.asarray(image.convert("RGB"))
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    if query:
        # Generic foreground extraction against a light, plain background.
        low, high = int(gray.min()), int(gray.max())
        if high - low < 3:
            raise ValueError("Hint image has no visible foreground")
        ys, xs = np.where(gray <= low + 0.65 * (high - low))
        x0, x1 = max(0, int(xs.min()) - 2), min(gray.shape[1], int(xs.max()) + 3)
        y0, y1 = max(0, int(ys.min()) - 2), min(gray.shape[0], int(ys.max()) + 3)
        rgb = rgb[y0:y1, x0:x1]
    rgb = cv2.resize(rgb, QUERY_SIZE if query else BACKGROUND_SIZE, interpolation=cv2.INTER_AREA)
    contrast = np.linalg.norm(rgb.astype(np.float32) - cv2.medianBlur(rgb, 9).astype(np.float32), axis=2) / 255.0
    rgb = rgb.astype(np.float32) / 255.0
    dx = np.max(np.abs(cv2.Sobel(rgb, cv2.CV_32F, 1, 0, ksize=3)), axis=2)
    dy = np.max(np.abs(cv2.Sobel(rgb, cv2.CV_32F, 0, 1, ksize=3)), axis=2)
    channels = []
    for plane in (dx, dy, contrast):
        scale = max(float(np.percentile(plane, 98)), 1e-3)
        channels.append(np.clip(plane / scale, 0, 1))
    return torch.from_numpy(np.stack(channels).copy())


class TinyMatcher(nn.Module):
    """A generic convolution encoder, spatial projection, and cosine matching."""

    def __init__(self):
        super().__init__()
        self.encoder = nn.Sequential(
            nn.Conv2d(3, 12, 3, stride=2, padding=1),
            nn.GroupNorm(3, 12),
            nn.SiLU(),
            nn.Conv2d(12, 20, 3, stride=2, padding=1),
            nn.GroupNorm(4, 20),
            nn.SiLU(),
            nn.Conv2d(20, 20, 3, padding=1),
            nn.GroupNorm(4, 20),
            nn.SiLU(),
        )
        self.log_scale = nn.Parameter(torch.tensor(math.log(16.0)))
        self.projection = nn.Conv2d(20, 48, 9)

    def forward(self, backgrounds: torch.Tensor, queries: torch.Tensor) -> torch.Tensor:
        features = self.encoder(backgrounds)
        query_features = self.encoder(queries)
        background_embedding = F.normalize(F.silu(F.conv2d(
            features, self.projection.weight, self.projection.bias, padding=4)), dim=1)
        query_embedding = F.normalize(F.silu(self.projection(query_features)), dim=1)
        return (background_embedding * query_embedding).sum(1) * self.log_scale.exp().clamp(max=80)


def save_weights(model: TinyMatcher, path: Path) -> None:
    # Arrays only: no pickle, source paths, optimizer state, images, or label metadata.
    arrays = {name: value.detach().cpu().numpy() for name, value in model.state_dict().items()}
    np.savez_compressed(path, **arrays)


def load_weights(path: str | Path, device: str = "cpu") -> TinyMatcher:
    model = TinyMatcher()
    expected = model.state_dict()
    with np.load(path, allow_pickle=False) as arrays:
        if set(arrays.files) != set(expected):
            raise ValueError("Unexpected model tensors")
        state = {}
        for name, tensor in expected.items():
            value = arrays[name]
            if value.shape != tuple(tensor.shape) or value.dtype != np.float32 or not np.isfinite(value).all():
                raise ValueError("Invalid model tensor")
            state[name] = torch.from_numpy(value.copy())
    model.load_state_dict(state, strict=True)
    return model.to(device).eval()


def coordinates(logits: torch.Tensor, size: tuple[int, int]) -> torch.Tensor:
    height, width = logits.shape[-2:]
    index = logits.flatten(1).argmax(1)
    # The padded, stride-four encoder has its first feature centered on pixel zero.
    x = index.remainder(width).float() * 4 / BACKGROUND_SIZE[0] * size[0]
    y = torch.div(index, width, rounding_mode="floor").float() * 4 / BACKGROUND_SIZE[1] * size[1]
    return torch.stack((x.clamp(0, size[0] - 1), y.clamp(0, size[1] - 1)), dim=1)


class BaselineSolver:
    """Optional adapter matching the public framework's solver interface.

    Single-glyph hints only. Login remains a caller-supplied manual function.
    A returned point is a guess, never a guarantee or calibrated confidence.
    """

    def __init__(self, weights: str | Path, login_reader=None, device: str = "cpu"):
        self.model = load_weights(weights, device)
        self.device = device
        self.login_reader = login_reader

    def solve_login_code(self, image_b64: str) -> str | None:
        return self.login_reader(image_b64) if self.login_reader else None

    @torch.inference_mode()
    def solve_click_points(self, word_bytes: bytes, bg_bytes: bytes, count: int):
        if count != 1:
            return None
        with Image.open(io.BytesIO(word_bytes)) as hint, Image.open(io.BytesIO(bg_bytes)) as background:
            background.load()
            hint.load()
            if background.width * background.height > 4_000_000 or hint.width * hint.height > 1_000_000:
                raise ValueError("Image exceeds supported dimensions")
            query_tensor = prepare_image(hint, query=True).unsqueeze(0).to(self.device)
            background_tensor = prepare_image(background, query=False).unsqueeze(0).to(self.device)
            result = coordinates(self.model(background_tensor, query_tensor), background.size)[0].cpu().tolist()
        return [(round(result[0], 2), round(result[1], 2))]
