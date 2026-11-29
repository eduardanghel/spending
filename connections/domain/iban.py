"""IBAN checks (ISO 13616). Pure, so importers can use them on any text they read."""

import re

_SHAPE = re.compile(r"[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}", re.ASCII)


def iban_is_valid(text: str) -> bool:
    """True when `text` is one IBAN, printed without spaces, whose check digits hold.

    Moving the first four characters to the end and reading letters as 10-35 gives a
    number that is 1 mod 97. Check digits run 02-98, so 00, 01 and 99 never pass.
    """
    if not _SHAPE.fullmatch(text) or not 2 <= int(text[2:4]) <= 98:
        return False
    digits = "".join(str(int(char, 36)) for char in text[4:] + text[:4])
    return int(digits) % 97 == 1
