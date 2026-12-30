"""Optional local solvers; heavy dependencies are loaded only when used."""
from __future__ import annotations

from pathlib import Path

ASSETS = Path(__file__).resolve().parent / "assets"


class BundledCaptchaSolver:
    """Adapter for the booking pipeline using the three bundled models.

    Click predictions are experimental. Unsupported glyph counts return None.
    Creating this adapter performs no inference, downloads, or network access.
    """

    def __init__(self, *, device: str = "cpu"):
        self.device = device
        self._login = None
        self._click = {}

    def solve_login_code(self, image_b64: str) -> str | None:
        if self._login is None:
            from .login import LoginCodeSolver
            self._login = LoginCodeSolver(ASSETS / "login")
        return self._login.solve_login_code(image_b64)

    def solve_click_points(
        self, word_bytes: bytes, bg_bytes: bytes, count: int
    ) -> list[tuple[float, float]] | None:
        if count not in (1, 3):
            return None
        if count not in self._click:
            if count == 1:
                from .single import BaselineSolver
                solver = BaselineSolver(ASSETS / "single" / "baseline.npz", device=self.device)
            else:
                from .triple import ThreeGlyphSolver
                solver = ThreeGlyphSolver(ASSETS / "triple" / "click3.npz", device=self.device)
            self._click[count] = solver
        return self._click[count].solve_click_points(word_bytes, bg_bytes, count)
