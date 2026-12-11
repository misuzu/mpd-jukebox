"""Talking to MPD (§5.2).

The `*_from_mpd` functions are pure parsers of python-mpd2 results. `MpdIO`
is a thin async wrapper around a connected python-mpd2 asyncio client.
"""

import datetime
import logging
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any

from mpd.base import CommandError, FailureResponseCode

from .model import PlayState, Song, Status, freeze_tags
from .tags import MPD_TAGS

log = logging.getLogger(__name__)

WINDOW = 10_000

# MPD errors that a retry cannot fix.
FATAL_ERRORS = frozenset(
    {FailureResponseCode.PASSWORD, FailureResponseCode.PERMISSION}
)


class FatalMpdError(Exception):
    """Wrong password or missing permission: retrying cannot help."""


def check_fatal(error: CommandError) -> None:
    if error.errno in FATAL_ERRORS:
        raise FatalMpdError(error.msg or str(error)) from error


# --------------------------------------------------------------------------
# Pure parsers


def _text(value: Any) -> str:
    if isinstance(value, list):
        return str(value[0]) if value else ''
    return str(value)


def _number(value: Any, default: float = 0.0) -> float:
    try:
        return float(_text(value).split(':')[0])
    except (TypeError, ValueError):
        return default


def parse_time(value: Any) -> int:
    """ISO 8601 timestamp from MPD (`2024-01-02T03:04:05Z`) to epoch."""
    try:
        text = _text(value).replace('Z', '+00:00')
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return 0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.UTC)
    return int(parsed.timestamp())


# Each tag name as one string object, shared by every song's tags.
_TAG_NAMES = {name: name for name in MPD_TAGS}


class Interner:
    """Shares equal tag values, and equal tuples of them, between the songs
    of one library read. The songs of an album repeat its artist, album and
    album ID; sharing them saves about a quarter of the memory of a
    library's songs (§4.5)."""

    def __init__(self) -> None:
        self._seen: dict[Any, Any] = {}

    def values(self, values: tuple[str, ...]) -> tuple[str, ...]:
        seen = self._seen
        found = seen.get(values)
        if found is None:
            found = seen[values] = tuple(seen.setdefault(v, v) for v in values)
        return found


def song_from_mpd(
    obj: Mapping[str, Any], interner: Interner | None = None
) -> Song | None:
    uri = obj.get('file')
    if not uri:
        return None
    tags = {}
    for key, value in obj.items():
        name = _TAG_NAMES.get(key)
        if name is None:
            continue
        values = (
            tuple(str(v) for v in value)
            if isinstance(value, list)
            else (str(value),)
        )
        tags[name] = values if interner is None else interner.values(values)
    duration = obj.get('duration', obj.get('time'))
    return Song(
        uri=_text(uri),
        tags=freeze_tags(tags),
        duration=_number(duration),
        prio=int(_number(obj.get('prio'))),
        last_modified=parse_time(obj.get('last-modified', '')),
        added=parse_time(obj.get('added', '')),
    )


def songs_from_mpd(
    objs: Sequence[Mapping[str, Any]], interner: Interner | None = None
) -> tuple[Song, ...]:
    songs = (song_from_mpd(obj, interner) for obj in objs)
    return tuple(s for s in songs if s is not None)


def status_from_mpd(
    status: Mapping[str, Any], current: Mapping[str, Any] | None
) -> Status:
    try:
        state = PlayState(_text(status.get('state', 'stop')))
    except ValueError:
        state = PlayState.STOP
    song_id = status.get('songid')
    duration = status.get('duration')
    if duration is None and 'time' in status:
        # Old MPD: "time: elapsed:total"
        duration = _text(status['time']).partition(':')[2]
    return Status(
        state=state,
        queue_length=int(_number(status.get('playlistlength'))),
        song_id=None if song_id is None else int(_number(song_id)),
        song_uri=_text(current['file'])
        if current and 'file' in current
        else None,
        elapsed=_number(status.get('elapsed')),
        duration=_number(duration),
        crossfade=int(_number(status.get('xfade'))),
    )


def stickers_from_mpd(
    objs: Sequence[Mapping[str, Any]], name: str
) -> Mapping[str, str]:
    """`sticker find` results to uri -> value."""
    result = {}
    for obj in objs:
        uri = obj.get('file')
        sticker_name, sep, value = _text(obj.get('sticker', '')).partition('=')
        if uri and sep and sticker_name == name:
            result[_text(uri)] = value
    return MappingProxyType(result)


