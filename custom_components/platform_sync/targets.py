"""Target adapters for Google Assistant, HomeKit and Matterbridge."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
import inspect
import json
from pathlib import Path
import re
import secrets
from typing import Any
from http import HTTPStatus
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from homeassistant.core import HomeAssistant
from homeassistant.util import yaml as yaml_util

from .config import SyncConfig
from .const import TargetPlatform
from .homekit_pairing import inactive_entry
from .models import TargetPlan, normalize_entities


MATTER_PLUGIN = "matterbridge-hass"
MATTER_REQUEST_TIMEOUT = 15.0
MATTER_CONFIG_PERSIST_TIMEOUT = 30.0
MATTER_PLUGIN_RESTART_TIMEOUT = 180.0
MATTER_BACKUP_TIMEOUT = 120.0
MATTER_RUNTIME_TIMEOUT = 180.0
GOOGLE_SYNC_TIMEOUT = 30.0
HOMEKIT_RELOAD_TIMEOUT = 60.0
GOOGLE_SECURITY_DOMAINS = frozenset({"alarm_control_panel", "camera", "lock"})
GOOGLE_NATIVE_OMISSION_DOMAINS = frozenset({"binary_sensor", "sensor"})
MATTER_NO_NATIVE_DEVICE_DOMAINS = frozenset({"alarm_control_panel", "camera"})
GOOGLE_SECURITY_REQUIRED_TRAITS = {
    "alarm_control_panel": "action.devices.traits.ArmDisarm",
    "camera": "action.devices.traits.CameraStream",
    "lock": "action.devices.traits.LockUnlock",
}
HOMEKIT_FILTER_KEYS = (
    "include_entities",
    "include_domains",
    "include_entity_globs",
    "exclude_entities",
    "exclude_domains",
    "exclude_entity_globs",
)
HOMEKIT_COMPETING_SOURCE_FILTER_KEYS = tuple(
    key for key in HOMEKIT_FILTER_KEYS if key != "include_entities"
)
MATTER_EMPTY_STRING_FILTER_KEYS = (
    "filterByArea",
    "filterByLabel",
    "virtualControlLabel",
    "splitByLabel",
)
MATTER_EMPTY_LIST_FILTER_KEYS = (
    "blackList",
    "entityWhiteList",
    "entityBlackList",
)
MATTER_EMPTY_MAPPING_FILTER_KEYS = ("deviceEntityBlackList",)
ENTITY_ID_PATTERN = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")


def _matter_ws_url(config: SyncConfig) -> str:
    """Build a Matterbridge WebSocket endpoint without weakening TLS.

    Existing installations can keep a plain host/IP plus port.  Advanced
    installations may provide a complete ws/wss/http/https endpoint (including
    a reverse-proxy path); HTTP schemes are converted to their WebSocket
    equivalents and certificate verification remains aiohttp's secure default.
    """
    host = str(config.matter_host).strip()
    password = str(getattr(config, "matter_password", ""))
    if "://" in host:
        parsed = urlsplit(host)
        scheme = parsed.scheme.casefold()
        if scheme not in {"ws", "wss", "http", "https"} or not parsed.hostname:
            raise RuntimeError("Matterbridge endpoint URL is invalid")
        ws_scheme = {"http": "ws", "https": "wss"}.get(scheme, scheme)
        hostname = parsed.hostname
        rendered_host = f"[{hostname}]" if ":" in hostname else hostname
        port = parsed.port
        if port is None:
            port = 443 if ws_scheme == "wss" else 80
        if parsed.username is not None or parsed.password is not None:
            raise RuntimeError("Matterbridge endpoint credentials must not be in the URL")
        query_items = parse_qsl(parsed.query, keep_blank_values=True)
        if any(key.casefold() == "password" for key, _value in query_items):
            raise RuntimeError(
                "Matterbridge endpoint password must use the password field"
            )
        if password:
            query_items.append(("password", password))
        netloc = f"{rendered_host}:{port}"
        path = parsed.path or "/"
        return urlunsplit((ws_scheme, netloc, path, urlencode(query_items), ""))

    if not host:
        raise RuntimeError("Matterbridge host is required")
    rendered_host = host
    if host.startswith("[") and host.endswith("]"):
        rendered_host = host
    elif ":" in host:
        rendered_host = f"[{host}]"
    query = urlencode({"password": password}) if password else ""
    return urlunsplit(
        ("ws", f"{rendered_host}:{int(config.matter_port)}", "/", query, "")
    )


@dataclass(slots=True)
class TargetBackup:
    """Opaque pre-change state used for same-run rollback."""

    platform: TargetPlatform
    payload: Any


@dataclass(frozen=True, slots=True, repr=False)
class MatterRuntimeSnapshot:
    """One privacy-safe Matterbridge management snapshot."""

    settings: Mapping[str, Any]
    plugin: Mapping[str, Any]
    plugin_config: Mapping[str, Any]
    devices: Any
    allowlist: frozenset[str]


@dataclass(frozen=True, slots=True)
class MatterProcessGeneration:
    """Strict Matterbridge process identity used as a restart barrier."""

    startup_at: int
    running_times: int


@dataclass(frozen=True, slots=True)
class MatterManualPairingSnapshot:
    """Secret-free server-node pairing guidance from plugin configuration."""

    entities: frozenset[str]
    controller_pairing_verified: bool = field(default=False, init=False)


class MatterbridgeRuntimeError(RuntimeError):
    """A classified Matterbridge runtime failure without remote error material."""

    def __init__(
        self,
        reason: str,
        expected: frozenset[str],
        *,
        recoverable: bool,
    ) -> None:
        self.reason = reason
        self.expected = expected
        self.recoverable = recoverable
        super().__init__(f"Matterbridge runtime is not ready ({reason})")


class MatterbridgeCommandTimeoutError(RuntimeError):
    """A command was sent but its final remote result is uncertain."""


class MatterbridgePluginRestartUncertainError(RuntimeError):
    """The plugin restart command was sent but its completion is uncertain."""


class MatterbridgeProcessRestartError(RuntimeError):
    """A full Matterbridge restart was attempted but did not converge."""


class HomeKitSourceEntryMissingError(RuntimeError):
    """Raised when a selected HomeKit source Config Entry no longer exists."""


class HomeKitSourceEntryUnavailableError(RuntimeError):
    """Raised when a selected HomeKit source Config Entry is not loaded."""


class HomeKitSourceFilterUnsupportedError(RuntimeError):
    """Raised when a selected HomeKit source cannot be enumerated exactly."""


class EmptyHomeKitSourceError(RuntimeError):
    """Raised when a selected HomeKit source entry exposes no entities."""


class HomeKitRuntimeUnavailableError(RuntimeError):
    """Raised when an exact loaded HomeKit target runtime is not running."""


def _state_value(entry: Any) -> str:
    state = getattr(entry, "state", None)
    return str(getattr(state, "value", state or "")).casefold()


def _config_entry_source(entry: Any) -> str:
    source = getattr(entry, "source", None)
    return str(getattr(source, "value", source or "")).casefold()


def _homekit_runtime_running(entry: Any) -> bool | None:
    """Read HomeKit runtime status when the installed HA exposes it."""
    runtime = getattr(entry, "runtime_data", None)
    homekit = getattr(runtime, "homekit", None)
    status = getattr(homekit, "status", None)
    if status is None:
        return None
    name = str(getattr(status, "name", "")).casefold()
    value = getattr(status, "value", status)
    if name:
        return name == "running"
    if isinstance(value, str):
        return value.casefold() == "running"
    # HA HomeKit currently exposes STATUS_RUNNING as integer 1.
    return value == 1


def _homekit_filter(entry: Any) -> dict[str, Any]:
    """Return the effective HomeKit filter, including legacy fallbacks."""
    for source in (entry.options or {}, entry.data or {}):
        if not isinstance(source, Mapping):
            continue
        if "filter" in source:
            nested = source.get("filter")
            return deepcopy(dict(nested)) if isinstance(nested, Mapping) else {}
        if any(key in source for key in HOMEKIT_FILTER_KEYS):
            return {
                key: deepcopy(source.get(key))
                for key in HOMEKIT_FILTER_KEYS
                if key in source
            }
    return {}


def _homekit_entities(entry: Any) -> frozenset[str]:
    """Read HomeKit's current nested include-entity list."""
    return normalize_entities(_homekit_filter(entry).get("include_entities", []))


def homekit_external_entities(
    hass: HomeAssistant, config: SyncConfig, desired: frozenset[str]
) -> frozenset[str]:
    """Observe existing external exposure without adopting or rewriting it."""
    managed = set(config.homekit_managed_entry_ids)
    external: set[str] = set()
    for entry in hass.config_entries.async_entries("homekit"):
        if entry.entry_id in managed or inactive_entry(entry):
            continue
        selected = desired & _homekit_entities(entry)
        if not selected:
            continue
        if selected & external:
            raise RuntimeError("HomeKit duplicate external exposure detected")
        if _state_value(entry) != "loaded" or _homekit_runtime_running(entry) is not True:
            raise HomeKitRuntimeUnavailableError(
                "An existing external HomeKit exposure is not verifiably running"
            )
        # Check the complete filter, rather than treating an include hint as
        # proof when competing broad/exclude filters are present.
        if not selected <= _strict_homekit_target_entities(entry):
            raise RuntimeError("HomeKit external exposure filter mismatch")
        external.update(selected)
    return frozenset(external)


def _strict_homekit_source_filter(entry: Any) -> dict[str, Any]:
    """Return only an explicit nested HomeKit filter for source evaluation."""
    for source in (
        getattr(entry, "options", {}) or {},
        getattr(entry, "data", {}) or {},
    ):
        if not isinstance(source, Mapping):
            continue
        if "filter" in source:
            nested = source.get("filter")
            if not isinstance(nested, Mapping):
                raise HomeKitSourceFilterUnsupportedError(
                    "A selected HomeKit source entry has a malformed nested filter"
                )
            return deepcopy(dict(nested))
        if any(key in source for key in HOMEKIT_FILTER_KEYS):
            raise HomeKitSourceFilterUnsupportedError(
                "A selected HomeKit source entry uses a legacy top-level filter"
            )
    raise HomeKitSourceFilterUnsupportedError(
        "A selected HomeKit source entry has no explicit nested filter"
    )


def _strict_homekit_source_entities(entity_filter: Mapping[str, Any]) -> frozenset[str]:
    """Reject malformed HomeKit source lists instead of returning a partial set."""
    try:
        return _strict_entity_ids(
            entity_filter.get("include_entities", []),
            context="HomeKit source include_entities",
        )
    except RuntimeError as error:
        raise HomeKitSourceFilterUnsupportedError(str(error)) from error


def _strict_entity_ids(
    values: Any, *, context: str, allow_empty: bool = True
) -> frozenset[str]:
    """Parse an exact entity-ID array without silently dropping bad values."""
    raw_entities = values
    if not isinstance(raw_entities, (list, tuple)):
        raise RuntimeError(f"{context} is not an array")
    cleaned: list[str] = []
    for value in raw_entities:
        if not isinstance(value, str):
            raise RuntimeError(f"{context} contains a non-string entity ID")
        if value != value.strip():
            raise RuntimeError(f"{context} contains surrounding whitespace")
        entity_id = value
        if not ENTITY_ID_PATTERN.fullmatch(entity_id):
            raise RuntimeError(f"{context} contains a malformed entity ID")
        if entity_id in cleaned:
            raise RuntimeError(f"{context} contains duplicate entity IDs")
        cleaned.append(entity_id)
    if not allow_empty and not cleaned:
        raise RuntimeError(f"{context} must not be empty")
    return frozenset(cleaned)


def _require_empty_homekit_competing_filters(
    entity_filter: Mapping[str, Any], *, source: bool
) -> None:
    """Require every competing HomeKit filter to be an explicit empty array."""
    for key in HOMEKIT_COMPETING_SOURCE_FILTER_KEYS:
        if key not in entity_filter:
            continue
        value = entity_filter[key]
        if not isinstance(value, (list, tuple)) or value:
            if source:
                raise HomeKitSourceFilterUnsupportedError(
                    "A selected HomeKit source entry has unsupported filter rules"
                )
            raise RuntimeError("A managed HomeKit entry has competing filter rules")


