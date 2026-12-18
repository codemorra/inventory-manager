"""The device credential of a Local installation for a Sync server, and where it is kept.

A credential is the server's HTTPS origin plus ``<device-id>.<secret>`` from pairing. It is sent only
to that origin (:meth:`DeviceCredential.authorization`) and never written to logs, arguments or the
environment. Exactly one store is active per process:

- ``file``: a JSON file named by ``--device-credential-file``; it is read only if no one but its
  owner can read it (POSIX mode without group/other bits, owned by this user) and written with mode
  0600. On Windows the file store is refused, because owner-only access cannot be checked there
  without native ACL code; use the desktop application or memory input instead.
- ``desktop``: the Electron host keeps the credential and hands it over on the private control pipe;
  new credentials go back the same way. The host encrypts it with the operating system keychain
  (``safeStorage``) or, without a protecting keychain, writes an owner-only plain file, and reports
  ``persistent`` and ``protected``; both are unknown (``None``) until a credential is stored.
- ``memory``: in memory only, lost on restart; sync then waits for new input.

A credential entered through the Local API is always held in memory only. ``protected`` is true only
for a credential encrypted by the keychain; a plain owner-only file is reported as unprotected.
"""

import http.client
import json
import os
import re
import ssl
import stat
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

CREDENTIAL = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.[A-Za-z0-9_-]{43}\Z")
PAIR_PATH = "/api/v1/devices/pair"
PAIR_TIMEOUT = 30
RESPONSE_LIMIT = 64 * 1024


class CredentialError(ValueError):
    """A credential, origin or store is unusable; the message never contains the secret."""