def supports_playlist_window(version: str | None) -> bool:
    """`listplaylistinfo NAME START:END` needs MPD 0.24."""
    if not version:
        return False
    try:
        parts = tuple(int(p) for p in version.split('.')[:2])
    except ValueError:
        return False
    return parts >= (0, 24)


# --------------------------------------------------------------------------
# Async wrapper


class MpdIO:
    def __init__(self, client: Any) -> None:
        self.client = client

    async def password(self, password: str) -> None:
        try:
            await self.client.password(password)
        except CommandError as e:
            check_fatal(e)
            raise

    async def restrict_tags(self, tags: frozenset[str] | None) -> None:
        """Ask MPD to send only these tags on this connection (`tagtypes`,
        MPD 0.21); None keeps all. File names, durations and dates are
        always sent."""
        if tags is None:
            return
        try:
            await self.client.tagtypes('clear')
            if tags:
                await self.client.tagtypes('enable', *sorted(tags))
        except CommandError as e:
            check_fatal(e)
            log.info('MPD cannot limit the tags it sends (%s)', e)

    async def status(self) -> Status:
        status = await self.client.status()
        current = (
            await self.client.currentsong() if 'songid' in status else None
        )
        return status_from_mpd(status, current)

    async def queue_songs(self) -> tuple[Song, ...]:
        return songs_from_mpd(await self.client.playlistinfo())

    async def song(self, uri: str) -> Song | None:
        try:
            found = songs_from_mpd(await self.client.lsinfo(uri))
        except CommandError as e:
            check_fatal(e)
            return None
        return found[0] if found else None

    async def search_all(
        self, start: int, end: int, interner: Interner | None = None
    ) -> tuple[Song, ...]:
        """Every song of the database, one window at a time."""
        return songs_from_mpd(
            await self.client.search('file', '', 'window', f'{start}:{end}'),
            interner,
        )

    async def search(
        self, expression: str, start: int, end: int
    ) -> tuple[Song, ...]:
        return songs_from_mpd(
            await self.client.search(expression, 'window', f'{start}:{end}')
        )

    def playlist_window_supported(self) -> bool:
        return supports_playlist_window(self.client.mpd_version)

    async def playlist(
        self, name: str, start: int | None = None, end: int | None = None
    ) -> tuple[Song, ...]:
        if start is None or end is None:
            return songs_from_mpd(await self.client.listplaylistinfo(name))
        return songs_from_mpd(
            await self.client.listplaylistinfo(name, f'{start}:{end}')
        )

    async def stickers(self, name: str) -> Mapping[str, str] | None:
        """All song stickers with this name, or None if MPD has no sticker
        database."""
        try:
            found = await self.client.sticker_find('song', '', name)
        except CommandError as e:
            check_fatal(e)
            log.debug('stickers unavailable: %s', e)
            return None
        return stickers_from_mpd(found, name)

    async def exists(self, uri: str) -> bool:
        """Whether MPD's database has this song. Errors other than fatal
        ones count as "exists", so nothing is dropped by mistake."""
        try:
            return bool(await self.client.find('file', uri))
        except CommandError as e:
            check_fatal(e)
            log.warning('Checking %s failed: %s', uri, e)
            return True

    async def add(self, uri: str) -> bool:
        try:
            await self.client.add(uri)
        except CommandError as e:
            check_fatal(e)
            log.warning('Adding %s failed, skipping it: %s', uri, e)
            return False
        log.info('Jukebox adding song: %s', uri)
        return True

    async def play(self) -> None:
        try:
            await self.client.play()
        except CommandError as e:
            check_fatal(e)
            log.error('Start playing failed: %s', e)

    async def record_play_stickers(self, uri: str, started_at: int) -> None:
        """Like myMPD: playCount + 1 and lastPlayed = song start time."""
        try:
            try:
                count = int(
                    await self.client.sticker_get('song', uri, 'playCount')
                )
            except CommandError as e:
                if e.errno is not FailureResponseCode.NO_EXIST:
                    raise
                count = 0
            except ValueError:
                count = 0
            await self.client.sticker_set(
                'song', uri, 'playCount', str(count + 1)
            )
            await self.client.sticker_set(
                'song', uri, 'lastPlayed', str(started_at)
            )
        except CommandError as e:
            check_fatal(e)
            log.warning('Setting stickers for %s failed: %s', uri, e)