def _strict_homekit_target_entities(entry: Any) -> frozenset[str]:
    """Read one managed HomeKit entry only when its filter is exactly enumerable."""
    options = getattr(entry, "options", {}) or {}
    if not isinstance(options, Mapping) or "filter" not in options:
        raise RuntimeError(
            "A managed HomeKit entry has no explicit nested options filter"
        )
    nested = options.get("filter")
    if not isinstance(nested, Mapping):
        raise RuntimeError("A managed HomeKit entry has a malformed options filter")
    entity_filter = dict(nested)
    if "include_entities" not in entity_filter:
        raise RuntimeError(
            "A managed HomeKit entry has no explicit include_entities filter"
        )
    _require_empty_homekit_competing_filters(entity_filter, source=False)
    return _strict_entity_ids(
        entity_filter["include_entities"],
        context="HomeKit target include_entities",
        allow_empty=False,
    )


def _homekit_options_with_entities(
    entry: Any, entities: frozenset[str]
) -> dict[str, Any]:
    """Build exact HomeKit options while preserving non-filter customization."""
    options = deepcopy(dict(entry.options or {}))
    if not entities:
        raise RuntimeError(
            "A managed HomeKit entry cannot use an empty include_entities filter"
        )
    entity_filter: dict[str, Any] = {"include_entities": sorted(entities)}
    # Explicit entity mode must not compete with domain or exclusion filters.
    for key in HOMEKIT_COMPETING_SOURCE_FILTER_KEYS:
        entity_filter[key] = []
    options["filter"] = entity_filter
    for key in HOMEKIT_FILTER_KEYS:
        options.pop(key, None)
    return options


def _homekit_mode(entry: Any) -> str:
    for source in (entry.options or {}, entry.data or {}):
        if not isinstance(source, Mapping):
            continue
        value = source.get("homekit_mode", source.get("mode"))
        if isinstance(value, str) and value:
            return value.casefold()
    return "bridge"


def _managed_homekit_entries(hass: HomeAssistant, config: SyncConfig) -> list[Any]:
    requested = tuple(dict.fromkeys(config.homekit_managed_entry_ids))
    if not requested:
        raise RuntimeError("HomeKit managed config entries are not explicitly configured")
    available = {
        entry.entry_id: entry
        for entry in hass.config_entries.async_entries("homekit")
    }
    missing = sorted(set(requested) - set(available))
    if missing:
        raise RuntimeError(f"Managed HomeKit config entries are missing: {len(missing)}")
    explicit_main = _configured_homekit_main_entry_id(config)
    if explicit_main and explicit_main not in requested:
        raise RuntimeError(
            "The explicit HomeKit main Bridge is not a managed target entry"
        )
    return [available[entry_id] for entry_id in requested]


def _configured_homekit_main_entry_id(config: SyncConfig) -> str:
    """Return one strict durable main ID, or empty for legacy inference."""
    value = getattr(config, "homekit_main_entry_id", "")
    if not isinstance(value, str) or value != value.strip():
        raise RuntimeError("The HomeKit main Bridge entry ID is malformed")
    return value


def _homekit_source_entities(
    hass: HomeAssistant,
    requested_entry_ids: tuple[str, ...],
    *,
    require_loaded: bool,
) -> frozenset[str]:
    """Read exact HomeKit source filters with optional runtime readiness."""
    requested = tuple(dict.fromkeys(requested_entry_ids))
    if not requested:
        raise HomeKitSourceEntryMissingError(
            "HomeKit source Config Entries are not explicitly configured"
        )
    available = {
        entry.entry_id: entry
        for entry in hass.config_entries.async_entries("homekit")
    }
    missing = sorted(set(requested) - set(available))
    if missing:
        raise HomeKitSourceEntryMissingError(
            f"Selected HomeKit source Config Entries are missing: {len(missing)}"
        )

    entities: set[str] = set()
    for entry_id in requested:
        entry = available[entry_id]
        if getattr(entry, "disabled_by", None) is not None:
            raise HomeKitSourceEntryUnavailableError(
                "A selected HomeKit source Config Entry is disabled"
            )
        if require_loaded and _state_value(entry) != "loaded":
            raise HomeKitSourceEntryUnavailableError(
                "A selected HomeKit source Config Entry is not loaded"
            )
        entity_filter = _strict_homekit_source_filter(entry)
        _require_empty_homekit_competing_filters(entity_filter, source=True)
        selected_entities = _strict_homekit_source_entities(entity_filter)
        if not selected_entities:
            raise EmptyHomeKitSourceError(
                "A selected HomeKit source entry contains no entities"
            )
        entities.update(selected_entities)
    if not entities:
        raise EmptyHomeKitSourceError("Selected HomeKit source entries are empty")
    return frozenset(entities)


async def async_validate_homekit_source_entries(
    hass: HomeAssistant, requested_entry_ids: tuple[str, ...]
) -> frozenset[str]:
    """Validate permanent HomeKit source structure without requiring runtime."""
    return _homekit_source_entities(
        hass, requested_entry_ids, require_loaded=False
    )


async def async_read_homekit_source_entries(
    hass: HomeAssistant, requested_entry_ids: tuple[str, ...]
) -> frozenset[str]:
    """Read explicitly selected loaded HomeKit entries as an exact source."""
    return _homekit_source_entities(
        hass, requested_entry_ids, require_loaded=True
    )


def _homekit_layout(
    entries: list[Any], main_entry_id: str = ""
) -> tuple[Any, list[Any]]:
    """Identify the durable main Bridge and preserve every managed side entry."""
    by_id: dict[str, Any] = {}
    for entry in entries:
        entry_id = getattr(entry, "entry_id", None)
        if not isinstance(entry_id, str) or not entry_id:
            raise RuntimeError("A managed HomeKit entry has no valid entry ID")
        if entry_id in by_id:
            raise RuntimeError("Managed HomeKit entry IDs are not unique")
        by_id[entry_id] = entry

    if main_entry_id:
        main = by_id.get(main_entry_id)
        if main is None:
            raise RuntimeError(
                "The explicit HomeKit main Bridge is not present in the managed layout"
            )
        if _homekit_mode(main) == "accessory":
            raise RuntimeError(
                "The explicit HomeKit main Bridge is configured as an Accessory"
            )
    else:
        # Legacy entries may temporarily omit the durable ID. Retain the old
        # unique inference only when mode and multi-entity evidence do not
        # conflict; ambiguity must be surfaced instead of silently retargeting.
        mode_bridges = [
            entry for entry in entries if _homekit_mode(entry) != "accessory"
        ]
        if len(mode_bridges) == 1:
            main = mode_bridges[0]
        else:
            multi_entity = [
                entry
                for entry in mode_bridges
                if len(_strict_homekit_target_entities(entry)) > 1
            ]
            if len(multi_entity) != 1:
                raise RuntimeError(
                    "Managed HomeKit entries do not identify exactly one main Bridge"
                )
            main = multi_entity[0]
    dedicated = [entry for entry in entries if entry is not main]
    if any(len(_homekit_entities(entry)) > 1 for entry in dedicated):
        raise RuntimeError("A managed HomeKit side entry exposes more than one entity")
    return main, dedicated


def _homekit_layout_for_config(
    entries: list[Any], config: SyncConfig
) -> tuple[Any, list[Any]]:
    """Resolve one layout using the durable ID and reject source overlap."""
    explicit_main = _configured_homekit_main_entry_id(config)
    main, dedicated = _homekit_layout(entries, explicit_main)
    source_ids = set(getattr(config, "homekit_source_entry_ids", ()))
    if getattr(main, "entry_id", None) in source_ids:
        raise RuntimeError("The HomeKit main Bridge cannot also be a source entry")
    return main, dedicated


def homekit_managed_main_entry_id(
    hass: HomeAssistant, config: SyncConfig
) -> str:
    """Return the exactly identified writable main HomeKit Bridge entry ID."""
    main, _dedicated = _homekit_layout_for_config(
        _managed_homekit_entries(hass, config), config
    )
    entry_id = getattr(main, "entry_id", None)
    if not isinstance(entry_id, str) or not entry_id:
        raise RuntimeError("The managed HomeKit main Bridge has no entry ID")
    return entry_id


def validate_target_configuration(
    hass: HomeAssistant, config: SyncConfig, platform: TargetPlatform
) -> None:
    """Validate permanent local target structure without runtime convergence."""
    if platform is TargetPlatform.HOMEKIT:
        entries = _managed_homekit_entries(hass, config)
        for entry in entries:
            if getattr(entry, "disabled_by", None) is not None:
                raise RuntimeError("A managed HomeKit config entry is disabled")
            _strict_homekit_target_entities(entry)
        main, dedicated = _homekit_layout_for_config(entries, config)
        if _config_entry_source(main) == "import":
            raise RuntimeError(
                "The writable HomeKit main Bridge cannot be YAML/import-managed"
            )
        for entry in dedicated:
            if (
                _config_entry_source(entry) == "import"
                and len(_strict_homekit_target_entities(entry)) != 1
            ):
                raise RuntimeError(
                    "A YAML/import HomeKit target must be a fixed single-entity side entry"
                )
    elif platform is TargetPlatform.MATTER:
        _matter_ws_url(config)


def _google_context(hass: HomeAssistant) -> tuple[Any, Any, dict[str, Any]]:
    entries = hass.config_entries.async_entries("google_assistant")
    if len(entries) != 1:
        raise RuntimeError("Exactly one Google Assistant config entry is required")
    entry = entries[0]
    if _state_value(entry) and _state_value(entry) != "loaded":
        raise RuntimeError("Google Assistant config entry is not loaded")
    runtime = getattr(entry, "runtime_data", None)
    runtime_config = getattr(runtime, "_config", None)
    if not isinstance(runtime_config, Mapping):
        raise RuntimeError("Google Assistant runtime configuration is unavailable")
    if runtime_config.get("expose_by_default") is not False:
        raise RuntimeError("Google Assistant expose_by_default must be false for exact sync")
    entity_config = getattr(runtime, "entity_config", None)
    if not isinstance(entity_config, dict):
        raise RuntimeError("Google Assistant runtime entity_config is not mutable")
    return entry, runtime, entity_config


def _google_native_config(hass: HomeAssistant) -> Any:
    """Return HA's native Google config with explicit capability checks."""
    _, runtime, _ = _google_context(hass)
    if not callable(getattr(runtime, "async_get_agent_users", None)):
        raise RuntimeError("Google Assistant native runtime configuration is unavailable")
    return runtime


async def _google_native_snapshot(
    hass: HomeAssistant, expected: frozenset[str]
) -> dict[str, Any]:
    """Verify HA maps protected device categories to native Google types.

    This intentionally avoids generating a complete SYNC response during
    startup and periodic health scans because that enumerates every HA state
    once per linked Google user. The complete native serializer is exercised
    only around an actual request-sync mutation.
    """
    native = _google_native_config(hass)
    get_users = getattr(native, "async_get_agent_users", None)
    if not callable(get_users):
        raise RuntimeError("Google Assistant linked-user state is unreadable")
    agent_users_result = get_users()
    if inspect.isawaitable(agent_users_result):
        agent_users_result = await agent_users_result
    agent_users = tuple(agent_users_result)
    if not agent_users:
        raise RuntimeError("Google Assistant has no linked Google Home user")

    try:
        from homeassistant.components.google_assistant.const import (
            DOMAIN_TO_GOOGLE_TYPES,
        )
    except (ImportError, AttributeError) as error:
        raise RuntimeError("Google Assistant native type mapping is unavailable") from error

    native_supported, native_unsupported = _google_native_support_partition(
        hass, native, expected
    )
    native_security = frozenset(
        entity_id
        for entity_id in expected
        if entity_id.split(".", 1)[0] in GOOGLE_SECURITY_DOMAINS
    )
    security_types = {
        entity_id: str(DOMAIN_TO_GOOGLE_TYPES.get(entity_id.split(".", 1)[0], ""))
        for entity_id in sorted(native_security)
    }
    invalid_types = {
        entity_id: device_type
        for entity_id, device_type in security_types.items()
        if not device_type
    }
    if invalid_types:
        raise RuntimeError("Google native security-device type is missing")
    return {
        "linked_users": len(agent_users),
        "native_domain_devices": sum(
            entity_id.split(".", 1)[0] in DOMAIN_TO_GOOGLE_TYPES
            for entity_id in expected
        ),
        "configured_but_not_native_domain": sum(
            entity_id.split(".", 1)[0] not in DOMAIN_TO_GOOGLE_TYPES
            for entity_id in expected
        ),
        "configured_sync_devices": len(expected),
        "native_supported_devices": len(native_supported),
        "native_unsupported_devices": len(native_unsupported),
        "native_security_devices": len(native_security),
        "native_security_types": security_types,
        "deferred_missing_state_devices": len(
            google_deferred_state_entities(hass, expected)
        ),
    }


