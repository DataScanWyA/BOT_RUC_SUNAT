"""Compatibility for fpgen's short Base85 indices on Python 3.15."""

import base64
import binascii
import sys


def apply():
    if sys.version_info < (3, 15):
        return

    import fpgen.unpacker

    def base85_to_int(value):
        try:
            decoded = base64.b85decode(value)
        except binascii.Error as error:
            padding = (-len(value)) % 5
            if not padding or "Incomplete Base85 group" not in str(error):
                raise
            decoded = base64.b85decode(value + "u" * padding)[:-padding]
        return int.from_bytes(decoded, byteorder="big")

    fpgen.unpacker.base85_to_int = base85_to_int
