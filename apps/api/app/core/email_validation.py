"""
Strict email address and MIME header validation helpers (P3-19).
Prevents header injection, multi-recipient smuggling, and raw HeaderParseError leaks
while preserving valid UTF-8 header values (such as Urdu email subjects).
"""

import re
from email.utils import parseaddr

_EMAIL_LOCAL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+$")
_EMAIL_DOMAIN_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_EMAIL_TLD_RE = re.compile(r"^[A-Za-z]{2,63}$")
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_FORBIDDEN_EMAIL_CHARS = frozenset({",", ";", "<", ">", '"', "(", ")"})


def _has_ascii_control_char(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def validate_mime_header_text(value: str, *, field_name: str = "header") -> str:
    """
    Validates a MIME header value (e.g. Subject or custom header value).
    Allows valid UTF-8 characters (including Urdu text) while rejecting CR, LF, NUL,
    and all ASCII control characters.
    """
    if not isinstance(value, str):
        raise TypeError(f"Invalid {field_name} -- expected string.")
    if _has_ascii_control_char(value):
        raise ValueError(
            f"Invalid {field_name} -- CR, LF, NUL, and control characters are forbidden."
        )
    return value


def validate_mime_header_name(name: str) -> str:
    """Validates an RFC 2822 header field name token."""
    if not isinstance(name, str) or not name:
        raise ValueError("Invalid header name -- must be a non-empty string.")
    if _has_ascii_control_char(name) or not _HEADER_NAME_RE.fullmatch(name):
        raise ValueError(
            "Invalid header name -- must contain only RFC 2822 field-name token characters."
        )
    return name


def normalize_single_email(raw: str, *, field_name: str = "email") -> str:
    """
    Validates and normalizes a single addr-spec email address (`local@domain`).
    Rejects control characters before stripping, multi-recipient lists,
    display-name smuggling, embedded whitespace, and malformed local/domain parts.
    Permits valid RFC 2606 / testing domains (`.example`, `.test`, `.internal`, `.com`, `.xyz`).
    """
    if not isinstance(raw, str):
        raise TypeError(f"Invalid {field_name} -- expected string.")
    if _has_ascii_control_char(raw):
        raise ValueError(
            f"Invalid {field_name} -- CR, LF, NUL, and control characters are forbidden."
        )

    candidate = raw.strip()
    if not candidate or len(candidate) > 254:
        raise ValueError(f"Invalid {field_name} -- address length must be 1..254 characters.")

    if any(ch.isspace() for ch in candidate) or any(
        ch in _FORBIDDEN_EMAIL_CHARS for ch in candidate
    ):
        raise ValueError(
            f"Invalid {field_name} -- whitespace, delimiters, and display names are forbidden."
        )

    display_name, parsed_addr = parseaddr(candidate)
    if display_name != "" or parsed_addr != candidate:
        raise ValueError(f"Invalid {field_name} -- must be a single bare email address.")

    if candidate.count("@") != 1:
        raise ValueError(f"Invalid {field_name} -- expected exactly one '@' separator.")

    local, domain = candidate.split("@", 1)
    if not local or len(local) > 64:
        raise ValueError(f"Invalid {field_name} -- local-part must be 1..64 characters.")
    if local.startswith(".") or local.endswith(".") or ".." in local:
        raise ValueError(f"Invalid {field_name} -- malformed dots in local-part.")
    if not _EMAIL_LOCAL_RE.fullmatch(local):
        raise ValueError(f"Invalid {field_name} -- invalid characters in local-part.")

    if not domain or len(domain) > 253 or "." not in domain:
        raise ValueError(f"Invalid {field_name} -- domain must include a valid TLD.")

    labels = domain.split(".")
    for label in labels:
        if not _EMAIL_DOMAIN_LABEL_RE.fullmatch(label):
            raise ValueError(f"Invalid {field_name} -- invalid domain label.")
    if not _EMAIL_TLD_RE.fullmatch(labels[-1]):
        raise ValueError(f"Invalid {field_name} -- invalid top-level domain.")

    return f"{local}@{domain.lower()}"
