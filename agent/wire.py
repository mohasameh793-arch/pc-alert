"""The encrypted line between one PC and the iPhone. ios/Sources/PCAlert/Wire.swift does the same in Swift.

Both sides share a 32-byte key (from the QR code). On every connection each side sends 16 random bytes;
both go into HKDF, so every session has fresh keys and nothing recorded can be replayed.
Packet: 8-byte counter + ChaCha20-Poly1305(kind byte + data). Counters only go up.
"""
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

JSON, SCREEN = b"J", b"S"


def derive(key, salt, info):
    return HKDF(algorithm=SHA256(), length=32, salt=salt, info=info).derive(key)


def room_token(key):
    """What the relay may know: proves membership, reveals nothing about the key."""
    return derive(key, b"", b"pcalert room").hex()


class Session:
    def __init__(self, key, phone_nonce, pc_nonce, is_pc):
        salt = phone_nonce + pc_nonce
        to_pc = ChaCha20Poly1305(derive(key, salt, b"pcalert to pc"))
        to_phone = ChaCha20Poly1305(derive(key, salt, b"pcalert to phone"))
        self.out, self.inn = (to_phone, to_pc) if is_pc else (to_pc, to_phone)
        self.sent = self.got = 0

    def seal(self, kind, data):
        self.sent += 1
        n = self.sent.to_bytes(8, "big")
        return n + self.out.encrypt(b"\0\0\0\0" + n, kind + data, None)

    def open(self, packet):
        n = int.from_bytes(packet[:8], "big")
        if n <= self.got:
            raise ValueError("repeated packet")
        try:
            plain = self.inn.decrypt(b"\0\0\0\0" + packet[:8], packet[8:], None)
        except InvalidTag:
            raise ValueError("bad packet") from None
        self.got = n
        return plain[:1], plain[1:]


def new_nonce():
    return os.urandom(16)
