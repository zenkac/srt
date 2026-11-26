from __future__ import annotations

import os

import pytest

from korail_macro.aes import SBOX, cbc_encrypt, encrypt_block, expand_key, pkcs7_pad


def test_sbox_known_values():
    assert SBOX[0x00] == 0x63
    assert SBOX[0x01] == 0x7C
    assert SBOX[0x53] == 0xED
    assert SBOX[0xFF] == 0x16
    assert sorted(SBOX) == list(range(256))


@pytest.mark.parametrize(
    "key_hex,expected",
    [
        # FIPS-197 Appendix C 공식 테스트 벡터
        ("000102030405060708090a0b0c0d0e0f", "69c4e0d86a7b0430d8cdb78070b4c55a"),
        ("000102030405060708090a0b0c0d0e0f1011121314151617", "dda97ca4864cdfe06eaf70a0ec0d7191"),
        ("000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f", "8ea2b7ca516745bfeafc49904b496089"),
    ],
)
def test_fips197_vectors(key_hex, expected):
    plaintext = bytes.fromhex("00112233445566778899aabbccddeeff")
    assert encrypt_block(plaintext, expand_key(bytes.fromhex(key_hex))).hex() == expected


def test_pkcs7():
    assert pkcs7_pad(b"") == b"\x10" * 16
    assert pkcs7_pad(b"a" * 15) == b"a" * 15 + b"\x01"
    assert len(pkcs7_pad(b"a" * 16)) == 32


def test_bad_key_length():
    with pytest.raises(ValueError):
        expand_key(b"short")


@pytest.mark.parametrize("key_len", [16, 24, 32])
def test_matches_pycryptodome(key_len):
    crypto = pytest.importorskip("Crypto.Cipher.AES")
    padding = pytest.importorskip("Crypto.Util.Padding")
    for size in (0, 1, 15, 16, 17, 40, 100):
        key, iv, data = os.urandom(key_len), os.urandom(16), os.urandom(size)
        expected = crypto.new(key, crypto.MODE_CBC, iv).encrypt(padding.pad(data, 16))
        assert cbc_encrypt(key, iv, data) == expected
