"""零外部依赖的轻量 QR Code SVG Data URL 生成器（用于 B 站扫码登录展示）。"""

from __future__ import annotations

import base64
import io

# GF(256) 指数/对数表（多项式 0x11d）
_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _EXP[_i + 255] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _EXP[_LOG[a] + _LOG[b]]


def _rs_gen_poly(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        next_poly = [0] * (len(poly) + 1)
        factor = _EXP[i]
        for j, coef in enumerate(poly):
            next_poly[j] ^= coef
            next_poly[j + 1] ^= _gf_mul(coef, factor)
        poly = next_poly
    return poly


def _rs_remainder(data: list[int], ec_count: int) -> list[int]:
    gen = _rs_gen_poly(ec_count)
    res = list(data) + [0] * ec_count
    for i in range(len(data)):
        coef = res[i]
        if coef != 0:
            for j in range(1, len(gen)):
                res[i + j] ^= _gf_mul(gen[j], coef)
    return res[len(data) :]


# Version 1..10 (EC Level L: 01, format bits=1) 容量与单块/多块 RS 参数
# (version, total_data_bytes, ec_per_block, blocks_g1, data_g1, blocks_g2, data_g2)
_VERSION_TABLE_L: tuple[tuple[int, int, int, int, int, int, int], ...] = (
    (1, 19, 7, 1, 19, 0, 0),
    (2, 34, 10, 1, 34, 0, 0),
    (3, 55, 15, 1, 55, 0, 0),
    (4, 80, 20, 1, 80, 0, 0),
    (5, 108, 26, 1, 108, 0, 0),
    (6, 136, 18, 2, 68, 0, 0),
    (7, 156, 20, 2, 78, 0, 0),
    (8, 194, 24, 2, 97, 0, 0),
    (9, 232, 30, 2, 116, 0, 0),
    (10, 274, 18, 2, 68, 2, 69),
)

_ALIGNMENT_POSITIONS: dict[int, tuple[int, ...]] = {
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

# EC Level L + Mask 0..7 预计算 15-bit 格式信息（含 BCH 与 0x5412 掩码）
_FORMAT_INFO_L: tuple[int, ...] = (
    0x77C4, 0x72F3, 0x7DAA, 0x789D, 0x662F, 0x6318, 0x6C41, 0x6976,
)


def _encode_qr_matrix(text: str) -> list[list[bool]]:
    raw = text.encode("utf-8")
    selected = None
    for row in _VERSION_TABLE_L:
        ver, total_data = row[0], row[1]
        count_bits = 8 if ver < 10 else 16
        # Byte mode header (4 bits) + length (count_bits) + data
        needed_bytes = (4 + count_bits + len(raw) * 8 + 7) // 8
        if needed_bytes <= total_data:
            selected = row
            break
    if selected is None:
        raise ValueError("QR 文本过长，超出支持范围")

    ver, total_data, ec_per_block, b1, d1, b2, d2 = selected
    bits: list[int] = []

    def _push_bits(val: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    _push_bits(0b0100, 4)
    _push_bits(len(raw), 8 if ver < 10 else 16)
    for byte in raw:
        _push_bits(byte, 8)

    max_bits = total_data * 8
    _push_bits(0, min(4, max_bits - len(bits)))
    while len(bits) % 8 != 0:
        bits.append(0)
    pad_bytes = (0xEC, 0x11)
    pad_idx = 0
    while len(bits) < max_bits:
        _push_bits(pad_bytes[pad_idx % 2], 8)
        pad_idx += 1

    data_bytes = [
        sum(bits[i + k] << (7 - k) for k in range(8))
        for i in range(0, len(bits), 8)
    ]

    blocks_data: list[list[int]] = []
    blocks_ec: list[list[int]] = []
    pos = 0
    for count, length in ((b1, d1), (b2, d2)):
        for _ in range(count):
            blk = data_bytes[pos : pos + length]
            pos += length
            blocks_data.append(blk)
            blocks_ec.append(_rs_remainder(blk, ec_per_block))

    codewords: list[int] = []
    max_d = max(len(b) for b in blocks_data)
    for i in range(max_d):
        for blk in blocks_data:
            if i < len(blk):
                codewords.append(blk[i])
    for i in range(ec_per_block):
        for ec in blocks_ec:
            codewords.append(ec[i])

    size = ver * 4 + 17
    modules: list[list[bool | None]] = [[None] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]

    def _set_func(r: int, c: int, dark: bool) -> None:
        if 0 <= r < size and 0 <= c < size:
            modules[r][c] = dark
            is_func[r][c] = True

    def _draw_finder(r0: int, c0: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = r0 + dr, c0 + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                if 0 <= dr <= 6 and 0 <= dc <= 6:
                    dark = (
                        dr in (0, 6)
                        or dc in (0, 6)
                        or (2 <= dr <= 4 and 2 <= dc <= 4)
                    )
                else:
                    dark = False
                _set_func(r, c, dark)

    _draw_finder(0, 0)
    _draw_finder(0, size - 7)
    _draw_finder(size - 7, 0)

    # 对齐图形
    align_pos = _ALIGNMENT_POSITIONS[ver]
    for r in align_pos:
        for c in align_pos:
            if is_func[r][c]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    dark = max(abs(dr), abs(dc)) != 1
                    _set_func(r + dr, c + dc, dark)

    # 时序图形
    for i in range(8, size - 8):
        if not is_func[6][i]:
            _set_func(6, i, i % 2 == 0)
        if not is_func[i][6]:
            _set_func(i, 6, i % 2 == 0)

    # 暗模块与格式保留区
    _set_func(size - 8, 8, True)
    for i in range(9):
        if not is_func[8][i]:
            _set_func(8, i, False)
        if not is_func[i][8]:
            _set_func(i, 8, False)
    for i in range(8):
        if not is_func[8][size - 1 - i]:
            _set_func(8, size - 1 - i, False)
        if not is_func[size - 1 - i][8]:
            _set_func(size - 1 - i, 8, False)

    # 填充数据位
    bit_stream: list[int] = []
    for cw in codewords:
        for shift in range(7, -1, -1):
            bit_stream.append((cw >> shift) & 1)

    bit_idx = 0
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not is_func[r][c]:
                    val = bit_stream[bit_idx] if bit_idx < len(bit_stream) else 0
                    bit_idx += 1
                    modules[r][c] = bool(val)
        upward = not upward
        col -= 2

    # 仅使用 Mask 0 ( (r + c) % 2 == 0 )，简洁且对 URL 二维码识别稳定
    best_mask = 0
    for r in range(size):
        for c in range(size):
            if not is_func[r][c] and (r + c) % 2 == 0:
                modules[r][c] = not bool(modules[r][c])

    # 写入格式信息
    fmt = _FORMAT_INFO_L[best_mask]
    for i in range(15):
        bit = bool((fmt >> i) & 1)
        if i < 6:
            _set_func(i, 8, bit)
        elif i < 8:
            _set_func(i + 1, 8, bit)
        else:
            _set_func(size - 15 + i, 8, bit)

        if i < 8:
            _set_func(8, size - 1 - i, bit)
        elif i < 9:
            _set_func(8, 15 - i, bit)
        else:
            _set_func(8, 14 - i, bit)

    return [[bool(cell) for cell in row] for row in modules]


def render_qr_data_url(text: str, *, margin: int = 2) -> str:
    """将文本编码为可直接用于 <img src> 的 Data URL（优先使用 qrcode PNG，否则纯 Python SVG）。"""
    try:
        import qrcode  # type: ignore[import-not-found]

        img = qrcode.make(text)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/png;base64,{b64}"
    except Exception:
        pass

    matrix = _encode_qr_matrix(text)
    n = len(matrix)
    total = n + margin * 2
    rects: list[str] = []
    for r, row in enumerate(matrix):
        for c, dark in enumerate(row):
            if dark:
                rects.append(f'<rect x="{c + margin}" y="{r + margin}" width="1" height="1"/>')
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        f'width="220" height="220" shape-rendering="crispEdges">'
        f'<rect width="100%" height="100%" fill="#ffffff"/>'
        f'<g fill="#111111">{"".join(rects)}</g></svg>'
    )
    b64 = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return f"data:image/svg+xml;base64,{b64}"