def _google_native_support_sets(
    hass: HomeAssistant, native: Any, expected: frozenset[str]
) -> tuple[frozenset[str], frozenset[str]]:
    """Classify entities with HA's own native Google trait logic.

    An entity is considered unsupported only when its State exists and the
    installed Home Assistant Google integration independently reports that it
    has no native traits.  This prevents an arbitrary omission from the SYNC
    serializer from being mistaken for a platform compatibility limitation.
    Missing observation States are deferred separately, retaining their
    configuration without blocking healthy devices on every platform.
    """
    try:
        from homeassistant.components.google_assistant.helpers import GoogleEntity
    except (ImportError, AttributeError) as error:
        raise RuntimeError(
            "Google Assistant native support classifier is unavailable"
        ) from error

    supported: set[str] = set()
    unsupported: set[str] = set()
    missing_states: set[str] = set()
    deferred = google_deferred_state_entities(hass, expected)
    for entity_id in sorted(expected):
        if entity_id in deferred:
            continue
        state = hass.states.get(entity_id)
        if state is None:
            missing_states.add(entity_id)
            continue
        try:
            is_supported = bool(GoogleEntity(hass, native, state).is_supported())
        except Exception as error:
            raise RuntimeError(
                "Google Assistant native support could not be classified"
            ) from error
        if is_supported:
            supported.add(entity_id)
        else:
            unsupported.add(entity_id)

    if missing_states:
        raise RuntimeError(
            "Google native configured-device state missing "
            f"(count={len(missing_states)})"
        )
    return frozenset(supported), frozenset(unsupported)


def google_deferred_state_entities(
    hass: HomeAssistant, expected: frozenset[str]
) -> frozenset[str]:
    """Retain observations without State and incomplete restored thermostats.

    HA's TemperatureSettingTrait cannot serialize a restored, unavailable
    thermostat without temperature_unit. Keep its YAML, retry on recovery
    and require the exact remaining set for every user. Controls without a
    State and any unexpected serializer omissions still fail closed.
    """
    pending = set()
    for entity_id in expected:
        domain = entity_id.split(".", 1)[0]
        if domain in GOOGLE_NATIVE_OMISSION_DOMAINS:
            if hass.states.get(entity_id) is None:
                pending.add(entity_id)
        elif domain == "climate":
            state = hass.states.get(entity_id)
            if (
                state is not None
                and state.state == "unavailable"
                and state.attributes.get("restored") is True
                and "temperature_unit" not in state.attributes
            ):
                pending.add(entity_id)
    return frozenset(pending)


def google_native_unrepresentable_entities(
    hass: HomeAssistant, expected: frozenset[str]
) -> frozenset[str]:
    """Return selected entities that Google cannot expose as native devices.

    Sensors and binary sensors without a Google trait are accepted as explicit
    configured omissions because Home Assistant itself omits them from SYNC.
    A controllable or security entity is different: silently retaining it in
    YAML would claim an exposure that Google can never create.  The manager
    removes only those entities from the effective Google plan and reports an
    owner-visible platform limitation instead of failing every target.
    """
    native = _google_native_config(hass)
    _supported, unsupported = _google_native_support_sets(hass, native, expected)
    return frozenset(
        entity_id
        for entity_id in unsupported
        if entity_id.split(".", 1)[0] not in GOOGLE_NATIVE_OMISSION_DOMAINS
    )


def matter_native_unrepresentable_entities(
    expected: frozenset[str],
) -> frozenset[str]:
    """Return selections for which Matter has no equivalent device type.

    Matterbridge uses a Home Assistant allowlist at device/entity discovery
    time, so the selection is retained: another supported endpoint belonging
    to the same device may still be created.  These entities are nevertheless
    reported as controller limitations and are never claimed as native Matter
    cameras or alarm panels.
    """
    return frozenset(
        entity_id
        for entity_id in expected
        if entity_id.split(".", 1)[0] in MATTER_NO_NATIVE_DEVICE_DOMAINS
    )


def _google_native_support_partition(
    hass: HomeAssistant, native: Any, expected: frozenset[str]
) -> tuple[frozenset[str], frozenset[str]]:
    """Require every non-observation entity to have native Google support."""
    supported, unsupported = _google_native_support_sets(hass, native, expected)
    unsupported_security = frozenset(
        entity_id
        for entity_id in unsupported
        if entity_id.split(".", 1)[0] in GOOGLE_SECURITY_DOMAINS
    )
    if unsupported_security:
        raise RuntimeError(
            "Google native security-device support is missing "
            f"(count={len(unsupported_security)})"
        )
    unsupported_non_observation = frozenset(
        entity_id
        for entity_id in unsupported
        if entity_id.split(".", 1)[0] not in GOOGLE_NATIVE_OMISSION_DOMAINS
    )
    if unsupported_non_observation:
        raise RuntimeError(
            "Google native controllable-device support is missing "
            f"(count={len(unsupported_non_observation)})"
        )
    return frozenset(supported), frozenset(unsupported)


async def _google_native_sync_payload_snapshot(
    hass: HomeAssistant, expected: frozenset[str]
) -> dict[str, Any]:
    """Require each linked user to get HA's exact native-supported SYNC set."""
    native = _google_native_config(hass)
    get_users = getattr(native, "async_get_agent_users", None)
    if not callable(get_users):
        raise RuntimeError("Google Assistant linked-user state is unreadable")
    agent_users_result = get_users()
    if inspect.isawaitable(agent_users_result):
        agent_users_result = await agent_users_result
    agent_users = tuple(agent_users_result)
    if not agent_users:
        raise RuntimeError("Google Assistant has no linked Google Home user")

    try:
        from homeassistant.components.google_assistant.smart_home import (
            async_devices_sync_response,
        )
        from homeassistant.components.google_assistant.const import (
            DOMAIN_TO_GOOGLE_TYPES,
        )
    except (ImportError, AttributeError) as error:
        raise RuntimeError(
            "Google Assistant native SYNC serializer is unavailable"
        ) from error

    native_supported, native_unsupported = _google_native_support_partition(
        hass, native, expected
    )
    native_security = frozenset(
        entity_id
        for entity_id in native_supported
        if entity_id.split(".", 1)[0] in GOOGLE_SECURITY_DOMAINS
    )

    try:
        async with asyncio.timeout(GOOGLE_SYNC_TIMEOUT):
            for agent_user_id in agent_users:
                try:
                    devices = await async_devices_sync_response(
                        hass, native, agent_user_id
                    )
                except Exception as error:
                    raise RuntimeError(
                        "Google Assistant native SYNC payload could not be generated"
                    ) from error
                if not isinstance(devices, list):
                    raise RuntimeError(
                        "Google Assistant native SYNC payload is malformed"
                    )

                device_ids: list[str] = []
                for device in devices:
                    if not isinstance(device, Mapping):
                        raise RuntimeError(
                            "Google Assistant native SYNC device is malformed"
                        )
                    device_id = device.get("id")
                    if not isinstance(device_id, str) or not device_id:
                        raise RuntimeError(
                            "Google Assistant native SYNC device id is malformed"
                        )
                    device_ids.append(device_id)

                native_ids = frozenset(device_ids)
                if len(native_ids) != len(device_ids):
                    raise RuntimeError(
                        "Google Assistant native SYNC payload contains duplicate "
                        "device ids"
                    )
                missing = native_supported - native_ids
                extra = native_ids - native_supported
                if missing or extra:
                    raise RuntimeError(
                        "Google Assistant native SYNC payload exact-set mismatch "
                        f"(missing={len(missing)}, extra={len(extra)})"
                    )

                devices_by_id = {
                    str(device["id"]): device for device in devices
                }
                for entity_id in native_security:
                    device = devices_by_id[entity_id]
                    domain = entity_id.split(".", 1)[0]
                    expected_type = DOMAIN_TO_GOOGLE_TYPES.get(domain)
                    required_trait = GOOGLE_SECURITY_REQUIRED_TRAITS[domain]
                    traits = device.get("traits")
                    if (
                        not isinstance(expected_type, str)
                        or not expected_type
                        or device.get("type") != expected_type
                        or not isinstance(traits, list)
                        or not traits
                        or any(
                            not isinstance(trait, str) or not trait
                            for trait in traits
                        )
                        or required_trait not in traits
                    ):
                        raise RuntimeError(
                            "Google Assistant native security-device payload is malformed"
                        )
    except TimeoutError as error:
        raise RuntimeError("Google Assistant native SYNC payload timed out") from error

    return {
        "linked_users": len(agent_users),
        "configured_sync_devices": len(expected),
        "native_sync_devices": len(native_supported),
        "native_unsupported_devices": len(native_unsupported),
        "native_security_devices": len(native_security),
        "native_supported_payload_exact": True,
        "native_sync_payload_match": True,
        "deferred_missing_state_devices": len(
            google_deferred_state_entities(hass, expected)
        ),
    }


async def _load_google_yaml(
    hass: HomeAssistant, config: SyncConfig
) -> tuple[Path, dict[str, Any]]:
    path = Path(hass.config.path(config.google_config_path))
    if not path.exists():
        return path, {}
    loaded = await hass.async_add_executor_job(yaml_util.load_yaml, str(path))
    if loaded is None:
        return path, {}
    if not isinstance(loaded, Mapping):
        raise RuntimeError("Google Assistant entity config YAML is not a mapping")
    return path, deepcopy(dict(loaded))


async def async_google_room_updates(
    hass: HomeAssistant,
    config: SyncConfig,
    desired: frozenset[str],
    rooms: Mapping[str, str],
) -> tuple[str, ...]:
    """Return entities whose supported Google room differs from the source."""
    _, current = await _load_google_yaml(hass, config)
    return _google_room_updates_for_config(current, desired, rooms)


def _google_room_updates_for_config(
    current: Mapping[str, Any],
    desired: frozenset[str],
    rooms: Mapping[str, str],
) -> tuple[str, ...]:
    """Compare the HA Google Assistant entity_config ``room`` field."""
    return tuple(
        entity_id
        for entity_id in sorted(desired & rooms.keys())
        if not isinstance(current.get(entity_id), Mapping)
        or current[entity_id].get("room") != rooms[entity_id]
    )


def _build_google_config(
    current: Mapping[str, Any],
    desired: frozenset[str],
    rooms: Mapping[str, str],
) -> dict[str, dict[str, Any]]:
    """Build an exact Google entity_config using HA-supported keys only."""
    updated = {
        entity_id: deepcopy(dict(current.get(entity_id, {})))
        if isinstance(current.get(entity_id), Mapping)
        else {}
        for entity_id in sorted(desired)
    }
    for entity_id, value in updated.items():
        value.pop("room_hint", None)
        value["expose"] = True
        if entity_id in rooms and rooms[entity_id]:
            value["room"] = rooms[entity_id]
    return updated


async def _matter_request(
    config: SyncConfig, command: str, payload: Mapping[str, Any] | None = None
) -> Any:
    """Call the local Matterbridge websocket API without logging credentials."""
    import aiohttp

    url = _matter_ws_url(config)
    timeout = (
        MATTER_PLUGIN_RESTART_TIMEOUT
        if command == "restartplugin"
        else MATTER_REQUEST_TIMEOUT
    )
    request_id = secrets.randbelow(9_990_000) + 10_000
    request = {
        "id": request_id,
        "sender": "PlatformSync",
        "method": f"/api/{command}",
        "src": "Frontend",
        "dst": "Matterbridge",
        "params": dict(payload or {}),
    }
    try:
        async with asyncio.timeout(timeout):
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(url, heartbeat=20) as ws:
                    await ws.send_json(request)
                    while True:
                        message = await ws.receive()
                        if message.type is not aiohttp.WSMsgType.TEXT:
                            raise RuntimeError(
                                f"Matterbridge {command} returned no JSON response"
                            )
                        response = json.loads(message.data)
                        if response.get("id") != request_id:
                            continue
                        if response.get("error") or not response.get("success"):
                            raise RuntimeError(f"Matterbridge {command} failed")
                        return response.get("response")
    except TimeoutError as error:
        raise MatterbridgeCommandTimeoutError(
            f"Matterbridge {command} timed out"
        ) from error
    except RuntimeError:
        raise
    except Exception:
        raise RuntimeError(
            f"Matterbridge {command} connection failed"
        ) from None


