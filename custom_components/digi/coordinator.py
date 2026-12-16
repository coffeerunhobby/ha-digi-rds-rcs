"""Data update coordinator for the Digi (RCS & RDS) integration."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import asdict
from datetime import date, timedelta
from typing import Any

from aiodigiromania import (
    DigiApiClient,
    DigiAuthError,
    DigiData,
    DigiError,
    DigiReauthRequired,
    parse_date,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ADDRESS_MAP,
    CONF_COOKIES,
    CONF_HISTORY_LIMIT,
    CONF_SELECTED_ACCOUNT_ID,
    CONF_UPDATE_INTERVAL,
    DEFAULT_HISTORY_LIMIT,
    DEFAULT_UPDATE_INTERVAL_HOURS,
    DOMAIN,
    LOGS_WINDOW_DAYS,
)
from .crypto import DigiCipher
from .models import AddressSnapshot, DigiSnapshot
from .scheduler import DATA_SCHEDULER
from .statistics import async_update_traffic_statistics
from .store import DigiSessionStore, derive_status

_LOGGER = logging.getLogger(__name__)

type DigiConfigEntry = ConfigEntry["DigiCoordinator"]


# ── Text helpers ────────────────────────────────────────────────────────────
def _slugify(text: str) -> str:
    value = (text or "").lower()
    replacements = {
        "ă": "a",
        "â": "a",
        "î": "i",
        "ș": "s",
        "ş": "s",
        "ț": "t",
        "ţ": "t",
    }
    for src, dst in replacements.items():
        value = value.replace(src, dst)
    slug = "".join(ch if ch.isalnum() else "_" for ch in value)
    while "__" in slug:
        slug = slug.replace("__", "_")
    return slug.strip("_") or "cont"


def _service_label(value: str | None) -> str:
    text = str(value or "").strip()
    return text or "Digi services"


def _address_hash(address: str) -> str:
    """A short, stable identifier derived from an address.

    Used for entity and device ids so the readable address is not embedded in
    entity_ids; the address itself remains the device name and a sensor
    attribute, so this is an identifier rather than a confidentiality measure.

    BLAKE2b is used with an explicit 6-byte digest — it is designed to be
    truncated safely, so the size is requested rather than sliced off a longer
    hash, and 12 hex characters keep collisions negligible for the handful of
    addresses an account has.
    """
    return hashlib.blake2b(
        (address or "").encode("utf-8"), digest_size=6
    ).hexdigest()


def _normalize_address(text: str) -> str:
    """Lowercase, drop diacritics and keep only alphanumerics — for matching the
    invoices-page address text against the login address labels."""
    value = (text or "").lower()
    for src, dst in {
        "ă": "a",
        "â": "a",
        "î": "i",
        "ș": "s",
        "ş": "s",
        "ț": "t",
        "ţ": "t",
    }.items():
        value = value.replace(src, dst)
    return "".join(ch for ch in value if ch.isalnum())


def _services_count(latest: dict[str, Any]) -> int:
    services = latest.get("services") or []
    if isinstance(services, list) and services:
        return len(services)
    for key in ("numar_servicii", "services_count", "services_total"):
        val = latest.get(key)
        try:
            if val is not None:
                return int(val)
        except (TypeError, ValueError):
            pass
    return 0


class DigiCoordinator(DataUpdateCoordinator[DigiSnapshot]):
    """Fetches the Digi invoices page and transforms it for the sensors."""

    config_entry: DigiConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        cipher: DigiCipher,
    ) -> None:
        # The session cookies only ever exist encrypted in the entry.
        self._cipher = cipher
        interval_hours = int(
            config_entry.data.get(
                CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL_HOURS
            )
        )
        # update_interval is None: refreshes are driven by the domain-level
        # round-robin scheduler (see scheduler.py), not by self-polling, so the
        # accounts are updated serially and spaced out.
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=None,
            config_entry=config_entry,
        )
        self.interval_seconds = interval_hours * 3600
        self._history_limit = int(
            config_entry.data.get(CONF_HISTORY_LIMIT, DEFAULT_HISTORY_LIMIT)
        )
        # Cache of paid (immutable) invoice details, reused across polls so we
        # only fetch new/current invoices each time.
        self._detail_cache: dict[str, Any] = {}
        # Address-ids known to have no internet service — skipped on later polls.
        self._no_internet_ids: set[str] = set()
        # Address-ids whose internet details last failed, so it is logged once.
        self._failed_internet_ids: set[str] = set()
        self.api: DigiApiClient | None = None
        # Persistent ~6-month cache of FiberLink connection sessions.
        self.session_store: DigiSessionStore | None = None

    def _stored_cookies(self) -> list[dict[str, Any]]:
        """The session cookie jar from the entry, decrypted.

        A bare list is the pre-encryption form (already migrated on setup, but
        tolerated here so a partially upgraded entry still loads). A jar that
        cannot be decrypted — a backup restored without its key file — is
        treated like a missing session, so the user is asked to sign in again
        rather than the entry failing forever.
        """
        raw = self.config_entry.data.get(CONF_COOKIES) or []
        try:
            return self._cipher.decrypt_json(raw) or []
        except ValueError as err:
            raise ConfigEntryAuthFailed(str(err)) from err

    def _ensure_api(self) -> DigiApiClient:
        if self.api is None:
            self.api = DigiApiClient(async_get_clientsession(self.hass))
            self.api.import_cookies(self._stored_cookies())
        return self.api

    def _persist_cookies(self) -> None:
        """Save rotated session cookies back to the entry (no reload).

        Compared in the clear: Fernet output is randomised, so ciphertexts of
        the same jar never match and would trigger a write on every poll.
        """
        if self.api is None:
            return
        cookies = self.api.export_cookies()
        if cookies and cookies != self._stored_cookies():
            self.hass.config_entries.async_update_entry(
                self.config_entry,
                data={
                    **self.config_entry.data,
                    CONF_COOKIES: self._cipher.encrypt_json(cookies),
                },
            )

    async def async_shutdown(self) -> None:
        """Close the API client on teardown."""
        if self.api is not None:
            await self.api.close()
            self.api = None
        await super().async_shutdown()

    async def _async_update_data(self) -> DigiSnapshot:
        # Serialize fetches across all accounts via the shared scheduler lock,
        # so two Digi accounts never hit the site at the same moment.
        scheduler = (self.hass.data.get(DOMAIN) or {}).get(DATA_SCHEDULER)
        if scheduler is not None:
            async with scheduler.lock:
                return await self._fetch_and_build()
        return await self._fetch_and_build()

    async def _fetch_and_build(self) -> DigiSnapshot:
        api = self._ensure_api()

        cookies = self._stored_cookies()
        if not cookies:
            raise ConfigEntryAuthFailed("Digi session is missing — re-authenticate.")

        try:
            digi_data = await api.async_fetch_data(
                history_limit=self._history_limit,
                detail_cache=self._detail_cache,
            )
        except DigiReauthRequired as err:
            raise ConfigEntryAuthFailed(
                "Digi session expired — re-authentication required."
            ) from err
        except DigiAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except DigiError as err:
            raise UpdateFailed(str(err)) from err

        self._persist_cookies()
        snapshot = self._build_snapshot(digi_data)
        await self._augment_internet(api, snapshot)
        # Digi can renew the session on these pages too.
        self._persist_cookies()
        return snapshot

    async def _ensure_session_store(self) -> DigiSessionStore:
        if self.session_store is None:
            self.session_store = DigiSessionStore(self.hass, self.config_entry.entry_id)
            await self.session_store.async_load()
        return self.session_store

    async def _augment_internet(
        self, api: DigiApiClient, snapshot: DigiSnapshot
    ) -> None:
        """Attach internet-service details (IP, plan, connection logs).

        Addresses without an internet service are remembered and skipped on later
        polls. For addresses that have one, the recurring cost is one request for
        the IP/plan plus one request for the last ``LOGS_WINDOW_DAYS`` of
        connection logs, which are merged into the ~6-month session cache.

        When Digi does not answer, the address keeps its last known details and
        is asked again on the next poll.
        """
        store = await self._ensure_session_store()
        previous = {a["address_unique"]: a for a in (self.data or {}).get("addresses", [])}
        # Digi reports session timestamps in local (Romania) time; compare them
        # against a naive local "now" so uptime maths line up.
        now = dt_util.now().replace(tzinfo=None)
        today = now.date()
        date_to = today.strftime("%Y-%m-%d")
        date_from = (today - timedelta(days=LOGS_WINDOW_DAYS)).strftime("%Y-%m-%d")
        store_dirty = False

        for address in snapshot.get("addresses", []):
            address_id = address.get("address_id")
            if not address_id or address_id in self._no_internet_ids:
                continue
            address_unique = address["address_unique"]
            try:
                info = await api.async_fetch_internet(address_id)
                # The FiberLink username is needed only to query the logs; keep
                # it out of the snapshot the sensors see.
                username = info.pop("username", None) if info else None
                fetched = (
                    await api.async_fetch_connection_logs(
                        address_id, username, date_from, date_to
                    )
                    if username
                    else []
                )
            except DigiError as err:
                # Even a sign-in page here is no reason to ask for an SMS code:
                # the invoices page just worked, and decides again next time.
                if address_id not in self._failed_internet_ids:
                    self._failed_internet_ids.add(address_id)
                    _LOGGER.warning("Digi internet details not refreshed: %s", err)
                last = previous.get(address_unique) or {}
                if "internet" in last:
                    address["internet"] = last["internet"]
                if "connection" in last:
                    address["connection"] = last["connection"]
                continue
            if address_id in self._failed_internet_ids:
                self._failed_internet_ids.discard(address_id)
                _LOGGER.info("Digi internet details refresh again")
            if not info:
                self._no_internet_ids.add(address_id)
                continue

            address["internet"] = info
            if not username:
                continue
            if fetched:
                sessions = store.update(
                    address_unique, [asdict(s) for s in fetched], today=today
                )
                store_dirty = True
                # Daily TX/RX → HA long-term statistics (native monthly graphs).
                async_update_traffic_statistics(
                    self.hass, address_unique, address["address"], sessions
                )
            else:
                sessions = store.sessions(address_unique)

            address["connection"] = {
                **derive_status(sessions, now=now),
                "sessions": sessions[:50],
            }

        if store_dirty:
            await store.async_save()

    def _resolve_address_id(self, address: str) -> str | None:
        """Match an invoices-page address to its Digi numeric address-id.

        The invoices page only carries the address text, while the login page
        gives a {numeric-id: label} map. The invoice text (e.g. "… Ap. 14") is a
        normalized substring of the matching label, so a unique containment match
        yields the real Digi id. Returns None if absent or ambiguous.
        """
        address_map = self.config_entry.data.get(CONF_ADDRESS_MAP) or {}
        norm = _normalize_address(address)
        if not address_map or not norm:
            return None
        matches = [
            address_id
            for address_id, label in address_map.items()
            if norm in _normalize_address(label)
        ]
        return matches[0] if len(matches) == 1 else None

    def _build_snapshot(self, digi_data: DigiData) -> DigiSnapshot:
        account_id = (
            self.config_entry.data.get(CONF_SELECTED_ACCOUNT_ID)
            or digi_data.account_id
            or "digi"
        )

        address_rows: list[AddressSnapshot] = []
        today = dt_util.now().date()

        # When there is exactly one address and one known address-id, map them
        # directly (single-address accounts), regardless of label formatting.
        address_map = self.config_entry.data.get(CONF_ADDRESS_MAP) or {}
        direct_id = (
            next(iter(address_map))
            if len(address_map) == 1 and len(digi_data.invoices_by_address) == 1
            else None
        )

        # One row per address — invoices are aggregated across the services
        # billed at that address (Digi already groups invoices by address).
        for address_key, entry in digi_data.invoices_by_address.items():
            address = entry.address or address_key
            # The real Digi numeric address-id (matched by label, or the 1:1
            # direct map); None if unknown. Needed to query the internet service.
            address_id = self._resolve_address_id(address) or direct_id
            # Entity ids use the real id when known, else a hash of the text.
            address_unique = address_id or _address_hash(address)

            items = [item for item in (entry.history or []) if item]
            if not items and entry.latest:
                items = [entry.latest]
            if not items:
                continue

            items.sort(
                key=lambda x: parse_date(x.get("issue_date")) or date.min,
                reverse=True,
            )
            latest = items[0]

            unpaid = [
                item
                for item in items
                if float(item.get("rest") or 0.0) > 0
                or "neach" in str(item.get("status") or "").lower()
            ]
            rest = round(
                sum(
                    max(float(item.get("rest") or item.get("amount") or 0.0), 0.0)
                    for item in unpaid
                ),
                2,
            )
            amount = round(float(latest.get("amount") or 0.0), 2)

            # The next payment deadline: the earliest *unpaid* invoice's due
            # date, or None once nothing is owed. Reporting the latest invoice's
            # date regardless of payment made a settled address read as though a
            # payment were late.
            dated_unpaid = [
                (item, due)
                for item in unpaid
                if (due := parse_date(item.get("due_date")))
            ]
            next_due_date = (
                min(dated_unpaid, key=lambda pair: pair[1])[0].get("due_date")
                if dated_unpaid
                else None
            )

            latest_services = latest.get("services") or []
            if isinstance(latest_services, list) and latest_services:
                services_count = len(latest_services)
            else:
                services_count = _services_count(latest)

            # Distinct service descriptions seen at this address (for display).
            service_labels: list[str] = []
            for item in items:
                label = _service_label(item.get("description"))
                if label not in service_labels:
                    service_labels.append(label)
            service_label = ", ".join(service_labels[:3]) if service_labels else "Digi"

            address_rows.append(
                {
                    "address_unique": address_unique,
                    "address_id": address_id,
                    "address_key": address_key,
                    "address": address,
                    "service_label": service_label,
                    "rest": rest,
                    "amount": amount,
                    "issue_date": latest.get("issue_date"),
                    "due_date": latest.get("due_date"),
                    "next_due_date": next_due_date,
                    "invoice_number": latest.get("invoice_number")
                    or latest.get("invoice_id"),
                    "status": latest.get("status"),
                    "pdf_url": latest.get("pdf_url"),
                    "unpaid_count": len(unpaid),
                    # Unpaid alone is not overdue: the due date must have passed.
                    "has_arrears": any(due < today for _, due in dated_unpaid),
                    "services_count": services_count,
                    "services": latest_services,
                    "latest": latest,
                    "history": items,
                }
            )

        return {
            "account_id": str(account_id),
            "addresses": address_rows,
            "needs_reauth": digi_data.needs_reauth,
            "last_update": digi_data.last_update.isoformat()
            if digi_data.last_update
            else None,
        }
