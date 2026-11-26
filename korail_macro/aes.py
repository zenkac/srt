"""코레일 로그인 비밀번호 암호화용 순수 파이썬 AES-CBC (암호화만).

pycryptodome 같은 네이티브 라이브러리를 쓰면 안드로이드(Termux)에서 설치할 때 컴파일이 필요해서
직접 구현했다. 로그인할 때 비밀번호 한 번 암호화하는 용도라 속도는 상관없다.
FIPS-197 공식 테스트 벡터와 pycryptodome 결과로 검증한다 (tests/test_aes.py).
"""

from __future__ import annotations


def _xtime(a: int) -> int:
    a <<= 1
    return (a ^ 0x11B) if a & 0x100 else a


def _build_sbox() -> list:
    # GF(2^8) 에서 3 은 생성원이라 지수/로그 표로 역원을 구한다
    exp, log = [0] * 255, [0] * 256
    x = 1
    for i in range(255):
        exp[i], log[x] = x, i
        x ^= _xtime(x)  # x * 3
    sbox = []
    for a in range(256):
        inv = 0 if a == 0 else exp[(255 - log[a]) % 255]
        s = inv
        for shift in range(1, 5):
            s ^= ((inv << shift) | (inv >> (8 - shift))) & 0xFF
        sbox.append(s ^ 0x63)
    return sbox


SBOX = _build_sbox()
RCON = [0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36]


def expand_key(key: bytes) -> list:
    if len(key) not in (16, 24, 32):
        raise ValueError(f"AES 키 길이는 16/24/32 바이트여야 해 (지금 {len(key)})")
    nk = len(key) // 4
    rounds = nk + 6
    words = [list(key[4 * i : 4 * i + 4]) for i in range(nk)]
    for i in range(nk, 4 * (rounds + 1)):
        temp = list(words[i - 1])
        if i % nk == 0:
            temp = [SBOX[b] for b in temp[1:] + temp[:1]]
            temp[0] ^= RCON[i // nk - 1]
        elif nk > 6 and i % nk == 4:
            temp = [SBOX[b] for b in temp]
        words.append([a ^ b for a, b in zip(words[i - nk], temp)])
    return [sum(words[4 * r : 4 * r + 4], []) for r in range(rounds + 1)]


def encrypt_block(block: bytes, round_keys: list) -> bytes:
    s = [b ^ k for b, k in zip(block, round_keys[0])]
    rounds = len(round_keys) - 1
    for rnd in range(1, rounds + 1):
        s = [SBOX[b] for b in s]  # SubBytes
        s = [s[r + 4 * ((c + r) % 4)] for c in range(4) for r in range(4)]  # ShiftRows
        if rnd != rounds:  # MixColumns (마지막 라운드는 생략)
            mixed = []
            for c in range(4):
                a0, a1, a2, a3 = s[4 * c : 4 * c + 4]
                d0, d1, d2, d3 = _xtime(a0), _xtime(a1), _xtime(a2), _xtime(a3)
                mixed += [
                    d0 ^ d1 ^ a1 ^ a2 ^ a3,
                    a0 ^ d1 ^ d2 ^ a2 ^ a3,
                    a0 ^ a1 ^ d2 ^ d3 ^ a3,
                    d0 ^ a0 ^ a1 ^ a2 ^ d3,
                ]
            s = mixed
        s = [b ^ k for b, k in zip(s, round_keys[rnd])]  # AddRoundKey
    return bytes(s)


def pkcs7_pad(data: bytes, block_size: int = 16) -> bytes:
    n = block_size - len(data) % block_size
    return data + bytes([n]) * n


def cbc_encrypt(key: bytes, iv: bytes, plaintext: bytes) -> bytes:
    """AES-CBC + PKCS7 패딩."""
    if len(iv) != 16:
        raise ValueError("IV 는 16바이트여야 해")
    round_keys = expand_key(key)
    data = pkcs7_pad(plaintext)
    out = bytearray()
    prev = iv
    for i in range(0, len(data), 16):
        prev = encrypt_block(bytes(a ^ b for a, b in zip(data[i : i + 16], prev)), round_keys)
        out += prev
    return bytes(out)
