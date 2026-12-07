"""HTTP and HTTPS link checks, ported from ``items/url.ts``.

The TypeScript backend accepts what ``new URL()`` parses (WHATWG URL
Standard). For ``http`` and ``https`` only the authority can make parsing
fail, so this module implements the authority, port and host parsers of the
standard: credentials, ports up to 65535, IPv4 in all numeric forms, IPv6,
percent-decoding and forbidden domain code points.

ASCII hosts are checked exactly; like Node.js, their ``xn--`` labels are only
lowercased, not decoded. Non-ASCII hosts need the UTS #46 mapping table,
which the standard library lacks; they are approximated with NFKC case
folding, Punycode, the Bidi rule of RFC 5893 and the Unicode categories of
CPython's Unicode database. Joiners are only accepted after a virama.
"""

import re
import unicodedata

HEX = frozenset("0123456789abcdefABCDEF")
FORBIDDEN_DOMAIN = frozenset("\x00\t\n\r #/:<>?@[\\]^|%\x7f") | {chr(point) for point in range(0x20)}
SURROGATE = re.compile("[\ud800-\udfff]")
# UTS #46 maps these full stops to "." before splitting labels, and capital sharp s to "ß".
FULL_STOPS = str.maketrans({"\u3002": ".", "\uff0e": ".", "\uff61": ".", "\u1e9e": "\u00df"})
# Deviation characters keep their form in nontransitional processing.
DEVIATIONS = frozenset("ßς‌‍")
JOINERS = frozenset("‌‍")
INVALID_CATEGORIES = frozenset({"Cc", "Cf", "Cn", "Co", "Cs", "Zl", "Zp"})
RTL = frozenset({"R", "AL", "AN"})
RTL_ALLOWED = frozenset({"R", "AL", "AN", "EN", "ES", "CS", "ET", "ON", "BN", "NSM"})
LTR_ALLOWED = frozenset({"L", "EN", "ES", "CS", "ET", "ON", "BN", "NSM"})


def is_web_address(value: str) -> bool:
    """Tell whether ``new URL(value)`` yields an ``http``/``https`` URL with a host.

    Control characters and spaces are rejected anywhere, as in the reference.
    """
    if any(ord(character) <= 0x20 or ord(character) == 0x7F for character in value):
        return False
    # WebIDL converts lone surrogates to U+FFFD before parsing.
    value = SURROGATE.sub("�", value)
    prefix = value[:8].encode("ascii", "replace").lower()
    if prefix.startswith(b"https://"):
        rest = value[8:]
    elif prefix.startswith(b"http://"):
        rest = value[7:]
    else:
        return False
    rest = rest.lstrip("/\\")
    authority = re.split(r"[/\\?#]", rest, maxsplit=1)[0]
    host_port = authority.rpartition("@")[2]
    inside_brackets = False
    split = None
    for index, character in enumerate(host_port):
        if character == ":" and not inside_brackets:
            split = index
            break
        if character == "[":
            inside_brackets = True
        elif character == "]":
            inside_brackets = False
    host = host_port if split is None else host_port[:split]
    if not host:
        return False
    if split is not None:
        port = host_port[split + 1:]
        if port and (not all("0" <= digit <= "9" for digit in port) or int(port) > 65535):
            return False
    return _valid_host(host)


def _valid_host(text: str) -> bool:
    if text.startswith("["):
        return text.endswith("]") and _valid_ipv6(text[1:-1])
    domain = _percent_decode(text).decode("utf-8", "replace")
    ascii_domain = _domain_to_ascii(domain)
    if not ascii_domain or any(character in FORBIDDEN_DOMAIN for character in ascii_domain):
        return False
    return _valid_ipv4(ascii_domain) if _ends_in_number(ascii_domain) else True


def _percent_decode(text: str) -> bytes:
    data = text.encode("utf-8")
    output = bytearray()
    index = 0
    while index < len(data):
        byte = data[index]
        pair = data[index + 1:index + 3]
        if byte == 0x25 and len(pair) == 2 and all(chr(part) in HEX for part in pair):
            output.append(int(pair, 16))
            index += 3
        else:
            output.append(byte)
            index += 1
    return bytes(output)


def _domain_to_ascii(domain: str) -> str | None:
    """Apply UTS #46 ToASCII as WHATWG configures it; ``None`` on failure."""
    if domain.isascii():
        return domain.lower()
    mapped = _map(domain)
    if mapped is None:
        return None
    labels = []
    unicode_labels = []
    for label in mapped.split("."):
        unicode_label = label
        if label.startswith("xn--"):
            if not label.isascii():
                return None
            try:
                unicode_label = label[4:].encode("ascii").decode("punycode")
            except UnicodeError:
                return None
            if not unicode_label or unicode_label.isascii() or _map(unicode_label) != unicode_label:
                return None
        if not unicode_label.isascii():
            if not _valid_label(unicode_label):
                return None
            label = "xn--" + unicode_label.encode("punycode").decode("ascii")
        labels.append(label)
        unicode_labels.append(unicode_label)
    if _bidi_domain(unicode_labels) and not all(_valid_bidi(label) for label in unicode_labels if label):
        return None
    return ".".join(labels)


