"""What the panel is told when it starts."""

from __future__ import annotations

from dataclasses import dataclass, field
from ipaddress import ip_network
from urllib.parse import urlsplit

from argon2 import extract_parameters
from argon2.exceptions import InvalidHashError

DEMO_MARK = "DEMO: invented data / zmyślone dane"


@dataclass(frozen=True)
class WebConfig:
    password_hash: str = field(repr=False)  # Argon2, of the owner's password
    public_url: str                         # the address the owner opens
    secure_cookies: bool = True             # False only for http://localhost
    demo: bool = False                      # every page says that the data are invented
    trusted_proxy: str | None = None        # address or network whose X-Forwarded-For is believed

    def __post_init__(self) -> None:
        try:
            extract_parameters(self.password_hash)
        except InvalidHashError:
            raise ValueError("password_hash: expected an Argon2 hash") from None
        address = urlsplit(self.public_url)
        if address.scheme not in ("http", "https") or not address.hostname:
            raise ValueError("public_url: expected an http or https address")
        if not self.secure_cookies and address.hostname != "localhost":
            raise ValueError("secure_cookies can be switched off only for localhost")
        if self.trusted_proxy is not None:
            try:
                ip_network(self.trusted_proxy, strict=False)
            except ValueError:
                raise ValueError("trusted_proxy: expected an address or a network") from None
