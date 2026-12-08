import json
import math
from dataclasses import dataclass

import hidpp

SERVICE_NAME = "io.github.kymotsujason.LogitechMouseBattery"
OBJECT_PATH = "/io/github/kymotsujason/LogitechMouseBattery"
INTERFACE = "io.github.kymotsujason.LogitechMouseBattery1"
# the errors a ReadAll gets when its account's budget is spent, and when the bus can't say which account sent it
READ_ALL_LIMITED = "org.freedesktop.DBus.Error.LimitsExceeded"
CALLER_UNKNOWN = "io.github.kymotsujason.LogitechMouseBattery1.Error.UnknownCaller"
HISTORY_UNAVAILABLE = "io.github.kymotsujason.LogitechMouseBattery1.Error.HistoryUnavailable"
# a 1.1.1 service answers a method it doesn't have with the first, and a bus still on the 1.1.1 policy turns it away with the second
UNKNOWN_METHOD = "org.freedesktop.DBus.Error.UnknownMethod"
ACCESS_DENIED = "org.freedesktop.DBus.Error.AccessDenied"
# an account whose reads ran out has one again after this long, which the tray waits before asking again
READ_ALL_REFILL_SECONDS = 30
# a person tapping through the six ranges spends a call on each, so GetLevels gets a larger burst that refills faster
LEVELS_BURST = 10
LEVELS_REFILL_SECONDS = 5
INVALID_ARGS = "org.freedesktop.DBus.Error.InvalidArgs"
# an export copies the whole history, so an account gets two at once and then one a minute
EXPORT_BURST = 2
EXPORT_REFILL_SECONDS = 60
EXPORT_FAILED = "io.github.kymotsujason.LogitechMouseBattery1.Error.ExportFailed"
# the longest key is a UPower object path, near 60 characters, and a reply echoes the key, so anything far past that is refused
MAX_KEY_LENGTH = 256
STATE_VERSION = 1
STATE_KEYS = ("version", "busy", "searching", "nodes", "deniedPaths", "mice")
ENTRY_KEYS = ("key", "pathKey", "name", "source", "percent", "charging", "millivolts", "level", "asleep", "lastRead", "wokeAt")


@dataclass(frozen=True)
class ServiceEntry:
    key: str
    pathKey: bool
    name: str | None
    source: str
    reading: hidpp.BatteryReading | None
    asleep: bool
    lastRead: float | None
    wokeAt: float | None
    # these came in 1.2.0, so a state from a 1.1.1 service leaves them at these defaults
    reportsItself: bool = False
    wakeSupport: bool = False
    historyRevision: int = 0


@dataclass(frozen=True)
class ServiceState:
    busy: bool
    searching: bool
    nodes: tuple
    deniedPaths: tuple
    mice: tuple


def wholeSeconds(stamp):
    # a repeated reading in the same second then encodes the same, so the service doesn't send it again
    return None if stamp is None else math.floor(stamp)


def entryFields(mouse):
    reading = mouse.reading
    return {
        "key": mouse.key,
        "pathKey": mouse.pathKey,
        "name": mouse.name,
        "source": mouse.nodePath,
        "percent": None if reading is None else reading.percent,
        "charging": None if reading is None else reading.charging,
        "millivolts": None if reading is None else reading.millivolts,
        "level": None if reading is None else reading.level,
        "asleep": mouse.asleep,
        "lastRead": wholeSeconds(mouse.lastRead),
        "wokeAt": wholeSeconds(mouse.wokeAt),
        "power": None if reading is None else reading.power,
        "reportsItself": mouse.reportsItself,
        "wakeSupport": mouse.wakeIndex is not None,
        "historyRevision": mouse.historyRevision,
    }


def encodeState(receiverList):
    # sorted keys and lists make two equal states the same string, which is how the service tells whether anything changed
    fields = {
        "version": STATE_VERSION,
        "busy": receiverList.isBusy(),
        "searching": receiverList.isSearching(),
        "nodes": sorted(receiverList.nodes),
        "deniedPaths": sorted(receiverList.denied),
        "mice": sorted((entryFields(mouse) for mouse in receiverList.mice), key=lambda entry: entry["key"]),
    }
    return json.dumps(fields, sort_keys=True)


def isStamp(value):
    if (value is None):
        return True
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def isCount(value):
    return isinstance(value, int) and not isinstance(value, bool)


def isPathList(value):
    return isinstance(value, list) and all(isinstance(path, str) for path in value)


def isReading(fields):
    # a reading reaches comparisons and the icon inside Qt slots, so a field of the wrong type turns the state away instead of raising there
    if (not isCount(fields["charging"])):
        return False
    if (not all(fields[key] is None or isCount(fields[key]) for key in ("percent", "millivolts"))):
        return False
    return fields["level"] is None or isinstance(fields["level"], str)


def decodeEntry(fields):
    if (not isinstance(fields, dict) or any(key not in fields for key in ENTRY_KEYS)):
        return None
    if (not isinstance(fields["key"], str) or not isinstance(fields["source"], str)):
        return None
    if (not isStamp(fields["lastRead"]) or not isStamp(fields["wokeAt"])):
        return None
    if (not isinstance(fields["pathKey"], bool) or not isinstance(fields["asleep"], bool)):
        return None
    if (fields["name"] is not None and not isinstance(fields["name"], str)):
        return None
    reading = None
    if (fields["charging"] is not None):
        if (not isReading(fields)):
            return None
        power = fields.get("power")
        reading = hidpp.BatteryReading(fields["percent"], fields["charging"], fields["millivolts"], fields["level"], power if isCount(power) else None)
    revision = fields.get("historyRevision")
    return ServiceEntry(fields["key"], fields["pathKey"], fields["name"], fields["source"], reading, fields["asleep"], fields["lastRead"], fields["wokeAt"], fields.get("reportsItself") is True, fields.get("wakeSupport") is True, revision if isCount(revision) else 0)


def decodeState(text):
    try:
        fields = json.loads(text)
    except (TypeError, ValueError):
        return None
    if (not isinstance(fields, dict) or any(key not in fields for key in STATE_KEYS)):
        return None
    version = fields["version"]
    if (isinstance(version, bool) or version != STATE_VERSION):
        return None
    if (not isPathList(fields["nodes"]) or not isPathList(fields["deniedPaths"]) or not isinstance(fields["mice"], list)):
        return None
    if (not isinstance(fields["busy"], bool) or not isinstance(fields["searching"], bool)):
        return None
    mice = tuple(decodeEntry(entry) for entry in fields["mice"])
    if (None in mice):
        return None
    return ServiceState(fields["busy"], fields["searching"], tuple(fields["nodes"]), tuple(fields["deniedPaths"]), mice)
