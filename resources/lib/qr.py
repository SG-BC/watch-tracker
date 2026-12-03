"""QR code encoder (byte mode, error correction level L, versions 1-20) and tiny PNG writers. No dependencies.

Used to show the login page of a service as a QR code. Follows ISO/IEC 18004: function patterns, Reed-Solomon blocks
interleaved, zig-zag placement, the mask with the lowest penalty. Level L keeps the modules as large as possible, which
matters when a phone scans a TV. Up to 858 bytes of text (a login address is 30-130 bytes; TMDB's approval link about 330)."""
import struct
import zlib

MAX_VERSION = 20
# version -> data codewords at level L
_DATA = {1: 19, 2: 34, 3: 55, 4: 80, 5: 108, 6: 136, 7: 156, 8: 194, 9: 232, 10: 274, 11: 324, 12: 370, 13: 428,
         14: 461, 15: 523, 16: 589, 17: 647, 18: 721, 19: 795, 20: 861}
# version -> (error correction codewords per block, number of blocks) at level L
_ECC = {1: (7, 1), 2: (10, 1), 3: (15, 1), 4: (20, 1), 5: (26, 1), 6: (18, 2), 7: (20, 2), 8: (24, 2), 9: (30, 2),
        10: (18, 4), 11: (20, 4), 12: (24, 4), 13: (26, 4), 14: (30, 4), 15: (22, 6), 16: (24, 6), 17: (28, 6),
        18: (30, 6), 19: (28, 7), 20: (28, 8)}

# ------------------------------------------------------------------------------ Reed-Solomon, GF(256), x^8+x^4+x^3+x^2+1
_EXP, _LOG = [0] * 512, [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i], _LOG[_x] = _x, _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _mul(a, b):
    return 0 if a == 0 or b == 0 else _EXP[_LOG[a] + _LOG[b]]


def _generator(n):
    """Coefficients (highest degree first) of (x - a^0)(x - a^1)...(x - a^(n-1)); the leading 1 included."""
    poly = [1]
    for i in range(n):
        nxt = [0] * (len(poly) + 1)
        for j, c in enumerate(poly):
            nxt[j] ^= c
            nxt[j + 1] ^= _mul(c, _EXP[i])
        poly = nxt
    return poly


def _remainder(data, n):
    """The n error correction codewords of a block of data codewords."""
    gen = _generator(n)
    rem = [0] * n
    for b in data:
        factor = b ^ rem[0]
        rem = rem[1:] + [0]
        for i in range(n):
            rem[i] ^= _mul(gen[i + 1], factor)
    return rem


# ------------------------------------------------------------------------------ codewords
def _bits(value, count):
    return [(value >> i) & 1 for i in range(count - 1, -1, -1)]


def capacity(version):
    """Bytes of text that fit in a version."""
    return (_DATA[version] * 8 - 4 - (16 if version >= 10 else 8)) // 8


def _codewords(data, version):
    cap = _DATA[version]
    bits = _bits(4, 4) + _bits(len(data), 16 if version >= 10 else 8)
    for b in data:
        bits += _bits(b, 8)
    bits += [0] * min(4, cap * 8 - len(bits))               # terminator
    bits += [0] * (-len(bits) % 8)
    words = [int(''.join(str(b) for b in bits[i:i + 8]), 2) for i in range(0, len(bits), 8)]
    pad, i = (0xEC, 0x11), 0
    while len(words) < cap:
        words.append(pad[i % 2])
        i += 1
    return words


def _blocks(words, version):
    """The data codewords split in blocks: the short ones first."""
    blocks = _ECC[version][1]
    base, short = len(words) // blocks, blocks - len(words) % blocks
    out, pos = [], 0
    for i in range(blocks):
        n = base + (0 if i < short else 1)
        out.append(words[pos:pos + n])
        pos += n
    return out


def _interleave(words, version):
    ecc_len = _ECC[version][0]
    chunks = _blocks(words, version)
    eccs = [_remainder(c, ecc_len) for c in chunks]
    out = []
    for i in range(max(len(c) for c in chunks)):
        out += [c[i] for c in chunks if i < len(c)]
    for i in range(ecc_len):
        out += [e[i] for e in eccs]
    return out


# ------------------------------------------------------------------------------ the matrix
def _align_positions(version):
    if version == 1:
        return []
    count = version // 7 + 2
    step = (version * 8 + count * 3 + 5) // (count * 4 - 4) * 2
    size = version * 4 + 17
    return [6] + [size - 7 - i * step for i in range(count - 2, -1, -1)]


class _Grid:
    def __init__(self, version):
        self.version, self.size = version, version * 4 + 17
        self.m = [[False] * self.size for _ in range(self.size)]
        self.fn = [[False] * self.size for _ in range(self.size)]

    def set(self, x, y, dark):
        self.m[y][x] = bool(dark)
        self.fn[y][x] = True


def _format_bits(mask):
    data = (1 << 3) | mask                                    # level L is 01
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    return ((data << 10) | rem) ^ 0x5412


def _version_bits(version):
    rem = version
    for _ in range(12):
        rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
    return (version << 12) | rem


def _draw_format(g, mask):
    bits, size = _format_bits(mask), g.size

    def bit(i):
        return (bits >> i) & 1

    for i in range(6):
        g.set(8, i, bit(i))
    g.set(8, 7, bit(6))
    g.set(8, 8, bit(7))
    g.set(7, 8, bit(8))
    for i in range(9, 15):
        g.set(14 - i, 8, bit(i))
    for i in range(8):
        g.set(size - 1 - i, 8, bit(i))
    for i in range(8, 15):
        g.set(8, size - 15 + i, bit(i))
    g.set(8, size - 8, True)                                  # the always-dark module


