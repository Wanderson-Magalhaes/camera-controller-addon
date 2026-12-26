###############################################################################
# Camera Controller - QR Code encoder
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
"""QR Code (ISO/IEC 18004) with the standard library only.

The connection QR code must appear on every computer, so it cannot depend on
packages downloaded with pip (qrcode, Pillow): those break when Blender changes its
Python version, when another add-on loads its own copy, or without internet.

Byte mode, error correction level M, versions 1 to 10 (up to 213 bytes); the
connection link needs about 110 bytes.
"""

from __future__ import annotations

# version -> (error correction codewords per block, data codewords of each block), level M
_BLOCKS = {
    1: (10, (16,)),
    2: (16, (28,)),
    3: (26, (44,)),
    4: (18, (32,) * 2),
    5: (24, (43,) * 2),
    6: (16, (27,) * 4),
    7: (18, (31,) * 4),
    8: (22, (38,) * 2 + (39,) * 2),
    9: (22, (36,) * 3 + (37,) * 2),
    10: (26, (43,) * 4 + (44,)),
}
_ALIGNMENT = {1: (), 2: (6, 18), 3: (6, 22), 4: (6, 26), 5: (6, 30), 6: (6, 34),
              7: (6, 22, 38), 8: (6, 24, 42), 9: (6, 26, 46), 10: (6, 28, 50)}
_MASKS = (
    lambda r, c: (r + c) % 2 == 0,
    lambda r, c: r % 2 == 0,
    lambda r, c: c % 3 == 0,
    lambda r, c: (r + c) % 3 == 0,
    lambda r, c: (r // 2 + c // 3) % 2 == 0,
    lambda r, c: (r * c) % 2 + (r * c) % 3 == 0,
    lambda r, c: ((r * c) % 2 + (r * c) % 3) % 2 == 0,
    lambda r, c: ((r + c) % 2 + (r * c) % 3) % 2 == 0,
)

_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x = (_x << 1) ^ (0x11D if _x & 0x80 else 0)
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    return _EXP[_LOG[a] + _LOG[b]] if a and b else 0


def _error_correction(data: list, count: int) -> list:
    """Reed-Solomon remainder of ``data`` for ``count`` codewords."""
    generator = [1]
    for i in range(count):
        generator = [a ^ _gf_mul(b, _EXP[i]) for a, b in zip(generator + [0], [0] + generator)]
    remainder = [0] * count
    for value in data:
        factor = value ^ remainder[0]
        remainder = [a ^ _gf_mul(g, factor) for a, g in zip(remainder[1:] + [0], generator[1:])]
    return remainder


def _codewords(payload: bytes) -> tuple:
    """``(version, interleaved data and error correction codewords)``."""
    for version, (ec_count, blocks) in _BLOCKS.items():
        capacity = sum(blocks)
        count_bits = 8 if version < 10 else 16
        if 4 + count_bits + 8 * len(payload) <= 8 * capacity:
            break
    else:
        raise ValueError(f"{len(payload)} bytes do not fit in the QR code")

    bits = f"0100{len(payload):0{count_bits}b}" + "".join(f"{byte:08b}" for byte in payload)
    bits += "0" * min(4, 8 * capacity - len(bits))
    bits += "0" * (-len(bits) % 8)
    data = [int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)]
    data += [(0xEC, 0x11)[i % 2] for i in range(capacity - len(data))]

    data_blocks, start = [], 0
    for size in blocks:
        data_blocks.append(data[start:start + size])
        start += size
    ec_blocks = [_error_correction(block, ec_count) for block in data_blocks]
    result = [block[i] for i in range(max(blocks)) for block in data_blocks if i < len(block)]
    result += [block[i] for i in range(ec_count) for block in ec_blocks]
    return version, result


def _bch(value: int, generator: int, degree: int) -> int:
    remainder = value << degree
    while remainder.bit_length() > degree:
        remainder ^= generator << (remainder.bit_length() - degree - 1)
    return (value << degree) | remainder


