"""Websocket command and media view used by the dashboard card."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from aiohttp import web
from homeassistant.components.websocket_api.connection import ActiveConnection
from homeassistant.components.websocket_api.decorators import (
    async_response,
    require_admin,
    websocket_command,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.http import KEY_HASS, HomeAssistantView
import probatio

from .const import DOMAIN, MEDIA_URL_PREFIX
from .coordinator import TravelmapConfigEntry
from .scanner import ROOT_PLACE, Trip
from .writer import TripFileError, reorder_places, update_trip_file


def media_url(entry_id: str, trip: str, place: str, file: str) -> str:
    """Return the path under which the media view serves one file."""
    return "/".join(
        [MEDIA_URL_PREFIX, entry_id, *(quote(part, safe="") for part in (trip, place, file))]
    )


def _trip_payload(entry_id: str, trip: Trip) -> dict[str, Any]:
    return {
        "id": trip.id,
        "title": trip.title,
        "country": trip.country,
        "start": trip.start,
        "finish": trip.finish,
        "year": trip.year,
        "zoom": trip.zoom,
        "places": [
            {
                "id": place.id,
                "name": place.name,
                "latitude": place.latitude,
                "longitude": place.longitude,
                "source": place.source,
                "media": [
                    {
                        "url": media_url(entry_id, trip.id, place.id, item.file),
                        "type": item.kind,
                    }
                    for item in place.media
                ],
            }
            for place in trip.places
        ],
    }


def _entry_payload(entry: TravelmapConfigEntry, *, include_path: bool = True) -> dict[str, Any]:
    """Return everything the card and the panel need of one entry.

    ``path`` names a folder on the server, so it goes to administrators
    only; the card shows a shorter message to everyone else.
    """
    coordinator = entry.runtime_data
    library = coordinator.data
    payload: dict[str, Any] = {
        "entry_id": entry.entry_id,
        "title": entry.title,
        "available": coordinator.last_update_success,
        "last_scan": coordinator.last_scan.isoformat() if coordinator.last_scan else None,
        "trips": [
            _trip_payload(entry.entry_id, trip)
            for trip in coordinator.settings.ordered_trips(library)
        ],
        "groups": coordinator.settings.groups_for(library),
    }
    if include_path:
        payload["path"] = str(coordinator.root)
    return payload


@websocket_command({probatio.Required("type"): f"{DOMAIN}/library"})
@callback
def websocket_library(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return every trip of every loaded entry."""
    entries: list[TravelmapConfigEntry] = hass.config_entries.async_loaded_entries(DOMAIN)
    is_admin = bool(connection.user and connection.user.is_admin)
    connection.send_result(
        msg["id"],
        {"entries": [_entry_payload(entry, include_path=is_admin) for entry in entries]},
    )


