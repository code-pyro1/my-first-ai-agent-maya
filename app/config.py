"""Configuration loading and validation.

Settings come from the environment (optionally a project ``.env``). Anything
unsafe for this loopback-only release is refused at startup with a clear
message rather than silently corrected, matching PRD section 9.5.
"""

from __future__ import annotations

import ipaddress
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

from .errors import ConfigError

PROJECT_ROOT = Path(__file__).resolve().parent.parent
STATIC_ROOT = PROJECT_ROOT / "app" / "static"

_LOOPBACK_NAMES = {"127.0.0.1", "localhost", "::1"}


def _as_int(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a whole number, got {raw!r}.") from exc
    if not minimum <= value <= maximum:
        raise ConfigError(f"{name} must be between {minimum} and {maximum}, got {value}.")
    return value


def _as_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _is_loopback_host(host: str) -> bool:
    if host in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class Settings:
    mode: str
    host: str
    port: int
    origin: str
    data_dir: Path
    ollama_base_url: str
    generation_model: str
    embedding_model: str
    enquiry_retention_days: int
    generation_timeout_seconds: int
    langsmith_tracing: bool

    # ---------------------------------------------------------------- paths
    @property
    def database_path(self) -> Path:
        return self.data_dir / "studioguide.sqlite3"

    @property
    def secret_path(self) -> Path:
        return self.data_dir / "secret.key"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def maintenance_lock_path(self) -> Path:
        return self.data_dir / "maintenance.lock"

    @property
    def is_demo(self) -> bool:
        return self.mode == "demo"

    # ------------------------------------------------------------ validation
    def validate(self) -> None:
        if self.mode not in {"demo", "production"}:
            raise ConfigError("APP_MODE must be 'demo' or 'production'.")
        if not _is_loopback_host(self.host):
            raise ConfigError(
                f"APP_HOST must be a loopback address in this release, got {self.host!r}. "
                "Public deployment is out of scope."
            )
        parsed = urlparse(self.origin)
        if parsed.scheme not in {"http", "https"} or parsed.hostname is None:
            raise ConfigError(f"APP_ORIGIN must be an absolute URL, got {self.origin!r}.")
        if not _is_loopback_host(parsed.hostname):
            raise ConfigError("APP_ORIGIN must point at a loopback host in this release.")
        if parsed.port != self.port:
            raise ConfigError(
                f"APP_ORIGIN port ({parsed.port}) must match APP_PORT ({self.port})."
            )
        if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
            raise ConfigError("APP_ORIGIN must not contain a path, query or fragment.")

        ollama = urlparse(self.ollama_base_url)
        if ollama.scheme != "http" or ollama.hostname is None:
            raise ConfigError("OLLAMA_BASE_URL must be an http URL.")
        if not _is_loopback_host(ollama.hostname):
            raise ConfigError(
                "OLLAMA_BASE_URL must be a loopback address; remote model services are not allowed."
            )
        if ollama.path not in {"", "/"} or ollama.query or ollama.fragment:
            raise ConfigError("OLLAMA_BASE_URL must not contain a path, query or fragment.")

        data_dir = self.data_dir.resolve()
        if STATIC_ROOT.resolve() in data_dir.parents or data_dir == STATIC_ROOT.resolve():
            raise ConfigError("APP_DATA_DIR must not live under app/static.")
        if data_dir == PROJECT_ROOT or PROJECT_ROOT in data_dir.parents and data_dir.name == "":
            raise ConfigError("APP_DATA_DIR must be a dedicated directory, not the project root.")

    # --------------------------------------------------------------- loading
    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv(PROJECT_ROOT / ".env", override=False)

        mode = os.environ.get("APP_MODE", "demo").strip().lower()
        host = os.environ.get("APP_HOST", "127.0.0.1").strip()
        port = _as_int("APP_PORT", 8000, 1, 65535)
        origin = os.environ.get("APP_ORIGIN", f"http://{host}:{port}").strip().rstrip("/")
        data_raw = os.environ.get("APP_DATA_DIR", "./data").strip() or "./data"
        data_dir = Path(data_raw).expanduser()
        if not data_dir.is_absolute():
            data_dir = PROJECT_ROOT / data_dir

        settings = cls(
            mode=mode,
            host=host,
            port=port,
            origin=origin,
            data_dir=data_dir,
            ollama_base_url=os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434").strip().rstrip("/"),
            generation_model=os.environ.get("GENERATION_MODEL", "qwen3:1.7b").strip(),
            embedding_model=os.environ.get("EMBEDDING_MODEL", "nomic-embed-text:v1.5").strip(),
            enquiry_retention_days=_as_int("ENQUIRY_RETENTION_DAYS", 30, 1, 365),
            generation_timeout_seconds=_as_int("GENERATION_TIMEOUT_SECONDS", 120, 5, 600),
            langsmith_tracing=_as_bool("LANGSMITH_TRACING", False),
        )
        settings.validate()
        return settings


def ensure_data_dir(settings: Settings) -> None:
    """Create the private application directory with restrictive permissions."""
    for path in (settings.data_dir, settings.uploads_dir, settings.logs_dir):
        path.mkdir(parents=True, exist_ok=True)
        try:
            path.chmod(stat.S_IRWXU)  # 0700
        except OSError:  # pragma: no cover - filesystem-dependent
            pass


def load_secret(settings: Settings) -> bytes:
    """Read the application secret, which bootstrap creates exactly once."""
    path = settings.secret_path
    try:
        value = path.read_bytes().strip()
    except FileNotFoundError as exc:
        raise ConfigError(
            f"Application secret is missing at {path}. Run: python -m app.cli bootstrap"
        ) from exc
    if len(value) < 32:
        raise ConfigError(
            f"Application secret at {path} is too short or corrupt. Run: python -m app.cli bootstrap"
        )
    return value


def create_secret(settings: Settings) -> bytes:
    """Create a random secret if none exists. Idempotent by design."""
    import secrets

    ensure_data_dir(settings)
    path = settings.secret_path
    if path.exists():
        return load_secret(settings)
    value = secrets.token_urlsafe(48).encode("ascii")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, value)
    finally:
        os.close(fd)
    try:
        path.chmod(0o600)
    except OSError:  # pragma: no cover
        pass
    return load_secret(settings)