def _function_patterns(version: int) -> list:
    """Matrix with the fixed patterns set and every free module as ``None``."""
    size = 17 + 4 * version
    grid = [[None] * size for _ in range(size)]
    for top, left in ((0, 0), (0, size - 7), (size - 7, 0)):  # finders and their separators
        for r in range(-1, 8):
            for c in range(-1, 8):
                if 0 <= top + r < size and 0 <= left + c < size:
                    ring = max(abs(r - 3), abs(c - 3))
                    grid[top + r][left + c] = ring in (0, 1, 3)
    for i in range(8, size - 8):  # timing
        grid[6][i] = grid[i][6] = i % 2 == 0
    centers = _ALIGNMENT[version]
    for row in centers:
        for col in centers:
            if (row, col) in ((6, 6), (6, size - 7), (size - 7, 6)):
                continue
            for r in range(-2, 3):
                for c in range(-2, 3):
                    grid[row + r][col + c] = max(abs(r), abs(c)) != 1
    if version >= 7:
        info = _bch(version, 0x1F25, 12)
        for i in range(18):
            bit = bool(info >> i & 1)
            grid[i // 3][size - 11 + i % 3] = grid[size - 11 + i % 3][i // 3] = bit
    _format_info(grid, 0)  # reserves the format modules
    return grid


def _format_info(grid: list, mask: int) -> None:
    size = len(grid)
    info = _bch(mask, 0x537, 10) ^ 0x5412  # level M is 00
    for i in range(15):
        bit = bool(info >> i & 1)
        row = i if i < 6 else i + 1 if i < 8 else size - 15 + i
        grid[row][8] = bit
        col = size - 1 - i if i < 8 else 7 if i == 8 else 14 - i
        grid[8][col] = bit
    grid[size - 8][8] = True


def _penalty(grid: list) -> int:
    size = len(grid)
    score = 0
    for lines in (grid, list(zip(*grid))):
        for line in lines:
            text = "".join("1" if cell else "0" for cell in line)
            run, previous = 0, ""
            for char in text + "x":
                if char == previous:
                    run += 1
                    continue
                if run >= 5:
                    score += run - 2
                run, previous = 1, char
            for pattern in ("10111010000", "00001011101"):
                score += 40 * sum(text.startswith(pattern, i) for i in range(size - 10))
    for r in range(size - 1):
        for c in range(size - 1):
            if grid[r][c] == grid[r][c + 1] == grid[r + 1][c] == grid[r + 1][c + 1]:
                score += 3
    dark = sum(map(sum, grid)) * 100 // (size * size)
    return score + 10 * (abs(dark - 50) // 5)


def encode(payload: bytes) -> list:
    """Square matrix of booleans (True = dark), without the quiet zone."""
    version, codewords = _codewords(payload)
    base = _function_patterns(version)
    size = len(base)
    bits = "".join(f"{word:08b}" for word in codewords)

    path = []  # free modules in placement order
    upward = True
    for right in (*range(size - 1, 6, -2), 5, 3, 1):
        for row in range(size - 1, -1, -1) if upward else range(size):
            path += [(row, col) for col in (right, right - 1) if base[row][col] is None]
        upward = not upward
    bits = bits.ljust(len(path), "0")

    best, best_score = None, None
    for index, mask in enumerate(_MASKS):
        grid = [list(row) for row in base]
        for (row, col), bit in zip(path, bits):
            grid[row][col] = (bit == "1") != mask(row, col)
        _format_info(grid, index)
        score = _penalty(grid)
        if best_score is None or score < best_score:
            best, best_score = grid, score
    return best


def to_pixels(matrix: list, scale: int = 4, quiet: int = 4) -> tuple:
    """``(side, flat RGBA floats)``, bottom row first as Blender stores images."""
    white, black = (1.0, 1.0, 1.0, 1.0), (0.0, 0.0, 0.0, 1.0)
    side = (len(matrix) + 2 * quiet) * scale
    margin = white * (quiet * scale)
    pixels = list(white * (side * quiet * scale))
    for row in reversed(matrix):
        line = margin + tuple(v for cell in row for v in (black if cell else white) * scale) + margin
        pixels += line * scale
    pixels += white * (side * quiet * scale)
    return side, pixels