def _bidi_domain(labels: list[str]) -> bool:
    return any(unicodedata.bidirectional(character) in RTL for label in labels for character in label)


def _valid_bidi(label: str) -> bool:
    """Apply the Bidi rule of RFC 5893 section 2 to one label of a Bidi domain."""
    classes = [unicodedata.bidirectional(character) for character in label]
    trailing = classes[:]
    while len(trailing) > 1 and trailing[-1] == "NSM":
        trailing.pop()
    if classes[0] in ("R", "AL"):
        return (
            set(classes) <= RTL_ALLOWED
            and trailing[-1] in ("R", "AL", "EN", "AN")
            and not {"EN", "AN"} <= set(classes)
        )
    if classes[0] == "L":
        return set(classes) <= LTR_ALLOWED and trailing[-1] in ("L", "EN")
    return False


def _map(text: str) -> str | None:
    """Approximate the UTS #46 mapping: NFKC case folding without default ignorables.

    Returns:
        The mapped text, or ``None`` for characters that UTS #46 disallows
        because their compatibility form contains a full stop.
    """
    text = text.translate(FULL_STOPS)
    if any("." in unicodedata.normalize("NFKC", character) for character in text if character != "."):
        return None
    text = unicodedata.normalize("NFKC", text)
    folded = "".join(
        character if character in DEVIATIONS else character.casefold()
        for character in text
        if character in DEVIATIONS or not _ignorable(character)
    )
    return unicodedata.normalize("NFC", unicodedata.normalize("NFKC", folded).translate(FULL_STOPS))


def _ignorable(character: str) -> bool:
    point = ord(character)
    return (
        point in (0x00AD, 0x034F, 0x061C, 0x115F, 0x1160, 0x200B, 0x2060, 0x3164, 0xFEFF, 0xFFA0)
        or 0x180B <= point <= 0x180F
        or 0x2061 <= point <= 0x2064
        or 0xFE00 <= point <= 0xFE0F
        or 0xE0100 <= point <= 0xE01EF
    )


def _valid_label(label: str) -> bool:
    if unicodedata.category(label[0]).startswith("M") or "�" in label:
        return False
    for index, character in enumerate(label):
        if character in JOINERS:
            if index == 0 or unicodedata.combining(label[index - 1]) != 9:
                return False
        elif unicodedata.category(character) in INVALID_CATEGORIES:
            return False
    return True


def _ipv4_number(text: str) -> int | None:
    if not text:
        return None
    radix = 10
    if text[:2] in ("0x", "0X"):
        text, radix = text[2:], 16
    elif len(text) >= 2 and text[0] == "0":
        text, radix = text[1:], 8
    if not text:
        return 0
    digits = {10: "0123456789", 8: "01234567", 16: HEX}[radix]
    if any(character not in digits for character in text):
        return None
    return int(text, radix)


def _ends_in_number(domain: str) -> bool:
    parts = domain.split(".")
    if parts[-1] == "":
        if len(parts) == 1:
            return False
        parts.pop()
    last = parts[-1]
    if last and all("0" <= character <= "9" for character in last):
        return True
    return _ipv4_number(last) is not None


def _valid_ipv4(domain: str) -> bool:
    parts = domain.split(".")
    if parts[-1] == "" and len(parts) > 1:
        parts.pop()
    if len(parts) > 4:
        return False
    numbers = [_ipv4_number(part) for part in parts]
    if None in numbers or any(number > 255 for number in numbers[:-1]):
        return False
    return numbers[-1] < 256 ** (5 - len(numbers))


def _valid_ipv6(text: str) -> bool:
    """Follow the WHATWG IPv6 parser, reporting only success or failure."""

    def at(index: int) -> str | None:
        return text[index] if index < len(text) else None

    piece, compress, index = 0, None, 0
    if at(0) == ":":
        if at(1) != ":":
            return False
        index, piece = 2, 1
        compress = piece
    while at(index) is not None:
        if piece == 8:
            return False
        if at(index) == ":":
            if compress is not None:
                return False
            index += 1
            piece += 1
            compress = piece
            continue
        length = 0
        while length < 4 and at(index) is not None and at(index) in HEX:
            index += 1
            length += 1
        if at(index) == ".":
            if length == 0 or piece > 6 or not _valid_embedded_ipv4(text[index - length:]):
                return False
            # The dotted tail fills two pieces and ends the address.
            piece += 2
            break
        if at(index) == ":":
            index += 1
            if at(index) is None:
                return False
        elif at(index) is not None:
            return False
        piece += 1
    return compress is not None or piece == 8


def _valid_embedded_ipv4(text: str) -> bool:
    """Check the dotted IPv4 tail of an IPv6 address: four decimal parts, no leading zeros."""
    parts = text.split(".")
    if len(parts) != 4:
        return False
    for part in parts:
        if not part or not all("0" <= digit <= "9" for digit in part):
            return False
        if len(part) > 1 and part[0] == "0" or int(part) > 255:
            return False
    return True