async def _matter_fire_and_forget(
    config: SyncConfig, command: str, payload: Mapping[str, Any] | None = None
) -> None:
    """Send a command whose successful execution closes the management socket."""
    import aiohttp

    url = _matter_ws_url(config)
    request = {
        "id": secrets.randbelow(9_990_000) + 10_000,
        "sender": "PlatformSync",
        "method": f"/api/{command}",
        "src": "Frontend",
        "dst": "Matterbridge",
        "params": dict(payload or {}),
    }
    sent = False
    try:
        async with asyncio.timeout(MATTER_REQUEST_TIMEOUT):
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(url, heartbeat=20) as ws:
                    # Once a complete websocket connection exists, treat the
                    # send as uncertain if the restarting server closes during
                    # the write. Retrying could execute the restart twice.
                    sent = True
                    await ws.send_json(request)
                    # Closing immediately can discard the restart frame.
                    # Keep the socket alive until the server closes, replies
                    # or reaches the bounded timeout. Never resend. Only the
                    # generation and endpoint checks below can prove success.
                    while True:
                        message = await ws.receive()
                        if message.type is not aiohttp.WSMsgType.TEXT:
                            break
                        response = json.loads(message.data)
                        if isinstance(response, Mapping) and response.get("id") == request["id"]:
                            break
    except TimeoutError as error:
        # A process restart normally closes the management socket. Once a send
        # has been attempted on an established websocket, its outcome is
        # uncertain and it must never be sent a second time. The caller proves
        # execution using the process-generation and runtime readback barrier.
        if sent:
            return
        raise RuntimeError(
            f"Matterbridge {command} command could not be sent"
        ) from error
    except Exception:
        if sent:
            return
        raise RuntimeError(
            f"Matterbridge {command} command could not be sent"
        ) from None


async def _matter_create_backup_ready(config: SyncConfig) -> None:
    """Wait for both the backup request acknowledgement and archive completion."""
    import aiohttp

    url = _matter_ws_url(config)
    request_id = secrets.randbelow(9_990_000) + 10_000
    request = {
        "id": request_id,
        "sender": "PlatformSync",
        "method": "/api/create-backup",
        "src": "Frontend",
        "dst": "Matterbridge",
        "params": {},
    }
    acknowledged = False
    archive_ready = False
    try:
        async with asyncio.timeout(MATTER_BACKUP_TIMEOUT):
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(url, heartbeat=20) as ws:
                    await ws.send_json(request)
                    while not (acknowledged and archive_ready):
                        message = await ws.receive()
                        if message.type is not aiohttp.WSMsgType.TEXT:
                            raise RuntimeError(
                                "Matterbridge backup returned no JSON response"
                            )
                        response = json.loads(message.data)
                        if response.get("id") == request_id:
                            if response.get("error") or not response.get("success"):
                                raise RuntimeError(
                                    "Matterbridge backup request failed"
                                )
                            acknowledged = True
                            continue
                        archive = response.get("response")
                        if (
                            response.get("id") == 0
                            and response.get("method") == "archive"
                            and response.get("success") is True
                            and isinstance(archive, Mapping)
                            and archive.get("command") == "zip"
                            and isinstance(archive.get("archivePath"), str)
                            and archive["archivePath"].endswith(
                                "matterbridge.backup.zip"
                            )
                        ):
                            archive_ready = True
    except TimeoutError as error:
        raise RuntimeError(
            "Matterbridge backup did not complete before the safety deadline"
        ) from error
    except Exception:
        raise RuntimeError("Matterbridge backup completion is unverified") from None


def _find_matter_plugin(value: Any) -> Mapping[str, Any]:
    candidates = (
        value
        if isinstance(value, list)
        else value.get("plugins", [])
        if isinstance(value, Mapping)
        else []
    )
    for plugin in candidates:
        if isinstance(plugin, Mapping) and str(plugin.get("name", "")) == MATTER_PLUGIN:
            return plugin
    raise RuntimeError("Matterbridge Home Assistant plugin not found")


def _matter_plugin_config(plugin: Mapping[str, Any]) -> dict[str, Any]:
    value = plugin.get("configJson", plugin.get("config", plugin))
    if not isinstance(value, Mapping):
        raise RuntimeError("Matterbridge Home Assistant plugin config is unavailable")
    return deepcopy(dict(value))


def _strict_matter_allowlist(plugin_config: Mapping[str, Any]) -> frozenset[str]:
    """Read Matterbridge's allowlist without hiding malformed or duplicate rows."""
    if "whiteList" not in plugin_config:
        raise RuntimeError("Matterbridge exact whiteList is missing")
    return _strict_entity_ids(
        plugin_config["whiteList"],
        context="Matterbridge whiteList",
        allow_empty=False,
    )


def _require_empty_matter_filters(plugin_config: Mapping[str, Any]) -> None:
    """Keep exact entity selection; splits may only reference that allowlist."""
    split = _strict_entity_ids(
        plugin_config.get("splitEntities", []),
        context="Matterbridge splitEntities",
        allow_empty=True,
    )
    if not split <= _strict_matter_allowlist(plugin_config):
        raise RuntimeError("Matterbridge splitEntities exceeds the exact allowlist")
    for key in MATTER_EMPTY_STRING_FILTER_KEYS:
        if key in plugin_config and plugin_config[key] != "":
            raise RuntimeError("Matterbridge has a competing string filter")
    for key in MATTER_EMPTY_LIST_FILTER_KEYS:
        if key in plugin_config and (
            not isinstance(plugin_config[key], (list, tuple)) or plugin_config[key]
        ):
            raise RuntimeError("Matterbridge has a competing list filter")
    for key in MATTER_EMPTY_MAPPING_FILTER_KEYS:
        if key in plugin_config and (
            not isinstance(plugin_config[key], Mapping) or plugin_config[key]
        ):
            raise RuntimeError("Matterbridge has a competing mapping filter")


def matter_device_bound_entities(
    hass: HomeAssistant, desired: frozenset[str]
) -> frozenset[str]:
    """Select registered device entities as independent Matter endpoints.

    matterbridge-hass validates device IDs before their children. An entity-only
    whiteList cannot pass that device gate; splitEntities passes the same exact
    entity IDs through the plugin's separate entity scanner instead.
    """
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    lookup = getattr(registry, "async_get", None) or registry.entities.get
    return frozenset(
        entity_id for entity_id in desired
        if (entry := lookup(entity_id)) is not None
        and entry.device_id
        and not entry.disabled_by
    )


def _matter_split_blocked(
    hass: HomeAssistant, snapshot: MatterRuntimeSnapshot, entity_id: str, entry: Any
) -> bool:
    """Avoid restarting 1.6.1 for an incompatible, still missing split node."""
    config = snapshot.plugin_config
    if not _matter_requires_process_restart(snapshot.plugin) or entity_id not in config.get(
        "splitEntities", ()
    ):
        return False
    state = getattr(hass, "states", {}).get(entity_id)
    if state is None or state.attributes.get("restored"):
        return False
    attrs = state.attributes
    if entity_id.startswith("binary_sensor.") and attrs.get("device_class") == "problem":
        return True
    strategy = config.get("splitNameStrategy")
    if strategy not in {"Friendly name", "Entity name"}:
        return False
    names = (getattr(entry, "name", None), getattr(entry, "original_name", None))
    friendly = attrs.get("friendly_name")
    choices = (friendly, *names) if strategy == "Friendly name" else (*names, friendly)
    name = next((value for value in choices if value is not None), None)
    if not isinstance(name, str) or not name:
        return False
    suffix = config.get("namePostfix")
    if isinstance(suffix, str) and 0 < len(suffix.encode("utf-16-le")) <= 6:
        name += " " + suffix
    # The plugin slices 32 JavaScript code units before validating the byte limit.
    label = name.encode("utf-16-le")[:64].decode("utf-16-le", errors="replace")
    return len(label.encode("utf-8")) > 32


def _matter_endpoint_audit(
    hass: HomeAssistant, snapshot: MatterRuntimeSnapshot, expected: frozenset[str]
) -> dict[str, Any]:
    """Match selected entity registry IDs to reported endpoints, never by name."""
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    lookup = getattr(registry, "async_get", None) or registry.entities.get
    postfix = snapshot.plugin_config.get("postfix", "")
    if not isinstance(postfix, str) or len(postfix) > 3:
        postfix = ""
    reported = [row.get("serialNumber", row.get("serial")) for row in snapshot.devices]
    serials = set(reported)
    matched: set[str] = set()
    known: set[str] = set()
    for entity_id in sorted(expected):
        uid = getattr(lookup(entity_id), "id", None)
        if not isinstance(uid, str) or not uid:
            continue
        serial = uid[:32 - len(postfix)] + postfix
        if serial in known or reported.count(serial) > 1:
            raise RuntimeError("Matterbridge endpoint identity is ambiguous")
        known.add(serial)
        if serial in serials:
            matched.add(entity_id)
    blocked = sorted(
        entity_id for entity_id in expected - matched
        if _matter_split_blocked(hass, snapshot, entity_id, lookup(entity_id))
    )
    return {
        "rediscovery_blocked_entities": blocked,
        "rediscovery_blocked_count": len(blocked),
        "matched_entity_endpoints": len(matched),
        "unmatched_endpoints": len(serials - known),
        "pending_endpoint_count": len(expected - matched),
        "pending_endpoint_entities": sorted(expected - matched),
    }


def _supports_matter_splits(plugin: Mapping[str, Any]) -> bool:
    """1.7 removed splitEntities. Do not loop through ineffective restarts."""
    version = re.match(r"^v?(\d+)\.(\d+)", str(plugin.get("version", "")))
    if version:
        return (int(version[1]), int(version[2])) < (1, 7)
    return "splitEntities" in _matter_plugin_config(plugin)


def _matter_requires_process_restart(plugin: Mapping[str, Any]) -> bool:
    """Avoid in-process reloads that leave the 1.6.1 listener bound."""
    return str(plugin.get("version", "")).removeprefix("v") == "1.6.1"


def _matter_runtime_ready(
    settings: Mapping[str, Any], plugin: Mapping[str, Any]
) -> bool:
    """Return whether Matterbridge and its HA plugin have fully converged."""
    information = settings.get("matterbridgeInformation", settings)
    if not isinstance(information, Mapping):
        return False
    return bool(
        str(information.get("bridgeStatus", "")).casefold() == "started"
        and plugin.get("enabled") is True
        and plugin.get("loaded") is True
        and plugin.get("started") is True
        and not plugin.get("error")
        and not plugin.get("restartRequired")
        and not information.get("restartRequired")
        and not information.get("fixedRestartRequired")
    )


def _matter_loaded_device_count(
    plugin: Mapping[str, Any], devices: Any, expected: frozenset[str]
) -> int | None:
    """Return the exact loaded plugin-device count, or None when unverified."""
    registered = plugin.get("registeredDevices")
    if isinstance(registered, bool) or not isinstance(registered, int) or registered < 0:
        return None
    if not isinstance(devices, list) or any(
        not isinstance(device, Mapping) for device in devices
    ):
        return None
    legacy = ("pluginName", "endpoint", "serial")
    current = ("plugin", "number", "serialNumber")
    identities: set[tuple[Any, Any, Any]] = set()
    for device in devices:
        # 3.11.7 serializes endpoints using Matter model field names.
        # Accept only one complete shape, never a mixed identity.
        modern = any(key in device for key in current)
        if modern and any(key in device for key in legacy):
            return None
        fields = current if modern else legacy
        owner, endpoint, serial = (device.get(key) for key in fields)
        if owner != MATTER_PLUGIN:
            return None
        unique_id = device.get("uniqueId")
        if (
            isinstance(endpoint, bool)
            or not isinstance(endpoint, int)
            or endpoint < 0
            or not isinstance(unique_id, str)
            or not unique_id
            or not isinstance(serial, str)
            or not serial
        ):
            return None
        identity = (endpoint, unique_id, serial)
        if identity in identities:
            return None
        identities.add(identity)
    if len(devices) != registered:
        return None
    if expected and registered == 0:
        return None
    return registered


