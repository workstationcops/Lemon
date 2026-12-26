"""Secure local secret & setting storage for Lemon desktop and source installs.

Secrets are stored in the OS credential vault via ``keyring`` (Windows Credential
Manager on Windows) with an atomic JSON fallback at ``%LOCALAPPDATA%\\Lemon\\config.json``
(strictly outside the repository). Pure stdlib + optional ``keyring`` only:
zero HTTP/LLM imports, zero floats, and zero ``src.engine`` / ``src.ai`` imports.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from src.paths import get_user_data_dir

logger = logging.getLogger(__name__)

KEYRING_SERVICE_NAME = "lemon-d2c-os"

MANAGED_SECRET_KEYS: frozenset[str] = frozenset(  # noqa: S105
    {
        "GEMINI_API_KEY",
        "AI_FALLBACK_API_KEY",
        "DATALAB_API_KEY",
        "COMPOSIO_API_KEY",
        "LEMON_IMAP_APP_PASSWORD",
        "SHOPIFY_ADMIN_TOKEN",
        "SHOPIFY_CLIENT_ID",
        "SHOPIFY_CLIENT_SECRET",
        "RAZORPAY_KEY_ID",
        "RAZORPAY_KEY_SECRET",
        "SHIPROCKET_PASSWORD",
        "LEMON_BANKING_API_KEY",
        "LEMON_BANKING_API_SECRET",
    }
)

# Keys Lemon used before. They can still be listed and deleted, never set again.
RETIRED_KEY_NAMES: frozenset[str] = frozenset({"GSP_API_KEY", "GSP_API_SECRET"})

MANAGED_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "LEMON_OFFLINE_MODE",
        "LEMON_AI_ENABLED",
        "LEMON_AI_MONTHLY_BUDGET_INR",
        "LEMON_AI_CONSENT_AT",
        "LEMON_AI_CONSENT_VERSION",
        "AI_THINKING_LEVEL",
        "AI_MODEL_CHAT",
        "AI_FALLBACK_BASE_URL",
        "AI_FALLBACK_MODEL",
        "USD_TO_INR_RATE",
        "COMPOSIO_AUTH_CONFIG_ID",
        "COMPOSIO_USER_ID",
        "COMPOSIO_BASE_URL",
        "LEMON_IMAP_EMAIL",
        "LEMON_IMAP_HOST",
        "LEMON_IMAP_PORT",
        "LEMON_IMAP_FOLDER",
        "SHOPIFY_SHOP_DOMAIN",
        "SHOPIFY_API_VERSION",
        "SHIPROCKET_EMAIL",
        "GSP_BASE_URL",
        "LEMON_BANKING_BASE_URL",
        "LEMON_DB_PATH",
        "LEMON_NO_BROWSER",
    }
)

_DOTENV_LINE_RE = re.compile(
    r"^(\s*(?:export\s+)?)([A-Za-z_][A-Za-z0-9_]*)(\s*)=.*$"
)


@dataclass(frozen=True)
class SecretWriteResult:
    key: str
    backend: str
    stored_in_keyring: bool
    config_path: str
    masked_preview: str


@dataclass(frozen=True)
class SecretStatusEntry:
    key: str
    configured: bool
    source: str
    masked_preview: str
    retired: bool = False


_CONFIG_LOCK = threading.RLock()


def resolve_user_config_path() -> Path:
    """Resolve the out-of-repo user config file path."""
    override = os.getenv("LEMON_CONFIG_PATH", "").strip()
    if override:
        return Path(override).expanduser()
    return get_user_data_dir() / "config.json"


def mask_secret(value: str) -> str:
    """Return a never-revealing masked preview of a secret value."""
    if not value:
        return ""
    if len(value) <= 4:
        return "••••"
    return f"••••{value[-4:]}"


def _get_keyring_module() -> Any | None:
    try:
        import keyring
    except Exception as exc:
        logger.debug("keyring module unavailable: %s", type(exc).__name__)
        return None
    return keyring


def _backend_is_unusable(backend: Any) -> bool:
    cls = type(backend)
    module_name = str(getattr(cls, "__module__", "") or "")
    class_name = str(getattr(cls, "__name__", "") or "")
    descriptor = f"{module_name}.{class_name}".lower()
    if "backends.fail" in descriptor or "backends.null" in descriptor:
        return True
    if "fail" in class_name.lower() or "null" in class_name.lower():
        return True
    inner = getattr(backend, "backends", None)
    if isinstance(inner, (list, tuple)):
        return not inner or all(_backend_is_unusable(item) for item in inner)
    return False


def _active_keyring_backend() -> Any | None:
    kr = _get_keyring_module()
    if kr is None:
        return None
    try:
        backend = kr.get_keyring()
    except Exception as exc:
        logger.debug("keyring backend lookup failed: %s", type(exc).__name__)
        return None
    if _backend_is_unusable(backend):
        return None
    return backend


def is_keyring_available() -> bool:
    """Return True when a real, usable OS keyring backend is active."""
    return _active_keyring_backend() is not None


def get_keyring_backend_name() -> str:
    """Return a friendly backend identifier for status displays."""
    backend = _active_keyring_backend()
    if backend is None:
        return "unavailable"
    if sys.platform == "win32":
        return "windows_credential_manager"
    return "keyring"


def _empty_local_config() -> dict[str, dict[str, str]]:
    return {"secrets": {}, "config": {}}


def load_local_config(config_path: Path | None = None) -> dict[str, dict[str, str]]:
    """Load structured or legacy flat JSON config safely, never crashing."""
    path = config_path or resolve_user_config_path()
    if not path.exists():
        return _empty_local_config()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.debug("Could not parse local config JSON at %s: %s", path, type(exc).__name__)
        return _empty_local_config()
    result = _empty_local_config()
    if not isinstance(raw, dict):
        return result
    secrets_section = raw.get("secrets")
    config_section = raw.get("config")
    if isinstance(secrets_section, dict) or isinstance(config_section, dict):
        if isinstance(secrets_section, dict):
            for key, value in secrets_section.items():
                if isinstance(key, str) and isinstance(value, str):
                    result["secrets"][key] = value
        if isinstance(config_section, dict):
            for key, value in config_section.items():
                if isinstance(key, str) and isinstance(value, str):
                    result["config"][key] = value
        return result
    # Legacy flat {"KEY": "value"} layout: treat entries as config/settings.
    for key, value in raw.items():
        if isinstance(key, str) and isinstance(value, str):
            result["config"][key] = value
    return result


def _write_local_config(data: dict[str, dict[str, str]], config_path: Path) -> None:
    """Atomically write the out-of-repo config JSON with best-effort 0600 permissions."""
    config_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".config-", suffix=".tmp", dir=str(config_path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, config_path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.remove(tmp_name)
            except OSError as exc:
                logger.debug("Could not remove temp config file: %s", type(exc).__name__)
    try:
        os.chmod(config_path, 0o600)
    except OSError as exc:
        logger.debug("chmod 0600 not supported on this platform: %s", type(exc).__name__)


def _credential_source() -> str:
    return "windows_credential_manager" if sys.platform == "win32" else "keyring"


def get_secret(
    key: str,
    *,
    dotenv: dict[str, str] | None = None,
    config_path: Path | None = None,
    allow_keyring: bool = True,
    explicit_env_path: bool = False,
) -> tuple[str, str]:
    """Resolve one secret/setting with strict precedence.

    Precedence: process env > OS keyring (unless keyring bypassed) > local config
    JSON > explicit .env dict > unset. When ``explicit_env_path`` is True (tests
    pass an explicit env_path), host keyring and host config are skipped.
    """
    env_value = os.getenv(key)
    if env_value:
        return env_value, "env"

    if not explicit_env_path:
        in_keyring = key in MANAGED_SECRET_KEYS or key in RETIRED_KEY_NAMES
        if allow_keyring and in_keyring and is_keyring_available():
            kr = _get_keyring_module()
            if kr is not None:
                try:
                    stored = kr.get_password(KEYRING_SERVICE_NAME, key)
                except Exception as exc:
                    logger.debug("keyring read failed for %s: %s", key, type(exc).__name__)
                    stored = ""
                if isinstance(stored, str) and stored:
                    return stored, _credential_source()

        local = load_local_config(config_path)
        secret_val = local["secrets"].get(key, "")
        if secret_val:
            return secret_val, "local_config_json"
        config_val = local["config"].get(key, "")
        if config_val:
            return config_val, "local_config_json"

    if dotenv:
        dotenv_val = dotenv.get(key, "")
        if dotenv_val:
            return dotenv_val, "dotenv"

    return "", "unset"


def get_setting(
    key: str,
    default: str = "",
    dotenv: dict[str, str] | None = None,
    *,
    config_path: Path | None = None,
    allow_keyring: bool = True,
    explicit_env_path: bool = False,
) -> str:
    """Return a secret/setting value or ``default`` when unset."""
    value, _source = get_secret(
        key,
        dotenv=dotenv,
        config_path=config_path,
        allow_keyring=allow_keyring,
        explicit_env_path=explicit_env_path,
    )
    return value if value else default


def _validate_managed_key(key: str) -> str:
    cleaned = (key or "").strip()
    if cleaned not in MANAGED_SECRET_KEYS:
        raise ValueError(f"Unsupported secret key '{cleaned}'.")
    return cleaned


def _clean_secret_value(value: str) -> str:
    cleaned = (value or "").strip()
    if not cleaned:
        raise ValueError("Secret value cannot be blank.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("Secret value cannot contain control characters.")
    return cleaned


def _remove_key_from_local_config(
    key: str, config_path: Path, *, only_if_exists: bool
) -> None:
    if only_if_exists and not config_path.exists():
        return
    if not config_path.exists():
        return
    data = load_local_config(config_path)
    changed = False
    if key in data["secrets"]:
        del data["secrets"][key]
        changed = True
    if key in data["config"]:
        del data["config"][key]
        changed = True
    if changed:
        _write_local_config(data, config_path)


def _clear_manual_ai_off(config_path: Path) -> None:
    with _CONFIG_LOCK:
        if not config_path.exists():
            return
        data = load_local_config(config_path)
        if data["config"].get("LEMON_AI_ENABLED") == "0":
            del data["config"]["LEMON_AI_ENABLED"]
            _write_local_config(data, config_path)


def set_secret(
    key: str,
    value: str,
    *,
    config_path: Path | None = None,
    prefer_keyring: bool = True,
) -> SecretWriteResult:
    """Store a managed secret in the OS keyring or atomic local config fallback."""
    if (key or "").strip() in RETIRED_KEY_NAMES:
        raise ValueError(
            "This key is no longer used because Lemon does not file GST returns online. "
            "You can delete it."
        )
    clean_key = _validate_managed_key(key)
    cleaned = _clean_secret_value(value)
    path = config_path or resolve_user_config_path()

    if prefer_keyring and is_keyring_available():
        kr = _get_keyring_module()
        if kr is not None:
            try:
                kr.set_password(KEYRING_SERVICE_NAME, clean_key, cleaned)
            except Exception as exc:
                logger.debug(
                    "keyring write failed for %s: %s", clean_key, type(exc).__name__
                )
            else:
                _remove_key_from_local_config(clean_key, path, only_if_exists=True)
                if clean_key in {"GEMINI_API_KEY", "DATALAB_API_KEY"}:
                    _clear_manual_ai_off(path)
                return SecretWriteResult(
                    key=clean_key,
                    backend=_credential_source(),
                    stored_in_keyring=True,
                    config_path=str(path),
                    masked_preview=mask_secret(cleaned),
                )

    with _CONFIG_LOCK:
        data = load_local_config(path)
        data["secrets"][clean_key] = cleaned
        if clean_key in {"GEMINI_API_KEY", "DATALAB_API_KEY"} and (
            data["config"].get("LEMON_AI_ENABLED") == "0"
        ):
            del data["config"]["LEMON_AI_ENABLED"]
        _write_local_config(data, path)
    return SecretWriteResult(
        key=clean_key,
        backend="local_config_json",
        stored_in_keyring=False,
        config_path=str(path),
        masked_preview=mask_secret(cleaned),
    )


def delete_secret(
    key: str,
    *,
    config_path: Path | None = None,
    allow_keyring: bool = True,
) -> bool:
    """Remove a managed secret from both keyring and local config fallback."""
    clean_key = (key or "").strip()
    if clean_key not in RETIRED_KEY_NAMES:
        clean_key = _validate_managed_key(clean_key)
    path = config_path or resolve_user_config_path()
    removed = False

    if allow_keyring and is_keyring_available():
        kr = _get_keyring_module()
        if kr is not None:
            existing: str | None = None
            try:
                got = kr.get_password(KEYRING_SERVICE_NAME, clean_key)
                existing = got if isinstance(got, str) else None
            except Exception as exc:
                logger.debug("keyring lookup failed for %s: %s", clean_key, type(exc).__name__)
            if existing:
                try:
                    kr.delete_password(KEYRING_SERVICE_NAME, clean_key)
                    removed = True
                except Exception as exc:
                    logger.debug(
                        "keyring delete failed for %s: %s", clean_key, type(exc).__name__
                    )

    if path.exists():
        data = load_local_config(path)
        changed = False
        if clean_key in data["secrets"]:
            del data["secrets"][clean_key]
            changed = True
        if clean_key in data["config"]:
            del data["config"][clean_key]
            changed = True
        if changed:
            _write_local_config(data, path)
            removed = True

    return removed


def set_config_value(
    key: str,
    value: str,
    *,
    config_path: Path | None = None,
) -> str:
    """Store one non-secret allowlisted configuration value in out-of-repo config.json."""
    clean_key = (key or "").strip()
    if clean_key not in MANAGED_CONFIG_KEYS:
        raise ValueError(f"Unsupported config key '{clean_key}'.")
    cleaned = (value or "").strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("Config value cannot contain control characters.")
    path = config_path or resolve_user_config_path()
    with _CONFIG_LOCK:
        data = load_local_config(path)
        if cleaned:
            data["config"][clean_key] = cleaned
        else:
            data["config"].pop(clean_key, None)
        _write_local_config(data, path)
    return cleaned


def delete_config_value(
    key: str,
    *,
    config_path: Path | None = None,
) -> bool:
    """Remove one non-secret allowlisted configuration value from local config.json."""
    clean_key = (key or "").strip()
    if clean_key not in MANAGED_CONFIG_KEYS:
        raise ValueError(f"Unsupported config key '{clean_key}'.")
    path = config_path or resolve_user_config_path()
    with _CONFIG_LOCK:
        if not path.exists():
            return False
        data = load_local_config(path)
        if clean_key not in data["config"]:
            return False
        del data["config"][clean_key]
        _write_local_config(data, path)
    return True


def list_secret_statuses(
    *,
    dotenv: dict[str, str] | None = None,
    config_path: Path | None = None,
    allow_keyring: bool = True,
) -> list[SecretStatusEntry]:
    """Return masked metadata for every managed secret (never raw values).

    Retired keys are listed only while a value is still stored.
    """
    entries: list[SecretStatusEntry] = []
    for key in sorted(MANAGED_SECRET_KEYS | RETIRED_KEY_NAMES):
        value, source = get_secret(
            key,
            dotenv=dotenv,
            config_path=config_path,
            allow_keyring=allow_keyring,
        )
        configured = bool(value)
        retired = key in RETIRED_KEY_NAMES
        if retired and not configured:
            continue
        entries.append(
            SecretStatusEntry(
                key=key,
                configured=configured,
                source=source,
                masked_preview=mask_secret(value) if configured else "",
                retired=retired,
            )
        )
    return entries


def _parse_dotenv(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        values[key.strip()] = val.strip().strip('"').strip("'")
    return values


def migrate_dotenv_secrets(
    dotenv_path: Path,
    *,
    config_path: Path | None = None,
    prefer_keyring: bool = True,
    scrub_dotenv: bool = False,
) -> dict[str, Any]:
    """Migrate managed secrets from a plaintext .env into secure storage."""
    parsed = _parse_dotenv(dotenv_path)
    migrated_keys: list[str] = []
    backend_by_key: dict[str, str] = {}
    for key in sorted(MANAGED_SECRET_KEYS):
        raw_value = parsed.get(key, "").strip()
        if not raw_value:
            continue
        result = set_secret(
            key,
            raw_value,
            config_path=config_path,
            prefer_keyring=prefer_keyring,
        )
        migrated_keys.append(key)
        backend_by_key[key] = result.backend

    migrated_set = set(migrated_keys)
    skipped_keys = sorted(MANAGED_SECRET_KEYS - migrated_set)

    scrubbed = False
    if scrub_dotenv and dotenv_path.exists() and migrated_set:
        raw_text = dotenv_path.read_text(encoding="utf-8")
        had_trailing_newline = raw_text.endswith(("\n", "\r"))
        rewritten: list[str] = []
        for line in raw_text.splitlines():
            stripped = line.strip()
            if stripped.startswith("#") or "=" not in stripped:
                rewritten.append(line)
                continue
            match = _DOTENV_LINE_RE.match(line)
            if match and match.group(2) in migrated_set:
                rewritten.append(f"{match.group(1)}{match.group(2)}=")
            else:
                rewritten.append(line)
        new_text = "\n".join(rewritten)
        if had_trailing_newline:
            new_text += "\n"
        dotenv_path.write_text(new_text, encoding="utf-8")
        scrubbed = True

    return {
        "migrated_keys": migrated_keys,
        "skipped_keys": skipped_keys,
        "backend_by_key": backend_by_key,
        "scrubbed": scrubbed,
    }


# ---------------------------------------------------------------------------
# AI switch, consent and monthly budget: the one place that decides if AI is on
# ---------------------------------------------------------------------------

# Change it whenever the list below says more than before: then everyone is asked again.
AI_CONSENT_VERSION = "2026-12-24.2"
AI_DEFAULT_MONTHLY_BUDGET_INR = Decimal("1000")
AI_MAX_MONTHLY_BUDGET_INR = Decimal("1000000")

_WHAT_IS_SENT: tuple[str, ...] = (
    "Bills you give Lemon (photos, PDFs and text, including ones synced from email), with "
    "supplier names, GSTINs and amounts, plus your business name and GSTIN.",
    "When Lemon looks for bills in your email: the sender, subject, first words and file names of "
    "emails that may hold one, so that it can leave the others alone.",
    "Questions you type, with a summary of your books: your business name and GST number, totals "
    "of sales, GST and bills, names of suppliers with their invoice numbers, amounts and what was "
    "bought, and numbers of orders with a refund or an open point. It has no names or addresses "
    "of your customers.",
    "Unmatched bank statement lines, product names that need an HSN code, and supplier "
    "invoice details that nearly match your GST records.",
    "When Lemon uses a website for you, what you asked, your business name, state and GST number, "
    "and the text and button names of the pages it opens. Lemon asks you before it uses a website "
    "you did not name.",
    "It goes to Google's Gemini service under your own key. On Google's free tier, Google "
    "may use what you send to improve its products. On the paid tier it does not.",
    "Lemon does not send your saved passwords or bank and email logins, or your whole books "
    "database.",
    "You can switch this off at any time in Setup. Lemon then works fully by hand.",
)


@dataclass(frozen=True)
class AIState:
    enabled: bool
    key: str
    consent_given: bool
    consent_at: str
    switch_on: bool
    managed_by_environment: bool
    # Kept for API compatibility; consent-version bumps never turn AI off.
    consent_outdated: bool = False
    datalab_key: str = ""
    datalab_enabled: bool = False

    @property
    def key_saved(self) -> bool:
        return bool(self.key)

    @property
    def datalab_saved(self) -> bool:
        return bool(self.datalab_key)


def load_dotenv(path: Path | None = None) -> dict[str, str]:
    """Read ``.env`` (in the start folder) without touching the process environment."""
    try:
        return _parse_dotenv(path or Path(".env"))
    except (OSError, UnicodeDecodeError) as exc:
        logger.debug("Could not read .env: %s", type(exc).__name__)
        return {}


def what_is_sent() -> list[str]:
    """Plain sentences for the consent screen and ``lemon ai on``."""
    sentences = list(_WHAT_IS_SENT)
    dotenv = load_dotenv()
    base = get_setting("AI_FALLBACK_BASE_URL", "", dotenv)
    if base and get_setting("AI_FALLBACK_API_KEY", "", dotenv):
        host = base.split("//", 1)[-1].split("/", 1)[0]
        sentences.insert(
            -2,
            "If Google is unavailable, typed text also goes to the backup service set up on "
            f"this computer ({host}).",
        )
    if get_setting("DATALAB_API_KEY", "", dotenv):
        sentences.insert(
            -2,
            "Photos, scans and PDF bills that Lemon cannot read by itself go to Datalab, the "
            "reading service you added with your own key. Lemon asks Datalab to delete its copy "
            "after reading.",
        )
    return sentences


def _switch_from(values: dict[str, str]) -> bool | None:
    """Read an on/off choice from one source; None when that source says nothing."""
    enabled = values.get("LEMON_AI_ENABLED", "").strip()
    if enabled:
        return enabled == "1"
    offline = values.get("LEMON_OFFLINE_MODE", "").strip()
    if offline:
        return offline == "0"
    return None


def _environment_switch() -> bool | None:
    if os.getenv("LEMON_OFFLINE_MODE", "").strip() == "1":
        return False  # the whole-app offline switch always wins
    return _switch_from(dict(os.environ))


def read_ai_state(
    dotenv: dict[str, str] | None = None,
    *,
    explicit_env_path: bool = False,
    config_path: Path | None = None,
    api_key: str | None = None,
) -> AIState:
    """Gemini and Datalab start ON natively whenever their keys are saved.

    Switch: process environment, then saved setting, then ``.env``; otherwise ON.
    With ``explicit_env_path`` the given ``.env`` is the whole configuration.
    """
    if dotenv is None:
        dotenv = {} if explicit_env_path else load_dotenv()
    saved = {} if explicit_env_path else load_local_config(config_path)["config"]
    managed = _environment_switch()
    switch = managed
    if switch is None:
        switch = _switch_from(saved)
    if switch is None:
        switch = _switch_from(dotenv)
    if switch is None:
        switch = True

    key = api_key
    if key is None:
        key = ""
        for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
            key = get_setting(
                name, "", dotenv, config_path=config_path, explicit_env_path=explicit_env_path
            ).strip()
            if key:
                break

    datalab_key = get_setting(
        "DATALAB_API_KEY", "", dotenv, config_path=config_path, explicit_env_path=explicit_env_path
    ).strip()

    consent = dotenv if explicit_env_path else saved
    agreed_version = consent.get("LEMON_AI_CONSENT_VERSION", "")
    enabled = bool(switch) and bool(key)
    datalab_enabled = bool(switch) and bool(datalab_key)
    consent_given = bool(agreed_version) or enabled or datalab_enabled
    return AIState(
        enabled=enabled,
        key=key,
        consent_given=consent_given,
        consent_at=consent.get("LEMON_AI_CONSENT_AT", ""),
        switch_on=bool(switch),
        managed_by_environment=managed is not None,
        consent_outdated=False,
        datalab_key=datalab_key,
        datalab_enabled=datalab_enabled,
    )


def parse_ai_budget(value: object) -> Decimal:
    """Validate a monthly budget in rupees."""
    error = ValueError(
        f"Enter the monthly budget in rupees, from 0 to {AI_MAX_MONTHLY_BUDGET_INR}."
    )
    if isinstance(value, bool):
        raise error
    try:
        amount = Decimal(str(value).strip().replace(",", ""))
    except InvalidOperation:
        raise error from None
    if not amount.is_finite() or not Decimal("0") <= amount <= AI_MAX_MONTHLY_BUDGET_INR:
        raise error
    return amount.quantize(Decimal("0.01"))


def read_ai_budget(
    dotenv: dict[str, str] | None = None,
    *,
    explicit_env_path: bool = False,
    config_path: Path | None = None,
) -> Decimal:
    if dotenv is None:
        dotenv = {} if explicit_env_path else load_dotenv()
    raw = get_setting(
        "LEMON_AI_MONTHLY_BUDGET_INR",
        "",
        dotenv,
        config_path=config_path,
        explicit_env_path=explicit_env_path,
    )
    if not raw:
        return AI_DEFAULT_MONTHLY_BUDGET_INR
    try:
        return parse_ai_budget(raw)
    except ValueError:
        logger.warning("Ignoring an unreadable monthly AI budget setting.")
        return AI_DEFAULT_MONTHLY_BUDGET_INR


def read_usd_to_inr(dotenv: dict[str, str] | None = None) -> Decimal:
    raw = get_setting("USD_TO_INR_RATE", "85.00", load_dotenv() if dotenv is None else dotenv)
    try:
        rate = Decimal(raw.strip())
    except InvalidOperation:
        return Decimal("85.00")
    return rate if rate.is_finite() and rate > 0 else Decimal("85.00")


def update_ai_settings(
    *,
    enabled: bool | None = None,
    consent: bool | None = None,
    monthly_budget_inr: object = None,
    config_path: Path | None = None,
) -> AIState:
    """Validate everything first, then save in one write. Raises ``ValueError`` in plain words."""
    path = config_path or resolve_user_config_path()
    updates: dict[str, str] = {}
    removals: list[str] = []

    with _CONFIG_LOCK:
        state = read_ai_state(config_path=path)
        if monthly_budget_inr is not None:
            budget = parse_ai_budget(monthly_budget_inr)
            if os.getenv("LEMON_AI_MONTHLY_BUDGET_INR", "").strip():
                raise ValueError(
                    "This computer's start-up settings fix the monthly budget, so it cannot be "
                    "changed here."
                )
            updates["LEMON_AI_MONTHLY_BUDGET_INR"] = str(budget)
        saved_cfg = load_local_config(path)["config"]
        if consent is True and saved_cfg.get("LEMON_AI_CONSENT_VERSION") != AI_CONSENT_VERSION:
            updates["LEMON_AI_CONSENT_VERSION"] = AI_CONSENT_VERSION
            updates["LEMON_AI_CONSENT_AT"] = (
                datetime.now(timezone.utc).replace(microsecond=0).isoformat()
            )
        elif consent is False:
            removals += ["LEMON_AI_CONSENT_VERSION", "LEMON_AI_CONSENT_AT"]
            updates["LEMON_AI_ENABLED"] = "0"
        if enabled is not None:
            if state.managed_by_environment and enabled != state.switch_on:
                word = "on" if state.switch_on else "off"
                raise ValueError(
                    f"This computer's start-up settings keep AI switched {word}, so it cannot "
                    "be changed here."
                )
            if enabled:
                if not (state.key_saved or state.datalab_saved):
                    raise ValueError("Save your Gemini key first, then switch AI on.")
                if (
                    consent is True or not saved_cfg.get("LEMON_AI_CONSENT_VERSION")
                ) and "LEMON_AI_CONSENT_VERSION" not in updates:
                    updates["LEMON_AI_CONSENT_VERSION"] = AI_CONSENT_VERSION
                    updates["LEMON_AI_CONSENT_AT"] = (
                        datetime.now(timezone.utc).replace(microsecond=0).isoformat()
                    )
                removals = [
                    name
                    for name in removals
                    if name not in {"LEMON_AI_CONSENT_VERSION", "LEMON_AI_CONSENT_AT"}
                ]
            updates["LEMON_AI_ENABLED"] = "1" if enabled else "0"

        if updates or removals:
            data = load_local_config(path)
            data["config"].update(updates)
            for name in removals:
                data["config"].pop(name, None)
            _write_local_config(data, path)
        return read_ai_state(config_path=path)