@websocket_command({probatio.Required("type"): f"{DOMAIN}/rescan"})
@require_admin
@async_response
async def websocket_rescan(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Scan the folders now, so new trips, places and photos show up."""
    entries: list[TravelmapConfigEntry] = hass.config_entries.async_loaded_entries(DOMAIN)
    for entry in entries:
        await entry.runtime_data.async_refresh()
    connection.send_result(msg["id"], {"entries": [_entry_payload(entry) for entry in entries]})


ITEM_SCHEMA = probatio.Schema({probatio.Required("trip"): str, probatio.Optional("place"): str})
GROUP_SCHEMA = probatio.Schema(
    {
        probatio.Optional("id"): str,
        probatio.Required("name"): str,
        probatio.Optional("items", default=list): [ITEM_SCHEMA],
    }
)


@websocket_command(
    {
        probatio.Required("type"): f"{DOMAIN}/arrange",
        probatio.Required("entry_id"): str,
        probatio.Optional("order"): [str],
        probatio.Optional("groups"): [GROUP_SCHEMA],
        probatio.Optional("place_order"): probatio.Schema(
            {probatio.Required("trip"): str, probatio.Required("places"): [str]}
        ),
    }
)
@require_admin
@async_response
async def websocket_arrange(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Save the order of the trips, the groups, or the order of a trip's places."""
    entry: TravelmapConfigEntry | None = hass.config_entries.async_get_entry(msg["entry_id"])
    if entry is None or entry.domain != DOMAIN or entry.state is not ConfigEntryState.LOADED:
        connection.send_error(msg["id"], "not_found", "Entry not loaded")
        return
    coordinator = entry.runtime_data
    if "place_order" in msg:
        wanted = msg["place_order"]
        trip = next((t for t in coordinator.data.trips if t.id == wanted["trip"]), None)
        known = {place.id for place in trip.places} - {ROOT_PLACE} if trip else set()
        if trip is None or not set(wanted["places"]) <= known:
            connection.send_error(msg["id"], "not_found", "Unknown trip or place")
            return
        try:
            await hass.async_add_executor_job(
                reorder_places, coordinator.root, trip.id, wanted["places"]
            )
        except TripFileError:
            connection.send_error(msg["id"], "trip_file_invalid", "trip.yaml is not valid YAML")
            return
        except OSError as err:
            connection.send_error(msg["id"], "write_failed", str(err))
            return
        await coordinator.async_refresh()
    if "order" in msg or "groups" in msg:
        await coordinator.settings.async_save(msg.get("order"), msg.get("groups"))
    connection.send_result(msg["id"], _entry_payload(entry))


def _clean(value: Any) -> Any:
    """Strip texts, so a field of spaces counts as empty."""
    return value.strip() if isinstance(value, str) else value


@websocket_command(
    {
        probatio.Required("type"): f"{DOMAIN}/save",
        probatio.Required("entry_id"): str,
        probatio.Required("trip"): str,
        probatio.Optional("place"): str,
        probatio.Optional("title"): probatio.Any(str, None),
        probatio.Optional("country"): probatio.Any(str, None),
        probatio.Optional("year"): probatio.Any(
            probatio.All(probatio.Coerce(int), probatio.Range(min=1800, max=2099)), None
        ),
        probatio.Optional("zoom"): probatio.Any(
            probatio.All(probatio.Coerce(float), probatio.Range(min=1, max=20)), None
        ),
        probatio.Optional("name"): probatio.Any(str, None),
        probatio.Optional("latitude"): probatio.All(
            probatio.Coerce(float), probatio.Range(min=-90, max=90)
        ),
        probatio.Optional("longitude"): probatio.All(
            probatio.Coerce(float), probatio.Range(min=-180, max=180)
        ),
    }
)
@require_admin
@async_response
async def websocket_save(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Save what the management panel changed for a trip or a place."""
    entry: TravelmapConfigEntry | None = hass.config_entries.async_get_entry(msg["entry_id"])
    if entry is None or entry.domain != DOMAIN or entry.state is not ConfigEntryState.LOADED:
        connection.send_error(msg["id"], "not_found", "Entry not loaded")
        return
    coordinator = entry.runtime_data
    trip = next((t for t in coordinator.data.trips if t.id == msg["trip"]), None)
    place = msg.get("place")
    # Only folders the last scan found: nothing else is ever written to.
    if trip is None or (place is not None and all(p.id != place for p in trip.places)):
        connection.send_error(msg["id"], "not_found", "Unknown trip or place")
        return

    trip_fields: dict[str, Any] = {
        key: _clean(msg[key]) for key in ("title", "country", "year", "zoom") if key in msg
    }
    place_fields: dict[str, Any] = {}
    if "name" in msg:
        place_fields["name"] = _clean(msg["name"])
    if "latitude" in msg and "longitude" in msg:
        place_fields["lat"] = round(msg["latitude"], 6)
        place_fields["lon"] = round(msg["longitude"], 6)
    try:
        await hass.async_add_executor_job(
            update_trip_file, coordinator.root, trip.id, trip_fields, place, place_fields
        )
    except TripFileError:
        connection.send_error(msg["id"], "trip_file_invalid", "trip.yaml is not valid YAML")
        return
    except OSError as err:
        connection.send_error(msg["id"], "write_failed", str(err))
        return
    await coordinator.async_refresh()
    connection.send_result(msg["id"], _entry_payload(entry))


class TravelmapMediaView(HomeAssistantView):
    """Serve photos and videos to authenticated users.

    The card asks Home Assistant to sign the path, so an ``<img>`` can load it
    without a bearer token. Only files that the last scan found are served,
    which rules out path traversal.
    """

    url = MEDIA_URL_PREFIX + "/{entry_id}/{trip}/{place}/{file}"
    name = f"api:{DOMAIN}:media"

    async def get(
        self, request: web.Request, entry_id: str, trip: str, place: str, file: str
    ) -> web.StreamResponse:
        """Return one media file."""
        hass = request.app[KEY_HASS]
        entry: TravelmapConfigEntry | None = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN or entry.state is not ConfigEntryState.LOADED:
            raise web.HTTPNotFound
        coordinator = entry.runtime_data
        if not coordinator.data.has_media(trip, place, file):
            raise web.HTTPNotFound
        folder = coordinator.root / trip
        if place != ROOT_PLACE:
            folder /= place
        return web.FileResponse(
            folder / file,
            headers={"Cache-Control": "private, max-age=3600"},
        )
