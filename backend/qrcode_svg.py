"""Zero-dependency ISO/IEC 18004 QR Code encoder (Byte mode, ECC Level L, Versions 1-10) to SVG / Data URI."""
import base64

# GF(256) with primitive polynomial x^8 + x^4 + x^3 + x^2 + 1 (0x11D)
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


def _gf_mul(a, b):
    return 0 if (a == 0 or b == 0) else _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator(degree):
    poly = [1]
    for i in range(degree):
        root = _GF_EXP[i]
        nxt = [0] * (len(poly) + 1)
        for j, coef in enumerate(poly):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, root)
        poly = nxt
    return poly


def _rs_remainder(data, ecc_len):
    gen = _rs_generator(ecc_len)
    rem = list(data) + [0] * ecc_len
    for i in range(len(data)):
        coef = rem[i]
        if coef:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], coef)
    return rem[len(data):]


# Version 1..10 (ECC Level L): (total_data_cw, ecc_cw_per_block, [(count, data_cw), ...], align_centers)
_VERSION_SPECS = {
    1:  (19,  7,  [(1, 19)], []),
    2:  (34,  10, [(1, 34)], [6, 18]),
    3:  (55,  15, [(1, 55)], [6, 22]),
    4:  (80,  20, [(1, 80)], [6, 26]),
    5:  (108, 26, [(1, 108)], [6, 30]),
    6:  (136, 18, [(2, 68)], [6, 34]),
    7:  (156, 20, [(2, 78)], [6, 22, 38]),
    8:  (194, 24, [(2, 97)], [6, 24, 42]),
    9:  (232, 30, [(2, 116)], [6, 26, 46]),
    10: (274, 18, [(2, 68), (2, 69)], [6, 28, 50]),
}

# Precomputed 15-bit format strings for ECC Level L (01) and masks 0..7 (already XORed with 0x5412)
_FORMAT_BITS_L = [
    0x77C4, 0x72F3, 0x7DAA, 0x789D, 0x662F, 0x6318, 0x6C41, 0x6976,
]

# Precomputed 18-bit version info for versions 7..10
_VERSION_BITS = {
    7: 0x07C94,
    8: 0x085BC,
    9: 0x09A99,
    10: 0x0A4D3,
}


def _choose_version(byte_len):
    for ver in range(1, 11):
        cap_cw = _VERSION_SPECS[ver][0]
        header_bits = 4 + (8 if ver <= 9 else 16)
        if header_bits + byte_len * 8 <= cap_cw * 8:
            return ver
    raise ValueError("QR payload too long (max ~270 bytes)")


def _encode_codewords(payload_bytes, ver):
    total_data_cw, ecc_per_block, groups, _ = _VERSION_SPECS[ver]
    bits = []

    def push(val, width):
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    # Mode 0100 (Byte)
    push(0b0100, 4)
    push(len(payload_bytes), 8 if ver <= 9 else 16)
    for b in payload_bytes:
        push(b, 8)
    # Terminator (up to 4 zero bits)
    cap_bits = total_data_cw * 8
    term = min(4, cap_bits - len(bits))
    bits.extend([0] * term)
    # Byte align
    if len(bits) % 8:
        bits.extend([0] * (8 - (len(bits) % 8)))
    # Pack to bytes
    data_cw = []
    for i in range(0, len(bits), 8):
        v = 0
        for b in bits[i:i + 8]:
            v = (v << 1) | b
        data_cw.append(v)
    # Pad bytes 0xEC, 0x11 alternating
    pad = (0xEC, 0x11)
    p_idx = 0
    while len(data_cw) < total_data_cw:
        data_cw.append(pad[p_idx & 1])
        p_idx += 1

    # Split into RS blocks and compute ECC
    blocks = []
    ecc_blocks = []
    pos = 0
    for count, size in groups:
        for _ in range(count):
            blk = data_cw[pos:pos + size]
            pos += size
            blocks.append(blk)
            ecc_blocks.append(_rs_remainder(blk, ecc_per_block))

    # Interleave data codewords, then ECC codewords
    out = []
    max_data = max(len(b) for b in blocks)
    for i in range(max_data):
        for blk in blocks:
            if i < len(blk):
                out.append(blk[i])
    for i in range(ecc_per_block):
        for eb in ecc_blocks:
            out.append(eb[i])
    return out