def _matter_information(settings: Mapping[str, Any]) -> Mapping[str, Any] | None:
    information = settings.get("matterbridgeInformation", settings)
    return information if isinstance(information, Mapping) else None


def _matter_process_generation(
    settings: Mapping[str, Any],
) -> MatterProcessGeneration:
    """Read a strict process generation from Matterbridge settings."""
    information = _matter_information(settings)
    if information is None:
        raise RuntimeError("Matterbridge process generation is unavailable")
    startup_at = information.get("startupAt")
    running_times = information.get("runningTimes")
    if (
        isinstance(startup_at, bool)
        or not isinstance(startup_at, int)
        or startup_at <= 0
        or isinstance(running_times, bool)
        or not isinstance(running_times, int)
        or running_times <= 0
    ):
        raise RuntimeError("Matterbridge process generation is unavailable")
    return MatterProcessGeneration(
        startup_at=startup_at,
        running_times=running_times,
    )


def _matter_process_generation_advanced(
    current: MatterProcessGeneration, previous: MatterProcessGeneration
) -> bool:
    """Require both official generation signals to prove a new process."""
    return (
        current.startup_at != previous.startup_at
        and current.running_times > previous.running_times
    )


def _matter_token_configured(plugin_config: Mapping[str, Any]) -> bool:
    token = plugin_config.get("token")
    return isinstance(token, str) and bool(token.strip())


def _matter_runtime_issue(
    snapshot: MatterRuntimeSnapshot, expected: frozenset[str]
) -> str | None:
    """Return a stable, non-sensitive runtime reason code."""
    information = _matter_information(snapshot.settings)
    if information is None:
        return "bridge_state_unverified"
    if str(information.get("bridgeStatus", "")).casefold() != "started":
        return "bridge_not_started"
    if snapshot.plugin.get("enabled") is not True:
        return "plugin_disabled"
    if not _matter_token_configured(snapshot.plugin_config):
        return "token_missing"
    if not expected or snapshot.allowlist != expected:
        return "allowlist_mismatch"
    if snapshot.plugin.get("error"):
        return "plugin_error"
    if (
        snapshot.plugin.get("restartRequired")
        or information.get("restartRequired")
        or information.get("fixedRestartRequired")
    ):
        return "restart_required"
    if (
        snapshot.plugin.get("loaded") is not True
        or snapshot.plugin.get("started") is not True
    ):
        return "plugin_not_started"
    loaded_devices = _matter_loaded_device_count(
        snapshot.plugin, snapshot.devices, expected
    )
    if loaded_devices is not None:
        return None
    registered = snapshot.plugin.get("registeredDevices")
    if (
        expected
        and registered == 0
        and isinstance(snapshot.devices, list)
        and not snapshot.devices
    ):
        return "devices_zero"
    return "device_state_unverified"


def _matter_recovery_eligible(
    snapshot: MatterRuntimeSnapshot, expected: frozenset[str]
) -> bool:
    """Allow process recovery only for a narrow, fully verified failure set."""
    information = _matter_information(snapshot.settings)
    if (
        not expected
        or information is None
        or str(information.get("bridgeStatus", "")).casefold() != "started"
        or snapshot.plugin.get("name") != MATTER_PLUGIN
        or snapshot.plugin.get("enabled") is not True
        or not _matter_token_configured(snapshot.plugin_config)
    ):
        return False
    try:
        configured = _strict_matter_allowlist(snapshot.plugin_config)
        _require_empty_matter_filters(snapshot.plugin_config)
    except RuntimeError:
        return False
    if configured != expected or snapshot.allowlist != expected:
        return False
    return _matter_runtime_issue(snapshot, expected) in {
        "plugin_error",
        "restart_required",
        "plugin_not_started",
        "devices_zero",
    }


def _matter_process_restart_preflight(
    snapshot: MatterRuntimeSnapshot, expected: frozenset[str]
) -> bool:
    """Prove a full restart cannot broaden an exact Matterbridge exposure set."""
    information = _matter_information(snapshot.settings)
    if (
        not expected
        or information is None
        or str(information.get("bridgeStatus", "")).casefold() != "started"
        or snapshot.plugin.get("name") != MATTER_PLUGIN
        or snapshot.plugin.get("enabled") is not True
        or not _matter_token_configured(snapshot.plugin_config)
    ):
        return False
    try:
        configured = _strict_matter_allowlist(snapshot.plugin_config)
        _require_empty_matter_filters(snapshot.plugin_config)
    except RuntimeError:
        return False
    return configured == expected and snapshot.allowlist == expected


def _matter_runtime_payload(
    snapshot: MatterRuntimeSnapshot,
    expected: frozenset[str],
    *,
    process_generation_verified: bool = False,
) -> dict[str, Any]:
    loaded_devices = _matter_loaded_device_count(
        snapshot.plugin, snapshot.devices, expected
    )
    if loaded_devices is None:
        raise MatterbridgeRuntimeError(
            "device_state_unverified", expected, recoverable=False
        )
    return {
        "loaded": True,
        "bridge_status": "started",
        "plugin_enabled": True,
        "plugin_loaded": True,
        "plugin_started": True,
        "plugin_error": False,
        "restart_required": False,
        "registered_devices": loaded_devices,
        "loaded_devices": loaded_devices,
        "process_generation_verified": process_generation_verified,
        # Matterbridge cannot read back native Apple/Google controller fabrics.
        # Never promote management-API convergence to controller verification.
        "controller_verified": False,
        "filter_by_area": "",
        "filter_by_label": "",
        "virtual_control_label": "",
    }


async def _read_matter_runtime_snapshot(
    config: SyncConfig,
) -> MatterRuntimeSnapshot:
    """Read all Matterbridge state needed for one bounded validation attempt."""
    plugins = await _matter_request(config, "plugins")
    plugin = _find_matter_plugin(plugins)
    plugin_config = _matter_plugin_config(plugin)
    allowlist = _strict_matter_allowlist(plugin_config)
    _require_empty_matter_filters(plugin_config)
    settings = await _matter_request(config, "settings")
    if not isinstance(settings, Mapping):
        raise RuntimeError("Matterbridge settings response is unavailable")
    devices = await _matter_request(
        config, "devices", {"pluginName": MATTER_PLUGIN}
    )
    return MatterRuntimeSnapshot(
        settings=settings,
        plugin=plugin,
        plugin_config=plugin_config,
        devices=devices,
        allowlist=allowlist,
    )


async def _wait_matter_runtime(
    config: SyncConfig,
    expected: frozenset[str],
    timeout: float = MATTER_RUNTIME_TIMEOUT,
    *,
    after_generation: MatterProcessGeneration | None = None,
) -> dict[str, Any]:
    last_error: Exception | None = None
    try:
        async with asyncio.timeout(timeout):
            while True:
                try:
                    snapshot = await _read_matter_runtime_snapshot(config)
                    generation_verified = False
                    if after_generation is not None:
                        current_generation = _matter_process_generation(
                            snapshot.settings
                        )
                        if not _matter_process_generation_advanced(
                            current_generation, after_generation
                        ):
                            last_error = RuntimeError(
                                "Matterbridge process generation has not advanced"
                            )
                            await asyncio.sleep(2)
                            continue
                        generation_verified = True
                    reason = _matter_runtime_issue(snapshot, expected)
                    if reason is None:
                        return _matter_runtime_payload(
                            snapshot,
                            expected,
                            process_generation_verified=generation_verified,
                        )
                    last_error = MatterbridgeRuntimeError(
                        reason,
                        expected,
                        recoverable=_matter_recovery_eligible(snapshot, expected),
                    )
                except Exception as error:  # Briefly unavailable while restarting.
                    last_error = error
                await asyncio.sleep(2)
    except TimeoutError:
        pass
    if last_error:
        raise RuntimeError("Matterbridge runtime did not become ready") from last_error
    raise RuntimeError("Matterbridge runtime did not converge to the expected allowlist")


async def async_rediscover_matter(
    hass: HomeAssistant,
    config: SyncConfig,
    expected: frozenset[str],
    candidates: frozenset[str],
    before_restart: Callable[[], bool],
) -> None:
    """Repeat 1.6.1 discovery without writing any filters or resetting a fabric."""
    snapshot = await _read_matter_runtime_snapshot(config)
    generation = _matter_process_generation(snapshot.settings)
    for pass_number in range(2):
        if (
            not _matter_requires_process_restart(snapshot.plugin)
            or not _matter_process_restart_preflight(snapshot, expected)
            or _matter_runtime_issue(snapshot, expected) is not None
            or _matter_process_generation(snapshot.settings) != generation
            or frozenset(snapshot.plugin_config.get("splitEntities", ()))
            != matter_device_bound_entities(hass, expected)
        ):
            raise RuntimeError("Matterbridge changed before endpoint rediscovery")
        audit = _matter_endpoint_audit(hass, snapshot, expected)
        missing = set(audit["pending_endpoint_entities"]) - set(audit["rediscovery_blocked_entities"])
        if not any(
            (state := hass.states.get(entity_id)) is not None
            and state.state not in {"unavailable", "unknown"}
            and not state.attributes.get("restored")
            for entity_id in candidates & missing & expected
        ):
            return
        if pass_number == 0:
            await _matter_create_backup_ready(config)
            snapshot = await _read_matter_runtime_snapshot(config)
    if not before_restart():
        raise RuntimeError("Matterbridge endpoint rediscovery blocked before restart")
    await _matter_fire_and_forget(config, "restart", {})
    await _wait_matter_runtime(config, expected, after_generation=generation)


