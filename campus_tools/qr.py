"""Zero-dependency ISO/IEC 18004 QR Code SVG generator (Byte mode, ECC Level M, Versions 1–10).

Renders QR codes locally as self-contained SVG without sending payloads
to third-party image services.
"""

from __future__ import annotations

import base64

# Version -> (total_codewords, ec_codewords_per_block, (g1_blocks, g1_data), (g2_blocks, g2_data))
# ISO/IEC 18004 Table 9 for Error Correction Level M (format indicator 0b00).
_VERSION_M: dict[int, tuple[int, int, tuple[int, int], tuple[int, int]]] = {
    1: (26, 10, (1, 16), (0, 0)),
    2: (44, 16, (1, 28), (0, 0)),
    3: (70, 26, (1, 44), (0, 0)),
    4: (100, 18, (2, 32), (0, 0)),
    5: (134, 24, (2, 43), (0, 0)),
    6: (172, 16, (4, 27), (0, 0)),
    7: (196, 18, (4, 31), (0, 0)),
    8: (242, 22, (2, 38), (2, 39)),
    9: (292, 22, (3, 36), (2, 37)),
    10: (346, 26, (4, 43), (1, 44)),
}

# Alignment pattern center coordinates per version (ISO/IEC 18004 Annex E).
_ALIGNMENT: dict[int, tuple[int, ...]] = {
    1: (),
    2: (6, 18),
    3: (6, 22),
    4: (6, 26),
    5: (6, 30),
    6: (6, 34),
    7: (6, 22, 38),
    8: (6, 24, 42),
    9: (6, 26, 46),
    10: (6, 28, 50),
}