class PairingFailed(CredentialError):
    """The server refused the pairing or answered unexpectedly."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def server_origin(value: str) -> str:
    """Return ``https://host[:port]`` (lowercase, default port omitted).

    Raises:
        CredentialError: Not an HTTPS origin without path, query, fragment or user information.
    """
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise CredentialError("The server origin is not valid.") from None
    host = parts.hostname
    if (
        parts.scheme != "https" or not host or not host.isascii() or parts.username is not None
        or parts.password is not None or parts.path or parts.query or parts.fragment
    ):
        raise CredentialError("The server origin must be https://host[:port] without a path.")
    shown = f"[{host}]" if ":" in host else host
    return f"https://{shown}" + (f":{port}" if port not in (None, 443) else "")


@dataclass(frozen=True, slots=True)
class DeviceCredential:
    """A paired device: its server origin, IDs and the secret credential."""

    origin: str
    device_id: str
    account_id: str | None
    credential: str

    def __repr__(self) -> str:
        return f"DeviceCredential(origin={self.origin!r}, device_id={self.device_id!r})"

    def authorization(self, origin: str) -> str:
        """The ``Authorization`` header for a request to ``origin``.

        Raises:
            CredentialError: ``origin`` is not the bound server origin.
        """
        if server_origin(origin) != self.origin:
            raise CredentialError("The device credential is only sent to its own server.")
        return f"Bearer {self.credential}"

    def public(self) -> dict:
        """What may be shown: origin and IDs."""
        return {"origin": self.origin, "device_id": self.device_id, "account_id": self.account_id}

    def document(self) -> dict:
        return {**self.public(), "credential": self.credential}


def credential_from(document: object) -> DeviceCredential:
    """Validate a stored or received credential document.

    Raises:
        CredentialError: Missing or malformed fields.
    """
    if not isinstance(document, dict):
        raise CredentialError("The device credential is not an object.")
    origin, credential, account = document.get("origin"), document.get("credential"), document.get("account_id")
    if not isinstance(origin, str) or not isinstance(credential, str) or not (account is None or isinstance(account, str)):
        raise CredentialError("The device credential needs an origin and a credential.")
    match = CREDENTIAL.fullmatch(credential)
    if match is None:
        raise CredentialError("The device credential has the wrong format.")
    return DeviceCredential(server_origin(origin), match[1], account, credential)


class CredentialStore:
    """Where the credential of this installation is kept; thread-safe.

    Attributes:
        kind: ``file``, ``desktop`` or ``memory``.
    """

    kind = "memory"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._held: DeviceCredential | None = None

    @property
    def persistent(self) -> bool | None:
        """Whether :meth:`save` survives a restart; ``None`` while the desktop host has not decided."""
        return False

    @property
    def protected(self) -> bool | None:
        """Whether the kept credential is encrypted by the system keychain; ``None`` if not stored."""
        return None

    def current(self) -> DeviceCredential | None:
        with self._lock:
            return self._held

    def hold(self, credential: DeviceCredential) -> None:
        """Keep ``credential`` in memory only, for this process."""
        with self._lock:
            self._held = credential

    def save(self, credential: DeviceCredential) -> None:
        """Keep ``credential`` as permanently as this store can."""
        self.hold(credential)

    def clear(self) -> None:
        with self._lock:
            self._held = None


def _owner_only(path: Path) -> None:
    info = path.stat()
    if info.st_mode & (stat.S_IRWXG | stat.S_IRWXO) or info.st_uid != os.geteuid() or not stat.S_ISREG(info.st_mode):
        raise CredentialError(f"The device credential file {path} must be a regular file readable by its owner only (chmod 600).")


class FileStore(CredentialStore):
    """A credential file that only its owner can read."""

    kind = "file"

    def __init__(self, path: Path):
        super().__init__()
        self.path = path
        if os.name != "posix":
            raise CredentialError("A device credential file is not supported on this system; use the desktop application.")
        if path.exists():
            _owner_only(path)
            try:
                document = json.loads(path.read_text(encoding="utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise CredentialError(f"The device credential file {path} is not valid JSON.") from None
            self._held = credential_from(document)

    @property
    def persistent(self) -> bool:
        return True

    @property
    def protected(self) -> bool:
        return False

    def save(self, credential: DeviceCredential) -> None:
        temporary = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                json.dump(credential.document(), file)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self.path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        self.hold(credential)

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)
        super().clear()


class DesktopStore(CredentialStore):
    """The Electron host keeps the credential; this process holds it after the handoff.

    Args:
        emit: Sends one control event to the host over the private standard output pipe.
    """

    kind = "desktop"

    def __init__(self, emit: Callable[[dict], None]):
        super().__init__()
        self._emit = emit
        self._persistent: bool | None = None
        self._protected: bool | None = None

    @property
    def persistent(self) -> bool | None:
        with self._lock:
            return self._persistent

    @property
    def protected(self) -> bool | None:
        with self._lock:
            return self._protected

    def receive(self, message: dict) -> None:
        """Apply a control message of the host.

        Raises:
            CredentialError: The message is unknown or its credential malformed.
        """
        match message.get("type"):
            case "credential-storage":
                persistent, protected = message.get("persistent"), message.get("protected")
                # Identity, not equality: 1 and 0 are no storage states.
                if not all(value is True or value is False or value is None for value in (persistent, protected)):
                    raise CredentialError("The storage state is true, false or null.")
                with self._lock:
                    self._persistent, self._protected = persistent, protected
            case "device-credential":
                self.hold(credential_from(message))
            case _:
                raise CredentialError("Unknown desktop control message.")

    def save(self, credential: DeviceCredential) -> None:
        """Hold the credential and ask the host to keep it; the host reports how it was stored."""
        self.hold(credential)
        self._emit({"event": "device-credential-store", **credential.document()})

    def clear(self) -> None:
        """Forget the credential and ask the host to remove it; storage is unknown again, as at start."""
        super().clear()
        with self._lock:
            self._persistent = self._protected = None
        self._emit({"event": "device-credential-clear"})


def tls_context(ca_file: Path | None) -> ssl.SSLContext:
    """System trust plus an optional own CA file; verification cannot be turned off."""
    context = ssl.create_default_context()
    if ca_file is not None:
        context.load_verify_locations(cafile=str(ca_file))
    return context


def pair_device(origin: str, code: str, name: str, ca_file: Path | None = None) -> DeviceCredential:
    """Redeem a pairing code at the server and return the new credential (not yet stored).

    Only the given HTTPS origin is contacted; its certificate must be trusted by the system or the
    CA file, and a redirect is refused.

    Raises:
        PairingFailed: The server refused the code or answered unexpectedly.
        CredentialError: The origin is not HTTPS.
        OSError, ssl.SSLError: The server cannot be reached or its certificate is not trusted.
    """
    origin = server_origin(origin)
    parts = urlsplit(origin)
    connection = http.client.HTTPSConnection(parts.hostname, parts.port or 443, timeout=PAIR_TIMEOUT, context=tls_context(ca_file))
    try:
        connection.request(
            "POST", PAIR_PATH, json.dumps({"code": code, "name": name}),
            {"content-type": "application/json", "accept": "application/json"},
        )
        response = connection.getresponse()
        body = response.read(RESPONSE_LIMIT + 1)
    finally:
        connection.close()
    if 300 <= response.status < 400:
        raise PairingFailed("redirect_refused", "The server answered with a redirect; pairing only uses the given origin.")
    try:
        document = json.loads(body) if len(body) <= RESPONSE_LIMIT else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        document = None
    if response.status != 200:
        detail = document.get("detail") if isinstance(document, dict) else None
        code_name = detail.get("code") if isinstance(detail, dict) and isinstance(detail.get("code"), str) else "pairing_failed"
        raise PairingFailed(code_name, f"The server refused the pairing ({response.status}).")
    if not isinstance(document, dict):
        raise PairingFailed("invalid_response", "The server's pairing answer is not valid.")
    try:
        return credential_from({**document, "origin": origin})
    except CredentialError:
        raise PairingFailed("invalid_response", "The server's pairing answer is not valid.") from None