async def async_recover_matter_runtime(
    config: SyncConfig,
    expected: frozenset[str],
    *,
    before_matter_process_restart: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Back up before a guarded process recovery or compatible plugin reload."""
    snapshot = await _read_matter_runtime_snapshot(config)
    reason = _matter_runtime_issue(snapshot, expected)
    if reason is None:
        return _matter_runtime_payload(snapshot, expected)
    if not _matter_recovery_eligible(snapshot, expected):
        raise MatterbridgeRuntimeError(reason, expected, recoverable=False)
    await _matter_create_backup_ready(config)
    if _matter_requires_process_restart(snapshot.plugin):
        generation = _matter_process_generation(snapshot.settings)
        fresh = await _read_matter_runtime_snapshot(config)
        if (
            not _matter_process_restart_preflight(fresh, expected)
            or _matter_process_generation(fresh.settings) != generation
            or not _matter_requires_process_restart(fresh.plugin)
        ):
            raise RuntimeError("Matterbridge changed during recovery backup")
        if _matter_runtime_issue(fresh, expected) is None:
            return _matter_runtime_payload(fresh, expected)
        if not _matter_recovery_eligible(fresh, expected) or (
            before_matter_process_restart is None or not before_matter_process_restart()
        ):
            raise RuntimeError("Matterbridge process recovery blocked before restart")
        await _matter_fire_and_forget(config, "restart", {})
        return await _wait_matter_runtime(config, expected, after_generation=generation)
    await _matter_request(config, "restartplugin", {"pluginName": MATTER_PLUGIN})
    try:
        return await _wait_matter_runtime(config, expected)
    except Exception as plugin_restart_error:
        snapshot = await _read_matter_runtime_snapshot(config)
        reason = _matter_runtime_issue(snapshot, expected)
        if reason is None:
            return _matter_runtime_payload(snapshot, expected)
        if not _matter_recovery_eligible(snapshot, expected):
            raise RuntimeError(
                "Matterbridge plugin restart did not converge safely"
            ) from plugin_restart_error
        generation = _matter_process_generation(snapshot.settings)
        if (
            before_matter_process_restart is None
            or not before_matter_process_restart()
        ):
            raise RuntimeError(
                "Matterbridge process restart was blocked by the recovery guard"
            ) from plugin_restart_error
        try:
            await _matter_fire_and_forget(config, "restart", {})
            return await _wait_matter_runtime(
                config,
                expected,
                after_generation=generation,
            )
        except Exception as process_restart_error:
            raise MatterbridgeProcessRestartError(
                "Matterbridge process restart did not restore the runtime"
            ) from process_restart_error


async def async_read_target(
    hass: HomeAssistant, config: SyncConfig, platform: TargetPlatform
) -> frozenset[str]:
    """Read the exact current target exposure set."""
    if platform is TargetPlatform.GOOGLE:
        _, _, entity_config = _google_context(hass)
        return frozenset(
            key
            for key, value in entity_config.items()
            if not isinstance(value, Mapping) or value.get("expose", True)
        )
    if platform is TargetPlatform.HOMEKIT:
        entries = _managed_homekit_entries(hass, config)
        _homekit_layout_for_config(entries, config)
        return frozenset().union(
            *(_strict_homekit_target_entities(entry) for entry in entries)
        )
    plugins = await _matter_request(config, "plugins")
    plugin = _find_matter_plugin(plugins)
    plugin_config = _matter_plugin_config(plugin)
    _require_empty_matter_filters(plugin_config)
    return _strict_matter_allowlist(plugin_config)


async def async_matter_manual_pairing_entities(
    config: SyncConfig, desired: frozenset[str]
) -> MatterManualPairingSnapshot:
    """Return RVC server-node candidates without claiming fabric pairing.

    matterbridge-hass exposes each vacuum as a separately commissionable server
    node when ``enableServerRvc`` is enabled. The management API does not offer
    a reliable per-node controller-fabric readback, so this result can only
    direct the user to verify the Devices panel and scan that device's QR code
    if it is not already paired. No pairing secrets are read or returned.
    """
    plugins = await _matter_request(config, "plugins")
    plugin_config = _matter_plugin_config(_find_matter_plugin(plugins))
    enabled = plugin_config.get("enableServerRvc")
    if not isinstance(enabled, bool):
        raise RuntimeError(
            "Matterbridge enableServerRvc must be an explicit boolean"
        )
    entities = (
        frozenset(entity_id for entity_id in desired if entity_id.startswith("vacuum."))
        if enabled
        else frozenset()
    )
    return MatterManualPairingSnapshot(entities=entities)


async def async_read_platform_source(
    hass: HomeAssistant, config: SyncConfig, platform: TargetPlatform
) -> frozenset[str]:
    """Read a platform as a source without granting write ownership."""
    if platform is not TargetPlatform.HOMEKIT:
        return await async_read_target(hass, config, platform)

    return await async_read_homekit_source_entries(
        hass, config.homekit_source_entry_ids
    )


def _homekit_runtime_entities(entry: Any) -> frozenset[str] | None:
    """Read actual accessories, independently of the include filter."""
    hk = getattr(getattr(entry, "runtime_data", None), "homekit", None)
    if _homekit_mode(entry) == "accessory":
        item = getattr(getattr(hk, "driver", None), "accessory", None)
        values = [item] if item is not None else None
    else:
        accessories = getattr(getattr(hk, "bridge", None), "accessories", None)
        values = accessories.values() if isinstance(accessories, Mapping) else None
    if values is None:
        return None
    return frozenset(
        entity_id for item in values
        if isinstance(entity_id := getattr(item, "entity_id", None), str)
    )


async def async_refresh_missing_media(
    hass: HomeAssistant, config: SyncConfig, expected: frozenset[str],
    attempted: set[tuple[str, str]],
) -> bool:
    """Recover a late-discovered player once per absence without resetting pairing."""
    entries = _managed_homekit_entries(hass, config)
    _homekit_layout_for_config(entries, config)
    if frozenset().union(*(_strict_homekit_target_entities(e) for e in entries)) != expected:
        raise RuntimeError("HomeKit layout changed before media refresh")
    from homeassistant.components.homekit.util import get_media_player_features

    pending = set()
    refresh = []
    for entry in entries:
        actual = _homekit_runtime_entities(entry)
        if actual is None or _homekit_mode(entry) != "bridge":
            continue
        for entity_id in _strict_homekit_target_entities(entry) - actual:
            if not entity_id.startswith("media_player."):
                continue
            state = hass.states.get(entity_id)
            if state is None:
                continue
            supported = get_media_player_features(state)
            if not supported:
                continue
            # HA rejects the whole accessory if any explicitly configured
            # feature is unavailable. Leave the paired bridge and YAML alone.
            configured = (entry.options or {}).get("entity_config", {})
            settings = configured.get(entity_id, {}) if isinstance(configured, Mapping) else {}
            required = settings.get("feature_list") if isinstance(settings, Mapping) else None
            if required and any(feature not in supported for feature in required):
                continue
            key = (entry.entry_id, entity_id)
            pending.add(key)
            if key not in attempted and entry not in refresh:
                refresh.append(entry)
    attempted.intersection_update(pending)
    if not refresh:
        return False
    attempted.update(pending)
    await _reload_homekit_entries(
        hass, refresh, {entry.entry_id: entry.runtime_data for entry in refresh},
        force_reload=True,
    )
    return True


async def async_validate_target(
    hass: HomeAssistant,
    config: SyncConfig,
    platform: TargetPlatform,
    expected: frozenset[str],
    *,
    allowed_nonrunning_homekit_entry_ids: frozenset[str] = frozenset(),
    allowed_google_unrepresentable_entities: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Fail closed unless exact configuration and runtime state are readable."""
    if (
        not isinstance(allowed_nonrunning_homekit_entry_ids, frozenset)
        or any(
            not isinstance(entry_id, str)
            or not entry_id
            or entry_id != entry_id.strip()
            for entry_id in allowed_nonrunning_homekit_entry_ids
        )
    ):
        raise RuntimeError("The HomeKit runtime allowance is malformed")
    if (
        platform is not TargetPlatform.HOMEKIT
        and allowed_nonrunning_homekit_entry_ids
    ):
        raise RuntimeError("A HomeKit runtime allowance cannot apply to another target")
    if (
        not isinstance(allowed_google_unrepresentable_entities, frozenset)
        or any(
            not isinstance(entity_id, str)
            or not entity_id
            or entity_id != entity_id.strip()
            for entity_id in allowed_google_unrepresentable_entities
        )
    ):
        raise RuntimeError("The Google compatibility allowance is malformed")
    if (
        platform is not TargetPlatform.GOOGLE
        and allowed_google_unrepresentable_entities
    ):
        raise RuntimeError("A Google compatibility allowance cannot apply to another target")
    if platform is TargetPlatform.GOOGLE:
        entry, _, entity_config = _google_context(hass)
        if _state_value(entry) != "loaded":
            raise RuntimeError("Google Assistant config entry is not loaded")
        if not hass.services.has_service("google_assistant", "request_sync"):
            raise RuntimeError("Google Assistant Request Sync service is unavailable")
        path, file_config = await _load_google_yaml(hass, config)
        if not path.exists():
            raise RuntimeError(
                "Google Assistant dedicated entity configuration file is missing"
            )
        if file_config != entity_config:
            raise RuntimeError("Google Assistant YAML and runtime entity_config differ")
        actual = frozenset(
            key
            for key, value in entity_config.items()
            if not isinstance(value, Mapping) or value.get("expose", True)
        )
        if actual != expected:
            raise RuntimeError("Google Assistant exact readback mismatch")
        detected_unrepresentable = google_native_unrepresentable_entities(
            hass, expected
        )
        if detected_unrepresentable != allowed_google_unrepresentable_entities:
            raise RuntimeError(
                "Google compatibility allowance does not exactly match native support"
            )
        native_snapshot = await _google_native_snapshot(
            hass, expected - detected_unrepresentable
        )
        return {
            "loaded": True,
            "config_entries": 1,
            "expose_by_default": False,
            "yaml_runtime_match": True,
            **native_snapshot,
            "configured_sync_devices": len(expected),
            "native_unrepresentable_devices": len(detected_unrepresentable),
            "deferred_missing_state_devices": len(
                google_deferred_state_entities(hass, expected)
            ),
        }

    if platform is TargetPlatform.HOMEKIT:
        entries = _managed_homekit_entries(hass, config)
        _main, dedicated = _homekit_layout_for_config(entries, config)
        dedicated_ids = frozenset(entry.entry_id for entry in dedicated)
        lifecycle_ids = frozenset(
            getattr(config, "homekit_lifecycle_entry_ids", ())
        )
        source_ids = frozenset(getattr(config, "homekit_source_entry_ids", ()))
        if allowed_nonrunning_homekit_entry_ids - dedicated_ids:
            raise RuntimeError(
                "Only managed HomeKit side entries may use a runtime allowance"
            )
        if allowed_nonrunning_homekit_entry_ids - lifecycle_ids:
            raise RuntimeError(
                "A HomeKit runtime allowance is not lifecycle-owned"
            )
        if allowed_nonrunning_homekit_entry_ids & source_ids:
            raise RuntimeError(
                "A HomeKit source entry cannot use a runtime allowance"
            )
        seen: set[str] = set()
        duplicates: set[str] = set()
        loaded = 0
        runtime_verified = 0
        runtime_pending_prune = 0
        published: set[str] = set()
        unreadable: set[str] = set()
        missing: set[str] = set()
        for entry in entries:
            if _state_value(entry) != "loaded":
                raise RuntimeError("A managed HomeKit config entry is not loaded")
            runtime_running = _homekit_runtime_running(entry)
            if runtime_running is not True:
                if entry.entry_id not in allowed_nonrunning_homekit_entry_ids:
                    raise HomeKitRuntimeUnavailableError(
                        "A managed HomeKit runtime is not verifiably running"
                    )
                runtime_pending_prune += 1
            else:
                runtime_verified += 1
            loaded += 1
            values = set(_strict_homekit_target_entities(entry))
            actual_accessories = _homekit_runtime_entities(entry)
            if actual_accessories is None:
                unreadable.update(values)
            else:
                missing.update(values - actual_accessories)
                published.update(values & actual_accessories)
            duplicates.update(seen & values)
            seen.update(values)
        if duplicates:
            raise RuntimeError(f"HomeKit duplicate exposure detected: {len(duplicates)}")
        if frozenset(seen) != expected:
            raise RuntimeError("HomeKit exact readback mismatch")
        return {
            "loaded": loaded == len(entries),
            "loaded_entries": loaded,
            "managed_entries": len(entries),
            "duplicates": 0,
            "runtime_verified": runtime_pending_prune == 0,
            "runtime_verified_entries": runtime_verified,
            "runtime_pending_prune_entries": runtime_pending_prune,
            "published_accessories": len(published),
            "unreadable_accessories": len(unreadable),
            "missing_accessory_count": len(missing),
            "missing_accessories": sorted(missing),
            "published_media_players": sorted(e for e in published if e.startswith("media_player.")),
        }

    snapshot = await _read_matter_runtime_snapshot(config)
    if snapshot.allowlist != expected:
        raise RuntimeError("Matterbridge exact allowlist readback mismatch")
    reason = _matter_runtime_issue(snapshot, expected)
    if reason is not None:
        raise MatterbridgeRuntimeError(
            reason,
            expected,
            recoverable=_matter_recovery_eligible(snapshot, expected),
        )
    split = frozenset(snapshot.plugin_config.get("splitEntities", ()))
    expected_split = matter_device_bound_entities(hass, expected)
    supports_splits = _supports_matter_splits(snapshot.plugin)
    return {
        **_matter_runtime_payload(snapshot, expected),
        **_matter_endpoint_audit(hass, snapshot, expected),
        "exact_split_supported": supports_splits,
        "process_restart_for_updates": _matter_requires_process_restart(snapshot.plugin),
        "entity_split_match": split == expected_split if supports_splits else None,
        "entity_split_count": len(split),
        "entity_split_updates": sorted(split ^ expected_split) if supports_splits else [],
    }


async def async_prepare_target(
    hass: HomeAssistant, config: SyncConfig, platform: TargetPlatform
) -> TargetBackup:
    """Capture recoverable state for one target before any target is changed."""
    if platform is TargetPlatform.GOOGLE:
        _, _, runtime_config = _google_context(hass)
        path, _ = await _load_google_yaml(hass, config)
        existed = path.exists()
        raw = await hass.async_add_executor_job(path.read_bytes) if existed else b""
        backup_path = path.with_suffix(path.suffix + ".platform-sync.bak")
        if existed:
            await hass.async_add_executor_job(backup_path.write_bytes, raw)
        return TargetBackup(
            platform,
            {
                "path": path,
                "existed": existed,
                "raw": raw,
                "runtime": deepcopy(runtime_config),
                "entities": await async_read_target(hass, config, platform),
            },
        )

    if platform is TargetPlatform.HOMEKIT:
        entries = _managed_homekit_entries(hass, config)
        return TargetBackup(
            platform,
            {
                "options": {
                    entry.entry_id: deepcopy(dict(entry.options or {}))
                    for entry in entries
                },
                "entities": await async_read_target(hass, config, platform),
            },
        )

    plugins = await _matter_request(config, "plugins")
    plugin_config = _matter_plugin_config(_find_matter_plugin(plugins))
    _require_empty_matter_filters(plugin_config)
    await _matter_create_backup_ready(config)
    return TargetBackup(
        platform,
        {
            "config": plugin_config,
            "entities": _strict_matter_allowlist(plugin_config),
        },
    )


async def _request_google_sync(hass: HomeAssistant) -> dict[str, Any]:
    """Request Google synchronization and verify only API acceptance."""
    try:
        async with asyncio.timeout(GOOGLE_SYNC_TIMEOUT):
            native = _google_native_config(hass)
            sync_all = getattr(native, "async_sync_entities_all", None)
            if not callable(sync_all):
                raise RuntimeError("Google Assistant request-sync result is unreadable")
            status = int(await sync_all())
    except TimeoutError as error:
        raise RuntimeError("Google Assistant Request Sync timed out") from error
    if status == HTTPStatus.NO_CONTENT:
        raise RuntimeError("Google Assistant Request Sync has no linked Google Home user")
    if status == HTTPStatus.NOT_FOUND:
        raise RuntimeError("Google HomeGraph rejected Request Sync; relink is required")
    if status < 200 or status >= 300:
        raise RuntimeError(f"Google Assistant Request Sync failed with HTTP {status}")
    return {
        "request_sync_accepted": True,
        "request_sync_http_status": status,
        "homegraph_readback_verified": False,
    }


async def _reload_homekit_entries(
    hass: HomeAssistant,
    entries: list[Any],
    previous_runtime: Mapping[str, Any],
    *,
    rollback: bool = False,
    force_reload: bool = False,
) -> None:
    """Let native UI listeners reload once; explicitly reload other entries."""

    async def reload_one(entry: Any) -> None:
        action = "rollback reload" if rollback else "config entry reload"
        old_runtime = previous_runtime.get(entry.entry_id)
        entry_source = _config_entry_source(entry)
        native_listener_expected = (
            not force_reload
            and bool(entry_source)
            and entry_source != "import"
            and old_runtime is not None
        )
        try:
            async with asyncio.timeout(HOMEKIT_RELOAD_TIMEOUT):
                if native_listener_expected:
                    while True:
                        current_runtime = getattr(entry, "runtime_data", None)
                        if (
                            _state_value(entry) == "loaded"
                            and current_runtime is not old_runtime
                            and _homekit_runtime_running(entry) is True
                        ):
                            return
                        await asyncio.sleep(0.25)
                if await hass.config_entries.async_reload(entry.entry_id) is False:
                    raise RuntimeError(f"HomeKit {action} failed")
                # HA can return a loaded config entry before the listener
                # finishes starting. Share the existing reload deadline and
                # never send a second reload to a warming bridge.
                while _state_value(entry) == "loaded":
                    if _homekit_runtime_running(entry) is True:
                        return
                    await asyncio.sleep(0.25)
                raise RuntimeError("HomeKit config entry did not return to loaded")
        except TimeoutError as error:
            raise RuntimeError(f"HomeKit {action} timed out") from error

    # Wait for every bounded reload task to settle before a caller begins
    # rollback.  A native HomeKit update listener runs outside these tasks, so
    # cancelling siblings on the first failure could race a still-running
    # apply reload against rollback.
    async def settle_reloads() -> list[Any]:
        return await asyncio.gather(
            *(reload_one(entry) for entry in entries), return_exceptions=True
        )

    settle_task = asyncio.create_task(
        settle_reloads(),
        name="platform_sync settle HomeKit reloads",
    )
    try:
        results = await asyncio.shield(settle_task)
    except asyncio.CancelledError as cancellation:
        # A reload triggered by HomeKit's native options listener runs outside
        # this task. Keep every bounded watcher alive until it settles so the
        # caller cannot begin rollback while an apply reload is still running.
        # Repeated cancellation requests must not interrupt that drain.
        while not settle_task.done():
            try:
                await asyncio.shield(settle_task)
            except asyncio.CancelledError:
                continue
        try:
            settle_task.result()
        except BaseException:
            # Cancellation wins after the group has settled. Any per-entry
            # failures are intentionally suppressed here because the caller is
            # already unwinding into rollback.
            pass
        raise cancellation
    for result in results:
        if isinstance(result, BaseException):
            raise result


async def async_recover_homekit_runtime(
    hass: HomeAssistant,
    config: SyncConfig,
    expected: frozenset[str],
) -> dict[str, Any]:
    """Reload only exact, loaded HomeKit entries whose runtime stopped.

    This recovery is intentionally narrower than reconciliation. It does not
    update filters, remove entries, or cross a pairing boundary. The complete
    target layout is rechecked before reload and validated again afterwards.
    """
    entries = _managed_homekit_entries(hass, config)
    _homekit_layout_for_config(entries, config)
    seen: set[str] = set()
    duplicates: set[str] = set()
    for entry in entries:
        if _state_value(entry) != "loaded":
            raise RuntimeError("A managed HomeKit config entry is not loaded")
        values = set(_strict_homekit_target_entities(entry))
        duplicates.update(seen & values)
        seen.update(values)
    if duplicates or frozenset(seen) != expected:
        raise RuntimeError(
            "HomeKit runtime recovery requires an unchanged exact target layout"
        )
    stopped = [
        entry for entry in entries if _homekit_runtime_running(entry) is not True
    ]
    if not stopped:
        return await async_validate_target(
            hass, config, TargetPlatform.HOMEKIT, expected
        )
    previous_runtime = {
        entry.entry_id: getattr(entry, "runtime_data", None) for entry in stopped
    }
    await _reload_homekit_entries(
        hass,
        stopped,
        previous_runtime=previous_runtime,
        force_reload=True,
    )
    result = await async_validate_target(
        hass, config, TargetPlatform.HOMEKIT, expected
    )
    return {**result, "runtime_recovered_entries": len(stopped)}


async def _run_executor_mutation_settled(
    hass: HomeAssistant, target: Callable[..., Any], *args: Any
) -> Any:
    """Finish a filesystem mutation before propagating caller cancellation.

    Cancelling an asyncio Future cannot stop a function that is already running
    in the executor. Draining the wrapper task prevents that late writer from
    racing a rollback which begins after cancellation reaches the caller.
    """

    async def mutate() -> Any:
        return await hass.async_add_executor_job(target, *args)

    mutation_task = asyncio.create_task(
        mutate(),
        name="platform_sync settle executor mutation",
    )
    try:
        return await asyncio.shield(mutation_task)
    except asyncio.CancelledError as cancellation:
        while not mutation_task.done():
            try:
                await asyncio.shield(mutation_task)
            except asyncio.CancelledError:
                continue
        try:
            mutation_task.result()
        except BaseException:
            # Cancellation wins after the mutation has settled. The caller's
            # rollback still restores and independently validates its backup.
            pass
        raise cancellation


async def _apply_google(
    hass: HomeAssistant,
    config: SyncConfig,
    desired: frozenset[str],
    rooms: Mapping[str, str],
) -> None:
    path, current = await _load_google_yaml(hass, config)
    updated = _build_google_config(current, desired, rooms)
    await _run_executor_mutation_settled(
        hass, yaml_util.save_yaml, str(path), updated
    )
    _, _, runtime_config = _google_context(hass)
    runtime_config.clear()
    runtime_config.update(deepcopy(updated))
    await _google_native_sync_payload_snapshot(hass, desired)
    await _request_google_sync(hass)
    await _google_native_sync_payload_snapshot(hass, desired)


def homekit_missing_accessory_mode_entities(
    hass: HomeAssistant, config: SyncConfig, desired: frozenset[str]
) -> frozenset[str]:
    """Return desired entities missing a dedicated HomeKit side entry.

    Coverage by the main Bridge is deliberately ignored: an accessory-only
    entity that was previously put there still needs to be deferred, removed
    from the Bridge, and migrated to a separately paired Accessory entry.
    """
    if not hasattr(config, "homekit_managed_entry_ids"):
        return frozenset()
    entries = _managed_homekit_entries(hass, config)
    _, dedicated = _homekit_layout_for_config(entries, config)
    dedicated_coverage = frozenset().union(
        *(_homekit_entities(entry) for entry in dedicated)
    )
    try:
        from homeassistant.components.homekit.util import state_needs_accessory_mode
    except (ImportError, AttributeError) as error:
        raise RuntimeError(
            "HomeKit accessory-mode classification is unavailable"
        ) from error
    missing: set[str] = set()
    state_dependent_missing: set[str] = set()
    for entity_id in sorted(desired - dedicated_coverage):
        domain = entity_id.split(".", 1)[0]

        # HA's native classifier routes cameras and locks solely by domain, so
        # their entity IDs remain sufficient during a state-registry gap.
        if domain in {"camera", "lock"}:
            missing.add(entity_id)
            continue

        # TVs/receivers/projectors and activity remotes depend on attributes
        # carried only by State. Missing state must never be interpreted as
        # bridge-compatible, otherwise a transient startup gap can strand the
        # entity in the wrong HomeKit mode permanently.
        state = hass.states.get(entity_id)
        if state is None:
            if domain in {"media_player", "remote"}:
                state_dependent_missing.add(entity_id)
            continue
        if state_needs_accessory_mode(state):
            missing.add(entity_id)

    if state_dependent_missing:
        raise RuntimeError(
            "HomeKit accessory-mode classification requires current state for "
            f"{len(state_dependent_missing)} media player or remote entities"
        )
    return frozenset(missing)


def homekit_new_accessory_mode_entities(
    hass: HomeAssistant, config: SyncConfig, desired: frozenset[str]
) -> frozenset[str]:
    """Return accessory-mode entities not covered by a dedicated side entry.

    The historical public name is retained for callers. Its result now also
    includes accessory-only entities already misplaced on the main Bridge so
    reconciliation can safely defer and migrate them.
    """
    return homekit_missing_accessory_mode_entities(hass, config, desired)


async def _apply_homekit(
    hass: HomeAssistant, config: SyncConfig, desired: frozenset[str]
) -> None:
    entries = _managed_homekit_entries(hass, config)
    main, dedicated = _homekit_layout_for_config(entries, config)
    assigned: set[str] = set()
    for entry in dedicated:
        assigned.update(_homekit_entities(entry) & desired)

    # Accessory creation includes a pairing flow. Missing dedicated entries
    # fail closed until the manager defers and migrates those entities.
    needs_accessory = homekit_missing_accessory_mode_entities(hass, config, desired)
    if needs_accessory:
        raise RuntimeError(
            "HomeKit accessory-mode entries must be created or migrated first: "
            f"{len(needs_accessory)}"
        )

    updates: list[tuple[Any, dict[str, Any]]] = []
    for entry in dedicated:
        kept = _homekit_entities(entry) & desired
        if not kept:
            raise RuntimeError(
                "A managed HomeKit Accessory would become empty; remove or unmanage it first"
            )
        updates.append((entry, _homekit_options_with_entities(entry, kept)))
    main_entities = desired - assigned
    if not main_entities:
        raise RuntimeError("The managed HomeKit main Bridge would become empty")
    updates.append((main, _homekit_options_with_entities(main, main_entities)))
    changed_updates = [
        (entry, options)
        for entry, options in updates
        if dict(entry.options or {}) != options
    ]
    # YAML/import HomeKit entries are re-derived from configuration.yaml on a
    # later reload or HA restart.  Mutating their Config Entry options would
    # therefore only appear to work temporarily.  Fail before touching any
    # entry so a mixed UI/import layout remains atomic and recoverable.
    if any(_config_entry_source(entry) == "import" for entry, _ in changed_updates):
        raise RuntimeError(
            "A changed HomeKit target is YAML-managed; migrate it to a UI-managed "
            "entry or update its YAML explicitly"
        )
    previous_runtime: dict[str, Any] = {}
    changed_ids: set[str] = set()
    for entry, options in changed_updates:
        previous_runtime[entry.entry_id] = getattr(entry, "runtime_data", None)
        hass.config_entries.async_update_entry(entry, options=options)
        changed_ids.add(entry.entry_id)
    changed_entries = [
        entry for entry in [main, *dedicated] if entry.entry_id in changed_ids
    ]
    if changed_entries:
        await _reload_homekit_entries(
            hass, changed_entries, previous_runtime=previous_runtime
        )


async def _save_matter_config(
    config: SyncConfig, plugin_config: Mapping[str, Any]
) -> None:
    await _persist_matter_config(config, plugin_config)
    try:
        await _matter_request(
            config, "restartplugin", {"pluginName": MATTER_PLUGIN}
        )
    except RuntimeError as restart_error:
        # A stale pre-restart device snapshot can have the right count after an
        # addition while still omitting the new endpoint.  Do not accept count
        # convergence when the command result itself is uncertain; the caller
        # must use a guarded full-process restart and generation barrier.
        raise MatterbridgePluginRestartUncertainError(
            "Matterbridge plugin restart result is uncertain"
        ) from restart_error


async def _persist_matter_config(
    config: SyncConfig, plugin_config: Mapping[str, Any]
) -> frozenset[str]:
    """Persist and read back an exact Matterbridge plugin configuration."""
    expected = _strict_matter_allowlist(plugin_config)
    _require_empty_matter_filters(plugin_config)
    await _matter_request(
        config,
        "save-plugin-config",
        {"pluginName": MATTER_PLUGIN, "formData": deepcopy(dict(plugin_config))},
    )
    await _wait_matter_config_persisted(
        config, expected,
        expected_split=frozenset(plugin_config.get("splitEntities", ())),
    )
    return expected


async def _wait_matter_config_persisted(
    config: SyncConfig,
    expected: frozenset[str],
    timeout: float = MATTER_CONFIG_PERSIST_TIMEOUT,
    *,
    expected_split: frozenset[str] | None = None,
) -> None:
    """Wait until Matterbridge reports the newly saved exact filter config."""
    last_error: Exception | None = None
    try:
        async with asyncio.timeout(timeout):
            while True:
                try:
                    plugins = await _matter_request(config, "plugins")
                    plugin_config = _matter_plugin_config(
                        _find_matter_plugin(plugins)
                    )
                    configured = _strict_matter_allowlist(plugin_config)
                    _require_empty_matter_filters(plugin_config)
                    if configured == expected and (
                        expected_split is None
                        or frozenset(plugin_config.get("splitEntities", ())) == expected_split
                    ):
                        return
                except Exception as error:
                    last_error = error
                await asyncio.sleep(0.5)
    except TimeoutError as error:
        raise RuntimeError(
            "Matterbridge saved configuration could not be verified"
        ) from (last_error or error)


async def _apply_matter(
    config: SyncConfig,
    desired: frozenset[str],
    *,
    removed: frozenset[str] = frozenset(),
    split_entities: frozenset[str] = frozenset(),
    before_matter_process_restart: Callable[[], bool] | None = None,
) -> bool:
    if not desired:
        raise RuntimeError(
            "Matterbridge whiteList cannot be empty because empty exposes everything"
        )
    if removed:
        snapshot = await _read_matter_runtime_snapshot(config)
        actual_removed = snapshot.allowlist - desired
        if actual_removed != removed:
            raise RuntimeError(
                "Matterbridge removal plan no longer matches the exact allowlist"
            )
        # Prove the generation fields are available before mutating config;
        # read them again immediately before the restart to close the longer
        # persistence window against an unrelated process restart.
        _matter_process_generation(snapshot.settings)
        plugin_config = deepcopy(dict(snapshot.plugin_config))
        plugin = snapshot.plugin
    else:
        plugins = await _matter_request(config, "plugins")
        plugin = _find_matter_plugin(plugins)
        plugin_config = _matter_plugin_config(plugin)
    supports_splits = _supports_matter_splits(plugin)
    if not supports_splits:
        split_entities = frozenset()
        plugin_config.pop("splitEntities", None)
    split_changed = frozenset(plugin_config.get("splitEntities", ())) != split_entities
    restart_process = bool(removed or split_changed or _matter_requires_process_restart(plugin))
    if restart_process and not removed:
        snapshot = await _read_matter_runtime_snapshot(config)
        if snapshot.allowlist - desired:
            raise RuntimeError("Matterbridge selection changed before an additive update")
        _matter_process_generation(snapshot.settings)
        plugin_config = deepcopy(dict(snapshot.plugin_config))
    plugin_config["whiteList"] = sorted(desired)
    plugin_config["filterByArea"] = ""
    plugin_config["filterByLabel"] = ""
    plugin_config["virtualControlLabel"] = ""
    plugin_config["blackList"] = []
    plugin_config["entityWhiteList"] = []
    plugin_config["entityBlackList"] = []
    plugin_config["deviceEntityBlackList"] = {}
    if not split_entities <= desired:
        raise RuntimeError("Matterbridge splitEntities exceeds the desired allowlist")
    if supports_splits:
        plugin_config["splitEntities"] = sorted(split_entities)
    plugin_config["splitByLabel"] = ""

    if restart_process:
        # Reserve the normal serialized transaction restart before persisting
        # the narrower allowlist.  Recovery throttling is intentionally kept
        # separate so two legitimate removal transactions can run back-to-back.
        if (
            before_matter_process_restart is None
            or not before_matter_process_restart()
        ):
            raise RuntimeError(
                "Matterbridge process restart was blocked before configuration change"
            )
        await _persist_matter_config(config, plugin_config)
        settings = await _matter_request(config, "settings")
        if not isinstance(settings, Mapping):
            raise RuntimeError("Matterbridge settings response is unavailable")
        generation = _matter_process_generation(settings)
        try:
            await _matter_fire_and_forget(config, "restart", {})
            await _wait_matter_runtime(
                config,
                desired,
                after_generation=generation,
            )
        except Exception as process_restart_error:
            raise MatterbridgeProcessRestartError(
                "Matterbridge process restart did not remove stale endpoints"
            ) from process_restart_error
        return True

    try:
        await _save_matter_config(config, plugin_config)
    except MatterbridgePluginRestartUncertainError as plugin_restart_error:
        snapshot = await _read_matter_runtime_snapshot(config)
        if not _matter_process_restart_preflight(snapshot, desired):
            raise RuntimeError(
                "Matterbridge uncertain plugin restart could not be recovered safely"
            ) from plugin_restart_error
        generation = _matter_process_generation(snapshot.settings)
        if (
            before_matter_process_restart is None
            or not before_matter_process_restart()
        ):
            raise RuntimeError(
                "Matterbridge process restart was blocked by the recovery guard"
            ) from plugin_restart_error
        try:
            await _matter_fire_and_forget(config, "restart", {})
            await _wait_matter_runtime(
                config,
                desired,
                after_generation=generation,
            )
        except Exception as process_restart_error:
            raise MatterbridgeProcessRestartError(
                "Matterbridge process restart did not verify an uncertain plugin restart"
            ) from process_restart_error
        return True
    try:
        await _wait_matter_runtime(config, desired)
        return False
    except Exception as plugin_restart_error:
        # A plugin restart can remain wedged after a Home Assistant outage.  A
        # whole-process restart is allowed once only when the management API
        # can prove that credentials and the exact filter configuration are
        # intact.  The caller already captured a pre-change backup.
        snapshot = await _read_matter_runtime_snapshot(config)
        reason = _matter_runtime_issue(snapshot, desired)
        if reason is None:
            return False
        if not _matter_recovery_eligible(snapshot, desired):
            raise RuntimeError(
                "Matterbridge plugin restart did not converge safely"
            ) from plugin_restart_error
        generation = _matter_process_generation(snapshot.settings)
        if (
            before_matter_process_restart is None
            or not before_matter_process_restart()
        ):
            raise RuntimeError(
                "Matterbridge process restart was blocked by the recovery guard"
            ) from plugin_restart_error
        try:
            await _matter_fire_and_forget(config, "restart", {})
            await _wait_matter_runtime(
                config,
                desired,
                after_generation=generation,
            )
        except Exception as process_restart_error:
            raise MatterbridgeProcessRestartError(
                "Matterbridge process restart did not restore the runtime"
            ) from process_restart_error
        return True


async def async_apply_plan(
    hass: HomeAssistant,
    config: SyncConfig,
    plan: TargetPlan,
    rooms: Mapping[str, str] | None = None,
    *,
    before_matter_process_restart: Callable[[], bool] | None = None,
) -> bool:
    """Apply one exact plan and report a full Matterbridge process restart."""
    if plan.platform is TargetPlatform.GOOGLE:
        await _apply_google(hass, config, plan.desired, rooms or {})
        return False
    elif plan.platform is TargetPlatform.HOMEKIT:
        await _apply_homekit(hass, config, plan.desired)
        return False
    return await _apply_matter(
        config,
        plan.desired,
        removed=plan.removed,
        split_entities=matter_device_bound_entities(hass, plan.desired),
        before_matter_process_restart=before_matter_process_restart,
    )


async def async_restore_target(
    hass: HomeAssistant,
    config: SyncConfig,
    backup: TargetBackup,
    *,
    allowed_nonrunning_homekit_entry_ids: frozenset[str] = frozenset(),
) -> None:
    """Restore one target and verify its pre-change exact set."""
    payload = backup.payload
    if backup.platform is TargetPlatform.GOOGLE:
        path: Path = payload["path"]
        if payload["existed"]:
            await _run_executor_mutation_settled(
                hass, path.write_bytes, payload["raw"]
            )
        elif path.exists():
            await _run_executor_mutation_settled(hass, path.unlink)
        _, _, runtime_config = _google_context(hass)
        runtime_config.clear()
        runtime_config.update(deepcopy(payload["runtime"]))
        await _google_native_sync_payload_snapshot(hass, payload["entities"])
        await _request_google_sync(hass)
        await _google_native_sync_payload_snapshot(hass, payload["entities"])
    elif backup.platform is TargetPlatform.HOMEKIT:
        entries = _managed_homekit_entries(hass, config)
        _homekit_layout_for_config(entries, config)
        by_id = {entry.entry_id: entry for entry in entries}
        previous_runtime: dict[str, Any] = {}
        changed_entries: list[Any] = []
        drifted_imports: list[str] = []
        for entry_id, options in payload["options"].items():
            entry = by_id[entry_id]
            if dict(entry.options or {}) == dict(options):
                continue
            # Imported entries are owned by HomeKit YAML. Never overwrite an
            # external change while rolling back UI-managed entries: restore
            # everything we still own, then report that exact rollback could
            # not be completed without changing YAML-owned state.
            if _config_entry_source(entry) == "import":
                drifted_imports.append(entry_id)
                continue
            previous_runtime[entry_id] = getattr(entry, "runtime_data", None)
            hass.config_entries.async_update_entry(
                entry, options=deepcopy(options)
            )
            changed_entries.append(entry)
        if changed_entries:
            await _reload_homekit_entries(
                hass,
                changed_entries,
                previous_runtime=previous_runtime,
                rollback=True,
            )
        if drifted_imports:
            raise RuntimeError(
                "HomeKit rollback is incomplete because one or more "
                "YAML/import-owned Accessories changed after backup"
            )
    else:
        preflight_settings = await _matter_request(config, "settings")
        if not isinstance(preflight_settings, Mapping):
            raise RuntimeError("Matterbridge settings response is unavailable")
        _matter_process_generation(preflight_settings)
        await _persist_matter_config(config, payload["config"])
        settings = await _matter_request(config, "settings")
        if not isinstance(settings, Mapping):
            raise RuntimeError("Matterbridge settings response is unavailable")
        generation = _matter_process_generation(settings)
        # Restoring an earlier allowlist may itself remove endpoints. A plugin
        # restart is insufficient because matterbridge-hass can leave the old
        # bridged endpoints registered in this process.
        await _matter_fire_and_forget(config, "restart", {})
        await _wait_matter_runtime(
            config,
            payload["entities"],
            after_generation=generation,
        )
    if allowed_nonrunning_homekit_entry_ids:
        await async_validate_target(
            hass,
            config,
            backup.platform,
            payload["entities"],
            allowed_nonrunning_homekit_entry_ids=(
                allowed_nonrunning_homekit_entry_ids
            ),
        )
    else:
        await async_validate_target(
            hass, config, backup.platform, payload["entities"]
        )