# Precomputed GF(256) exp/log tables with primitive polynomial x^8 + x^4 + x^3 + x^2 + 1 (0x11d).
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _field_product(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _generator_coefficients(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        root = _GF_EXP[i]
        nxt = [0] * (len(poly) + 1)
        for j, coef in enumerate(poly):
            nxt[j] ^= coef
            nxt[j + 1] ^= _field_product(coef, root)
        poly = nxt
    return poly


def _parity_bytes(data: list[int], ec_len: int) -> list[int]:
    gen = _generator_coefficients(ec_len)
    rem = list(data) + [0] * ec_len
    for i in range(len(data)):
        factor = rem[i]
        if factor != 0:
            for j in range(1, len(gen)):
                rem[i + j] ^= _field_product(gen[j], factor)
    return rem[len(data) :]


def _smallest_version(byte_len: int) -> int:
    for ver in range(1, 11):
        _, _, (b1, d1), (b2, d2) = _VERSION_M[ver]
        data_bytes = b1 * d1 + b2 * d2
        count_bits = 8 if ver <= 9 else 16
        # 4-bit mode (0100) + count_bits + payload bits must fit inside data_bytes * 8.
        if 4 + count_bits + byte_len * 8 <= data_bytes * 8:
            return ver
    raise ValueError(f"QR payload too large ({byte_len} bytes, max 213 bytes)")


def _payload_bytes(payload: bytes, ver: int) -> list[int]:
    _, ec_len, (b1, d1), (b2, d2) = _VERSION_M[ver]
    data_cap = b1 * d1 + b2 * d2
    bits: list[int] = []

    def append_bits(val: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    append_bits(0b0100, 4)  # Byte mode
    append_bits(len(payload), 8 if ver <= 9 else 16)
    for byte in payload:
        append_bits(byte, 8)

    cap_bits = data_cap * 8
    term = min(4, cap_bits - len(bits))
    append_bits(0, term)
    while len(bits) % 8:
        bits.append(0)

    data_cw: list[int] = []
    for i in range(0, len(bits), 8):
        v = 0
        for b in bits[i : i + 8]:
            v = (v << 1) | b
        data_cw.append(v)

    pad = (0xEC, 0x11)
    pi = 0
    while len(data_cw) < data_cap:
        data_cw.append(pad[pi])
        pi ^= 1

    blocks: list[list[int]] = []
    ecs: list[list[int]] = []
    pos = 0
    for count, size in ((b1, d1), (b2, d2)):
        for _ in range(count):
            blk = data_cw[pos : pos + size]
            pos += size
            blocks.append(blk)
            ecs.append(_parity_bytes(blk, ec_len))

    out: list[int] = []
    max_data = max(len(b) for b in blocks)
    for i in range(max_data):
        for blk in blocks:
            if i < len(blk):
                out.append(blk[i])
    for i in range(ec_len):
        for ec in ecs:
            out.append(ec[i])
    return out


def _format_bits(mask_id: int) -> int:
    # ECC Level M -> 0b00, combined with 3-bit mask_id.
    data = (0b00 << 3) | (mask_id & 0b111)
    rem = data << 10
    for shift in range(4, -1, -1):
        if rem & (1 << (shift + 10)):
            rem ^= 0x537 << shift
    return ((data << 10) | rem) ^ 0x5412


def _version_bits(ver: int) -> int:
    rem = ver << 12
    for shift in range(5, -1, -1):
        if rem & (1 << (shift + 12)):
            rem ^= 0x1F25 << shift
    return (ver << 12) | rem


def _fixed_patterns(ver: int) -> tuple[list[list[bool]], list[list[bool]]]:
    n = 17 + 4 * ver
    grid = [[False] * n for _ in range(n)]
    func = [[False] * n for _ in range(n)]

    def reserve_module(r: int, c: int, dark: bool) -> None:
        if 0 <= r < n and 0 <= c < n:
            grid[r][c] = dark
            func[r][c] = True

    def draw_locator(top: int, left: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if 0 <= r < n and 0 <= c < n:
                    inside = 0 <= dr <= 6 and 0 <= dc <= 6
                    dark = inside and (dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4))
                    reserve_module(r, c, dark)

    draw_locator(0, 0)
    draw_locator(0, n - 7)
    draw_locator(n - 7, 0)

    # Timing patterns
    for i in range(8, n - 8):
        dark = i % 2 == 0
        reserve_module(6, i, dark)
        reserve_module(i, 6, dark)

    # Alignment patterns (skip only the three finder corners)
    coords = _ALIGNMENT[ver]
    for r in coords:
        for c in coords:
            if (
                (r == coords[0] and c == coords[0])
                or (r == coords[0] and c == coords[-1])
                or (r == coords[-1] and c == coords[0])
            ):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    dark = max(abs(dr), abs(dc)) != 1
                    reserve_module(r + dr, c + dc, dark)

    # Reserve format info areas and dark module
    for i in range(9):
        if i != 6:
            reserve_module(8, i, False)
            reserve_module(i, 8, False)
    for i in range(8):
        reserve_module(8, n - 1 - i, False)
        reserve_module(n - 1 - i, 8, False)
    reserve_module(n - 8, 8, True)

    # Version info for v >= 7
    if ver >= 7:
        vbits = _version_bits(ver)
        for i in range(18):
            dark = bool((vbits >> i) & 1)
            r = i // 3
            c = n - 11 + (i % 3)
            reserve_module(r, c, dark)
            reserve_module(c, r, dark)

    return grid, func


def _write_payload(grid: list[list[bool]], func: list[list[bool]], codewords: list[int]) -> None:
    n = len(grid)
    bit_idx = 0
    total_bits = len(codewords) * 8
    up = True
    col = n - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(n - 1, -1, -1) if up else range(n)
        for row in rows:
            for dc in (0, -1):
                c = col + dc
                if not func[row][c]:
                    if bit_idx < total_bits:
                        cw = codewords[bit_idx >> 3]
                        grid[row][c] = bool((cw >> (7 - (bit_idx & 7))) & 1)
                        bit_idx += 1
                    else:
                        grid[row][c] = False
        up = not up
        col -= 2


def _mask_at(mask_id: int, r: int, c: int) -> bool:
    if mask_id == 0:
        return (r + c) % 2 == 0
    if mask_id == 1:
        return r % 2 == 0
    if mask_id == 2:
        return c % 3 == 0
    if mask_id == 3:
        return (r + c) % 3 == 0
    if mask_id == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask_id == 5:
        return ((r * c) % 2 + (r * c) % 3) == 0
    if mask_id == 6:
        return (((r * c) % 2 + (r * c) % 3) % 2) == 0
    return (((r + c) % 2 + (r * c) % 3) % 2) == 0


def _write_format(grid: list[list[bool]], mask_id: int) -> None:
    n = len(grid)
    fbits = _format_bits(mask_id)

    # Bit 14 -> MSB placed first along top-left & split copies
    def format_bit(pos: int) -> bool:
        return bool((fbits >> pos) & 1)

    for i in range(6):
        grid[8][i] = format_bit(14 - i)
    grid[8][7] = format_bit(8)
    grid[8][8] = format_bit(7)
    grid[7][8] = format_bit(6)
    for i in range(6):
        grid[5 - i][8] = format_bit(5 - i)

    for i in range(7):
        grid[n - 1 - i][8] = format_bit(14 - i)
    for i in range(8):
        grid[8][n - 8 + i] = format_bit(7 - i)


def _mask_cost(grid: list[list[bool]]) -> int:
    n = len(grid)
    score = 0

    # Rule 1: adjacent modules in row/col of same color
    for r in range(n):
        run_c = grid[r][0]
        run_len = 1
        for c in range(1, n):
            if grid[r][c] == run_c:
                run_len += 1
            else:
                if run_len >= 5:
                    score += run_len - 2
                run_c = grid[r][c]
                run_len = 1
        if run_len >= 5:
            score += run_len - 2

    for c in range(n):
        run_c = grid[0][c]
        run_len = 1
        for r in range(1, n):
            if grid[r][c] == run_c:
                run_len += 1
            else:
                if run_len >= 5:
                    score += run_len - 2
                run_c = grid[r][c]
                run_len = 1
        if run_len >= 5:
            score += run_len - 2

    # Rule 2: 2x2 blocks of same color
    for r in range(n - 1):
        row0 = grid[r]
        row1 = grid[r + 1]
        for c in range(n - 1):
            v = row0[c]
            if v == row0[c + 1] == row1[c] == row1[c + 1]:
                score += 3

    # Rule 3: finder-like patterns 1:1:3:1:1 with 4 light modules on either side
    pat1 = (True, False, True, True, True, False, True, False, False, False, False)
    pat2 = (False, False, False, False, True, False, True, True, True, False, True)
    for r in range(n):
        row = grid[r]
        for c in range(n - 10):
            seg = tuple(row[c : c + 11])
            if seg == pat1 or seg == pat2:
                score += 40
    for c in range(n):
        col = [grid[r][c] for r in range(n)]
        for r in range(n - 10):
            seg = tuple(col[r : r + 11])
            if seg == pat1 or seg == pat2:
                score += 40

    # Rule 4: proportion of dark modules
    dark = sum(1 for row in grid for v in row if v)
    total = n * n
    k = abs(dark * 20 - total * 10) // total
    score += k * 10
    return score


def encode_modules(text: str) -> list[list[bool]]:
    """Encode text into a square boolean matrix (True = dark module)."""
    payload = text.encode("utf-8")
    if not payload:
        raise ValueError("QR text cannot be empty")
    ver = _smallest_version(len(payload))
    codewords = _payload_bytes(payload, ver)
    base, func = _fixed_patterns(ver)
    _write_payload(base, func, codewords)

    best_grid: list[list[bool]] | None = None
    best_score = 10**9
    n = len(base)
    for mask_id in range(8):
        cand = [
            [(not base[r][c]) if (not func[r][c] and _mask_at(mask_id, r, c)) else base[r][c] for c in range(n)]
            for r in range(n)
        ]
        _write_format(cand, mask_id)
        sc = _mask_cost(cand)
        if sc < best_score:
            best_score = sc
            best_grid = cand
    assert best_grid is not None
    return best_grid


def render_svg(text: str, quiet: int = 4) -> str:
    """Render a crisp monochrome SVG QR code for the given text."""
    matrix = encode_modules(text)
    n = len(matrix)
    size = n + quiet * 2
    parts: list[str] = []
    for r, row in enumerate(matrix):
        c = 0
        while c < n:
            if row[c]:
                start = c
                while c < n and row[c]:
                    c += 1
                parts.append(f"M{start + quiet} {r + quiet}h{c - start}v1h-{c - start}z")
            else:
                c += 1
    path = "".join(parts)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" '
        f'width="240" height="240" shape-rendering="crispEdges">'
        f'<rect width="{size}" height="{size}" fill="#ffffff"/>'
        f'<path d="{path}" fill="#111827"/></svg>'
    )


def svg_data_url(text: str, quiet: int = 4) -> str:
    """Return a data:image/svg+xml;base64,... URI safe for <img src=...>."""
    raw = render_svg(text, quiet=quiet).encode("utf-8")
    return "data:image/svg+xml;base64," + base64.b64encode(raw).decode("ascii")
