"""Keccak, RLP and deterministic type-2 signatures."""
ROUND_CONSTANTS = (
    0x0000000000000001, 0x0000000000008082, 0x800000000000808A, 0x8000000080008000,
    0x000000000000808B, 0x0000000080000001, 0x8000000080008081, 0x8000000000008009,
    0x000000000000008A, 0x0000000000000088, 0x0000000080008009, 0x000000008000000A,
    0x000000008000808B, 0x800000000000008B, 0x8000000000008089, 0x8000000000008003,
    0x8000000000008002, 0x8000000000000080, 0x000000000000800A, 0x800000008000000A,
    0x8000000080008081, 0x8000000000008080, 0x0000000080000001, 0x8000000080008008,
)
ROTATIONS = (
    (0, 36, 3, 41, 18), (1, 44, 10, 45, 2), (62, 6, 43, 15, 61),
    (28, 55, 25, 21, 56), (27, 20, 39, 8, 14),
)
WORD_MASK = (1 << 64) - 1
GRID = range(5)

# secp256k1 field prime, subgroup order and generator
P = 2**256 - 2**32 - 977
N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
G = (
    0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
    0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8,
)


def rotate(value, width):
    return ((value << width) | (value >> (64 - width))) & WORD_MASK if width else value


def permutation(state):
    for constant in ROUND_CONSTANTS:
        columns = [state[x][0] ^ state[x][1] ^ state[x][2] ^ state[x][3] ^ state[x][4] for x in GRID]
        parity = [columns[(x - 1) % 5] ^ rotate(columns[(x + 1) % 5], 1) for x in GRID]
        transposed = [[0] * 5 for _ in GRID]
        for x in GRID:
            for y in GRID:
                transposed[y][(2 * x + 3 * y) % 5] = rotate(state[x][y] ^ parity[x], ROTATIONS[x][y])
        state = [[transposed[x][y] ^ (~transposed[(x + 1) % 5][y] & transposed[(x + 2) % 5][y])
                  for y in GRID] for x in GRID]
        state[0][0] ^= constant
    return state


def keccak(data):
    rate = 136
    padded = bytearray(data) + b"\x01"
    padded.extend(bytes((-len(padded)) % rate))
    padded[-1] |= 0x80
    state = [[0] * 5 for _ in GRID]
    for offset in range(0, len(padded), rate):
        block = padded[offset:offset + rate]
        for i in range(rate // 8):
            x, y = i % 5, i // 5
            state[x][y] ^= int.from_bytes(block[8*i:8*i+8], "little")
        state = permutation(state)
    return b"".join(state[i][0].to_bytes(8, "little") for i in range(4))


def add(a, b):
    if a is None:
        return b
    if b is None:
        return a
    if a[0] == b[0] and (a[1] + b[1]) % P == 0:
        return None
    if a == b:
        slope = (3 * a[0] ** 2) * pow(2 * a[1], -1, P) % P
    else:
        slope = (b[1] - a[1]) * pow(b[0] - a[0], -1, P) % P
    x = (slope**2 - a[0] - b[0]) % P
    return x, (slope * (a[0] - x) - a[1]) % P


def mul(scalar, point):
    result = None
    while scalar:
        if scalar & 1:
            result = add(result, point)
        point = add(point, point)
        scalar >>= 1
    return result


def recover(z, r, s, parity):
    height_squared = (pow(r, 3, P) + 7) % P
    height = pow(height_squared, (P + 1) // 4, P)
    if height % 2 != parity:
        height = P - height
    return mul(pow(r, -1, N), add(mul(s, (r, height)), mul(-z % N, G)))


def address(point):
    public_key = point[0].to_bytes(32, "big") + point[1].to_bytes(32, "big")
    return "0x" + keccak(public_key)[-20:].hex()


def prefix(length, offset):
    if length < 56:
        return bytes([offset + length])
    encoded = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([offset + 55 + len(encoded)]) + encoded


def rlp(value):
    if isinstance(value, list):
        payload = b"".join(rlp(item) for item in value)
        return prefix(len(payload), 0xC0) + payload
    if isinstance(value, int):
        value = value.to_bytes((value.bit_length() + 7) // 8, "big")
    if len(value) == 1 and value[0] < 0x80:
        return value
    return prefix(len(value), 0x80) + value


def sign_type2(private, fields):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, utils

    hashed = keccak(b"\x02" + rlp(fields))
    key = ec.derive_private_key(private, ec.SECP256K1())
    der = key.sign(hashed, ec.ECDSA(utils.Prehashed(hashes.SHA256()), deterministic_signing=True))
    r, s = utils.decode_dss_signature(der)
    s = min(s, N - s)
    public = key.public_key().public_numbers()
    point = public.x, public.y
    z = int.from_bytes(hashed, "big")
    parity = next(index for index in (0, 1) if recover(z, r, s, index) == point)
    return "0x02" + rlp(fields + [parity, r, s]).hex(), address(point)