def _function_grid(version):
    """A grid with only the function patterns: finders, timing, alignment, format and version areas."""
    g = _Grid(version)
    size = g.size
    for i in range(size):
        g.set(6, i, i % 2 == 0)
        g.set(i, 6, i % 2 == 0)
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x, y = cx + dx, cy + dy
                if 0 <= x < size and 0 <= y < size:
                    g.set(x, y, max(abs(dx), abs(dy)) not in (2, 4))
    pos = _align_positions(version)
    last = len(pos) - 1
    for i, cy in enumerate(pos):
        for j, cx in enumerate(pos):
            if (i == 0 and j == 0) or (i == 0 and j == last) or (i == last and j == 0):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    g.set(cx + dx, cy + dy, max(abs(dx), abs(dy)) != 1)
    _draw_format(g, 0)                                        # redrawn with the real mask later
    if version >= 7:
        bits = _version_bits(version)
        for i in range(18):
            a, b = size - 11 + i % 3, i // 3
            g.set(a, b, (bits >> i) & 1)
            g.set(b, a, (bits >> i) & 1)
    return g


_MASKS = (
    lambda x, y: (x + y) % 2 == 0,
    lambda x, y: y % 2 == 0,
    lambda x, y: x % 3 == 0,
    lambda x, y: (x + y) % 3 == 0,
    lambda x, y: (x // 3 + y // 2) % 2 == 0,
    lambda x, y: x * y % 2 + x * y % 3 == 0,
    lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
    lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0,
)


def _render(version, words, mask):
    """The finished matrix (rows of booleans, True = dark) for the interleaved codewords and one mask."""
    g = _function_grid(version)
    size, total, i = g.size, len(words) * 8, 0
    for right in range(size - 1, 0, -2):                      # right column of each pair of columns
        if right <= 6:
            right -= 1                                         # column 6 holds the timing pattern
        upward = ((right + 1) & 2) == 0
        for vert in range(size):
            for j in range(2):
                x = right - j
                y = size - 1 - vert if upward else vert
                if not g.fn[y][x] and i < total:
                    g.m[y][x] = bool((words[i >> 3] >> (7 - (i & 7))) & 1)
                    i += 1
    for y in range(size):
        for x in range(size):
            if not g.fn[y][x] and _MASKS[mask](x, y):
                g.m[y][x] = not g.m[y][x]
    _draw_format(g, mask)
    return g.m


def _penalty(m):
    size, score = len(m), 0
    lines = [row for row in m] + [[m[y][x] for y in range(size)] for x in range(size)]
    for line in lines:                                        # runs of 5 or more
        run = 1
        for k in range(1, size):
            if line[k] == line[k - 1]:
                run += 1
            else:
                if run >= 5:
                    score += 3 + run - 5
                run = 1
        if run >= 5:
            score += 3 + run - 5
    for y in range(size - 1):                                 # 2 x 2 blocks
        for x in range(size - 1):
            if m[y][x] == m[y][x + 1] == m[y + 1][x] == m[y + 1][x + 1]:
                score += 3
    for line in lines:                                        # finder-like patterns
        text = ''.join('1' if c else '0' for c in line)
        for pattern in ('10111010000', '00001011101'):
            at = text.find(pattern)
            while at != -1:
                score += 40
                at = text.find(pattern, at + 1)
    dark = sum(row.count(True) for row in m)
    total = size * size
    score += ((abs(dark * 20 - total * 10) + total - 1) // total - 1) * 10
    return score


def encode(text):
    """-> rows of booleans (True = dark), without the quiet zone. Raises ValueError when the text is too long."""
    data = text.encode('utf-8')
    for version in range(1, MAX_VERSION + 1):
        if len(data) <= capacity(version):
            break
    else:
        raise ValueError('text too long for a QR code here ({} bytes, at most {})'.format(len(data), capacity(MAX_VERSION)))
    words = _interleave(_codewords(data, version), version)
    best = min((_render(version, words, mask) for mask in range(8)), key=_penalty)
    return best


# ------------------------------------------------------------------------------ PNG
def _png(width, height, rows, color_type):
    raw = b''.join(b'\x00' + row for row in rows)

    def chunk(tag, body):
        return struct.pack('>I', len(body)) + tag + body + struct.pack('>I', zlib.crc32(tag + body) & 0xFFFFFFFF)

    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, color_type, 0, 0, 0)) +
            chunk(b'IDAT', zlib.compress(raw, 9)) + chunk(b'IEND', b''))


def qr_png(modules, scale=8, border=4):
    """-> (png bytes, side in pixels): black modules on white, with the quiet zone the scanners need."""
    pad = border * scale
    blank = b'\xff' * ((len(modules) + 2 * border) * scale)
    rows = [blank] * pad
    for row in modules:
        line = b'\xff' * pad + b''.join((b'\x00' if dark else b'\xff') * scale for dark in row) + b'\xff' * pad
        rows += [line] * scale
    rows += [blank] * pad
    side = len(blank)
    return _png(side, side, rows, 0), side


def solid_png(rgb, size=4):
    """A small single-colour picture, for backgrounds and buttons."""
    return _png(size, size, [bytes(rgb) * size] * size, 2)