def _place_function_patterns(ver):
    size = 17 + 4 * ver
    grid = [[None] * size for _ in range(size)]
    reserved = [[False] * size for _ in range(size)]

    def set_fn(r, c, dark):
        if 0 <= r < size and 0 <= c < size:
            grid[r][c] = bool(dark)
            reserved[r][c] = True

    # Finder patterns + 1-module white separator
    for fr, fc in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = fr + dr, fc + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                    dark = in_outer and (
                        dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4)
                    )
                    set_fn(r, c, dark)

    # Alignment patterns
    centers = _VERSION_SPECS[ver][3]
    for ar in centers:
        for ac in centers:
            if reserved[ar][ac]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    dark = max(abs(dr), abs(dc)) != 1
                    set_fn(ar + dr, ac + dc, dark)

    # Timing patterns
    for i in range(8, size - 8):
        if not reserved[6][i]:
            set_fn(6, i, (i % 2) == 0)
        if not reserved[i][6]:
            set_fn(i, 6, (i % 2) == 0)

    # Dark module
    set_fn(4 * ver + 9, 8, True)

    # Reserve format info areas
    for i in range(9):
        if i != 6:
            reserved[8][i] = True
            reserved[i][8] = True
    for i in range(8):
        reserved[8][size - 1 - i] = True
        reserved[size - 1 - i][8] = True

    # Version info (v >= 7)
    if ver >= 7:
        vbits = _VERSION_BITS[ver]
        for i in range(18):
            bit = bool((vbits >> i) & 1)
            r = i // 3
            c = size - 11 + (i % 3)
            set_fn(r, c, bit)
            set_fn(c, r, bit)

    return grid, reserved


def _apply_format(grid, mask_id):
    size = len(grid)
    fbits = _FORMAT_BITS_L[mask_id]
    # Standard positions around top-left and bottom-left / top-right
    coords1 = [
        (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
        (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
    ]
    coords2 = [
        (size - 1, 8), (size - 2, 8), (size - 3, 8), (size - 4, 8),
        (size - 5, 8), (size - 6, 8), (size - 7, 8),
        (8, size - 8), (8, size - 7), (8, size - 6), (8, size - 5),
        (8, size - 4), (8, size - 3), (8, size - 2), (8, size - 1),
    ]
    for i in range(15):
        bit = bool((fbits >> (14 - i)) & 1)
        r1, c1 = coords1[i]
        r2, c2 = coords2[i]
        grid[r1][c1] = bit
        grid[r2][c2] = bit


def _mask_fn(mask_id, r, c):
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


def _penalty(grid):
    size = len(grid)
    score = 0
    # Rule 1: adjacent runs >= 5
    for line in grid:
        run = 1
        for i in range(1, size):
            if line[i] == line[i - 1]:
                run += 1
                if run == 5:
                    score += 3
                elif run > 5:
                    score += 1
            else:
                run = 1
    for c in range(size):
        run = 1
        for r in range(1, size):
            if grid[r][c] == grid[r - 1][c]:
                run += 1
                if run == 5:
                    score += 3
                elif run > 5:
                    score += 1
            else:
                run = 1
    # Rule 2: 2x2 blocks
    for r in range(size - 1):
        for c in range(size - 1):
            v = grid[r][c]
            if v == grid[r][c + 1] == grid[r + 1][c] == grid[r + 1][c + 1]:
                score += 3
    # Rule 4: dark/light balance
    dark = sum(1 for row in grid for cell in row if cell)
    pct = (dark * 100) // (size * size)
    score += (abs(pct - 50) // 5) * 10
    return score


def encode_matrix(text):
    """Return a 2D list of bools (True = dark module) representing the QR code for text."""
    payload = str(text or "").encode("utf-8")
    ver = _choose_version(len(payload))
    codewords = _encode_codewords(payload, ver)
    bits = [(cw >> shift) & 1 for cw in codewords for shift in range(7, -1, -1)]

    base_grid, reserved = _place_function_patterns(ver)
    size = len(base_grid)

    # Zigzag data bit placement
    bit_idx = 0
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for c in (col, col - 1):
                if not reserved[r][c]:
                    base_grid[r][c] = bool(bits[bit_idx]) if bit_idx < len(bits) else False
                    bit_idx += 1
        upward = not upward
        col -= 2

    best_grid = None
    best_score = None
    for mask_id in range(8):
        cand = [row[:] for row in base_grid]
        for r in range(size):
            for c in range(size):
                if not reserved[r][c] and _mask_fn(mask_id, r, c):
                    cand[r][c] = not cand[r][c]
        _apply_format(cand, mask_id)
        sc = _penalty(cand)
        if best_score is None or sc < best_score:
            best_score = sc
            best_grid = cand
    return best_grid


def render_svg(text, border=4):
    """Render QR code as a crisp, self-contained SVG string with white quiet zone."""
    matrix = encode_matrix(text)
    n = len(matrix)
    total = n + border * 2
    cmds = []
    for r, row in enumerate(matrix):
        c = 0
        while c < n:
            if row[c]:
                start = c
                while c < n and row[c]:
                    c += 1
                cmds.append(f"M{start + border} {r + border}h{c - start}v1h-{c - start}z")
            else:
                c += 1
    path_d = "".join(cmds)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        f'width="200" height="200" shape-rendering="crispEdges" role="img" aria-label="2FA 二维码">'
        f'<rect width="100%" height="100%" fill="#ffffff"/>'
        f'<path d="{path_d}" fill="#111827"/></svg>'
    )


def render_data_uri(text, border=4):
    svg = render_svg(text, border=border)
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode("utf-8")).decode("ascii")
