import errno
import os
import random
import select
import time
import unicodedata
from dataclasses import dataclass

from hidDescriptor import isHidppDescriptor

LOGITECH_VENDOR = "0000046D"
USB_BUS = "0003"
HID_GENERIC = "hid-generic"
LONG_REPORT = 0x11
REPORT_LENGTH = 20
SW_IDS = range(0x08, 0x10)
RECEIVER_ERROR = 0x8F
DEVICE_ERROR = 0xFF
# set and get, short and long register
REGISTER_SUB_IDS = (0x80, 0x81, 0x82, 0x83)
REQUEST_TIMEOUT = 1.0
SHORT_REPORT = 0x10
REPORT_LENGTHS = {SHORT_REPORT: 7, LONG_REPORT: 20}
# unified battery level flags, highest first, since the highest set flag names the level
LEVEL_FLAGS = [(0x08, "full"), (0x04, "good"), (0x02, "low"), (0x01, "critical")]
FEATURE_ROOT = 0x0000
FEATURE_NAME = 0x0005
FEATURE_BATTERY_STATUS = 0x1000
FEATURE_BATTERY_VOLTAGE = 0x1001
FEATURE_UNIFIED_BATTERY = 0x1004
BATTERY_FEATURES = [FEATURE_UNIFIED_BATTERY, FEATURE_BATTERY_STATUS, FEATURE_BATTERY_VOLTAGE]
FEATURE_DEVICE_INFO = 0x0003
# the wireless status feature sends an event each time the device connects, which is how a wake shows when nothing else says so
FEATURE_WIRELESS_STATUS = 0x1D4B
MOUSE_KINDS = (3, 4, 5)
# a sysfs entry removed between the listing and the read, measured on kernfs by removing a cgroup, where an open after the removal gives ENOENT and a read of a file opened before it gives ENODEV
VANISHED_ERRNOS = (errno.ENOENT, errno.ENODEV)

ANSWER = 0
ERROR = 1
TIMEOUT = 2
UNREACHABLE = 3
# HID++ 1.0's busy code, which a receiver sends while the device is there but occupied
BUSY_ERROR = 0x07

FOUND = "mouse"
SKIP = "skip"
UNKNOWN = "unknown"

CONNECTION_NOTIFICATION = 0x41
DEVICE_SLOTS = [1, 2, 3, 4, 5, 6, 0xFF]
PING_TIMEOUT = 0.25
NAME_LIMIT = 64
NAME_CHUNKS = 16
# a whole identify and a whole search are bounded too, since a device picks how slowly it answers each request within them
IDENTIFY_BUDGET = 5.0
SEARCH_BUDGET = 20.0

CHARGING_NAMES = ["discharging", "charging", "charging slowly", "full", "charging error", "pending charge", "unknown"]
# HID++ defines the first five codes, and the last two come from UPower's states and the 0x1001 voltage status
HIDPP_STATUS_COUNT = 5
CHARGING_DISCHARGING = 0
CHARGING_CHARGING = 1
CHARGING_SLOW = 2
CHARGING_FULL = 3
CHARGING_ERROR = 4
CHARGING_PENDING = 5
CHARGING_UNKNOWN = 6
EXTERNAL_POWER = (CHARGING_CHARGING, CHARGING_SLOW, CHARGING_FULL)

EVENT_NONE = 0
EVENT_OTHER = 1
EVENT_BATTERY = 2
EVENT_LINK_DOWN = 3
EVENT_LINK_UP = 4
EVENT_WAKE = 5


@dataclass(frozen=True)
class BatteryFeature:
    deviceIndex: int
    featureId: int
    featureIndex: int
    hasPercent: bool


@dataclass(frozen=True)
class BatteryReading:
    percent: int | None
    charging: int
    millivolts: int | None = None
    level: str | None = None
    # byte 3 of a unified battery status, the external power source as the device sent it, and None where the feature or report has no such byte
    power: int | None = None


@dataclass(frozen=True)
class FoundMouse:
    slot: int
    unitId: str | None
    name: str | None
    feature: BatteryFeature
    reading: BatteryReading | None
    outcome: int = ANSWER
    # the monotonic time the worker got the reading, which a battery event it read later is newer than
    readAt: float | None = None
    # the wireless status feature's index, or None when the device has none or the lookup failed
    wakeIndex: int | None = None
    # whether the device answered the wireless status lookup, since an index of None from a lookup that failed says nothing about the feature
    wakeAnswered: bool = False
    # whether the lookup was sent at all, since an identify that ran out of budget stops before it
    wakeAsked: bool = False


@dataclass(frozen=True)
class SearchResult:
    mice: tuple
    skipped: frozenset
    unknown: frozenset
    # each unknown slot with the request that failed and how, for the log when a slot stays unknown
    reasons: tuple = ()
    # the unknown slots whose ping the receiver answered busy, which had the device there
    busy: frozenset = frozenset()


def readUevent(text):
    fields = {}
    for line in text.splitlines():
        key, separator, value = line.partition("=")
        # a device string carrying a newline would otherwise add lines of its own, and the first line for a key is the kernel's
        if (separator and key not in fields and not any(unicodedata.category(character).startswith("C") for character in value)):
            fields[key] = value
    return fields


def isLogitechGeneric(uevent):
    fields = readUevent(uevent)
    parts = fields.get("HID_ID", "").upper().split(":")
    if (len(parts) != 3 or parts[0] != USB_BUS or parts[1] != LOGITECH_VENDOR):
        return False
    return fields.get("DRIVER") == HID_GENERIC


def isHidppNode(uevent, descriptor):
    return isLogitechGeneric(uevent) and isHidppDescriptor(descriptor)


def findHidppNodes(sysRoot="/sys/class/hidraw", devRoot="/dev", unreadable=None):
    nodes = []
    if (not os.path.isdir(sysRoot)):
        return nodes
    for name in sorted(os.listdir(sysRoot)):
        base = os.path.join(sysRoot, name, "device")
        try:
            with open(os.path.join(base, "uevent"), encoding="utf-8", errors="replace") as f:
                uevent = f.read()
            # another vendor's node is passed over before its descriptor is read, so one a hardened setup keeps from this account can't hold up a receiver
            if (not isLogitechGeneric(uevent)):
                continue
            with open(os.path.join(base, "report_descriptor"), "rb") as f:
                descriptor = f.read()
        except OSError as error:
            # an entry that went away is an unplugged node, while any other failure can't say whether the node is HID++, so a caller that asks gets it back to leave the node as it was
            if (unreadable is not None and error.errno not in VANISHED_ERRNOS):
                unreadable[os.path.join(devRoot, name)] = error
            continue
        if (isHidppNode(uevent, descriptor)):
            nodes.append(os.path.join(devRoot, name))
    return nodes


class HidppNode:
    def __init__(self, fd, onEvent=None):
        self.fd = fd
        self.onEvent = onEvent
        # a random start keeps two programs on one node from moving through the same ids in step
        self.requestCount = random.randrange(len(SW_IDS))
        # a worker that owns the node sets its stop flag and wake pipe here, so a stop ends the request it's waiting on instead of the whole search running out
        self.stopEvent = None
        self.wakeFd = None
        # the code of the last error reply, which the outcome alone doesn't carry, for the log
        self.lastErrorCode = None

    def isStopping(self):
        return self.stopEvent is not None and self.stopEvent.is_set()

    def waitForReport(self, deadline):
        while (not self.isStopping()):
            remaining = deadline - time.monotonic()
            if (remaining <= 0):
                return False
            watched = [self.fd] if self.wakeFd is None else [self.fd, self.wakeFd]
            ready, _, _ = select.select(watched, [], [], remaining)
            if (self.fd in ready):
                return True
            if (not ready):
                return False
            # a wake that isn't a stop is new work, which the worker takes once this request is done, so the wait goes on
            os.read(self.wakeFd, 256)
        return False

    def nextSwId(self):
        # a new software id per request keeps a late reply from answering the next request
        swId = SW_IDS[self.requestCount % len(SW_IDS)]
        self.requestCount += 1
        return swId

    @classmethod
    def open(cls, path, onEvent=None):
        return cls(os.open(path, os.O_RDWR | os.O_NONBLOCK), onEvent)

    def close(self):
        if (self.fd is None):
            return
        os.close(self.fd)
        self.fd = None

    def readReport(self):
        try:
            report = os.read(self.fd, 64)
        except BlockingIOError:
            return None
        if (not report):
            raise OSError("HID++ node closed")
        # a report shorter than its id's full length, or with an id HID++ doesn't use, can't be parsed safely, so it counts as no data
        length = REPORT_LENGTHS.get(report[0])
        if (length is None or len(report) < length):
            return None
        return report

    def writeReport(self, deviceIndex, featureIndex, funcSw, params=b""):
        report = bytes([LONG_REPORT, deviceIndex, featureIndex, funcSw]) + bytes(params)
        os.write(self.fd, report.ljust(REPORT_LENGTH, b"\x00"))

    def requestOutcome(self, deviceIndex, featureIndex, function, params=b"", timeout=None):
        if (timeout is None):
            timeout = REQUEST_TIMEOUT
        # a request its budget can't wait for would only leave a late reply on the node
        if (timeout <= 0 or self.isStopping()):
            return (TIMEOUT, None)
        funcSw = (function << 4) | self.nextSwId()
        self.writeReport(deviceIndex, featureIndex, funcSw, params)
        deadline = time.monotonic() + timeout
        while (True):
            if (not self.waitForReport(deadline)):
                return (TIMEOUT, None)
            reply = self.readReport()
            if (reply is None):
                continue
            if (len(reply) >= 5 and reply[1] == deviceIndex):
                if (reply[2] in (RECEIVER_ERROR, DEVICE_ERROR) and reply[3] == featureIndex and reply[4] == funcSw):
                    self.lastErrorCode = reply[5] if len(reply) > 5 else None
                    # a receiver error means it couldn't reach the device, except for busy, where the device is there
                    if (reply[2] == RECEIVER_ERROR and reply[5] != BUSY_ERROR):
                        return (UNREACHABLE, None)
                    return (ERROR, None)
                if (reply[2] == featureIndex and reply[3] == funcSw):
                    return (ANSWER, reply[4:])
            if (self.onEvent is not None):
                self.onEvent(reply)

    def request(self, deviceIndex, featureIndex, function, params=b"", timeout=None):
        kind, reply = self.requestOutcome(deviceIndex, featureIndex, function, params, timeout)
        return reply


def timeLeft(deadline):
    # None keeps the per-request default, and a spent budget gives a timeout the request returns on at once
    if (deadline is None):
        return None
    return min(REQUEST_TIMEOUT, deadline - time.monotonic())


def getFeatureIndex(node, deviceIndex, featureId, deadline=None):
    reply = node.request(deviceIndex, FEATURE_ROOT, 0, bytes([featureId >> 8, featureId & 0xFF]), timeout=timeLeft(deadline))
    if (reply is None or reply[0] == 0):
        return None
    return reply[0]


def readName(node, deviceIndex, deadline=None):
    featureIndex = getFeatureIndex(node, deviceIndex, FEATURE_NAME, deadline)
    if (featureIndex is None):
        return None
    reply = node.request(deviceIndex, featureIndex, 0, timeout=timeLeft(deadline))
    if (reply is None):
        return None
    length = min(reply[0], NAME_LIMIT)
    name = b""
    # a long report carries 16 name bytes, so this many chunks covers any name a device can declare, and a device answering with short reports stops here instead of driving one request per 3 bytes
    for _ in range(NAME_CHUNKS):
        if (len(name) >= length):
            break
        reply = node.request(deviceIndex, featureIndex, 1, bytes([len(name)]), timeout=timeLeft(deadline))
        if (reply is None):
            return None
        chunk = reply[:length - len(name)]
        if (not chunk):
            return None
        name += chunk
    return cleanText(name.decode("utf-8", "replace"))


def lookupFeature(node, deviceIndex, featureId, deadline=None):
    kind, reply = node.requestOutcome(deviceIndex, FEATURE_ROOT, 0, bytes([featureId >> 8, featureId & 0xFF]), timeout=timeLeft(deadline))
    if (kind != ANSWER):
        return (kind, None)
    return (ANSWER, reply[0])


def readDeviceType(node, deviceIndex, deadline=None):
    kind, nameIndex = lookupFeature(node, deviceIndex, FEATURE_NAME, deadline)
    if (kind != ANSWER or nameIndex == 0):
        return (kind, None)
    kind, reply = node.requestOutcome(deviceIndex, nameIndex, 2, timeout=timeLeft(deadline))
    if (kind != ANSWER):
        return (kind, None)
    return (ANSWER, reply[0])


def findBattery(node, deviceIndex, deadline=None):
    for featureId in BATTERY_FEATURES:
        kind, featureIndex = lookupFeature(node, deviceIndex, featureId, deadline)
        if (kind != ANSWER):
            return (kind, None)
        if (featureIndex == 0):
            continue
        hasPercent = (featureId == FEATURE_BATTERY_STATUS)
        if (featureId == FEATURE_UNIFIED_BATTERY):
            kind, capabilities = node.requestOutcome(deviceIndex, featureIndex, 0, timeout=timeLeft(deadline))
            if (kind != ANSWER):
                return (kind, None)
            # bit 1 of the capability flags says whether the device reports a percentage
            hasPercent = (capabilities[1] & 0x02) != 0
        return (ANSWER, BatteryFeature(deviceIndex, featureId, featureIndex, hasPercent))
    return (ANSWER, None)


def readUnitId(node, deviceIndex, deadline=None):
    kind, infoIndex = lookupFeature(node, deviceIndex, FEATURE_DEVICE_INFO, deadline)
    if (kind != ANSWER or infoIndex == 0):
        return (kind, None)
    kind, reply = node.requestOutcome(deviceIndex, infoIndex, 0, timeout=timeLeft(deadline))
    if (kind != ANSWER):
        return (kind, None)
    # a short report leaves fewer than the four bytes a unit id needs, and a truncated one would collide with another mouse's
    if (len(reply) < 5):
        return (ANSWER, None)
    unitId = reply[1:5].hex()
    return (ANSWER, None if unitId == "00000000" else unitId)


def pingSlots(node, slots=None, timeout=None, busy=None):
    # every ping goes out before any answer is read, so silent slots cost one wait in total
    if (slots is None):
        slots = DEVICE_SLOTS
    if (timeout is None):
        timeout = PING_TIMEOUT
    if (node.isStopping()):
        return []
    pending = {}
    for slot in slots:
        funcSw = (1 << 4) | node.nextSwId()
        node.writeReport(slot, FEATURE_ROOT, funcSw, bytes([0, 0, 0xAA]))
        pending[(slot, funcSw)] = slot
    answered = []
    deadline = time.monotonic() + timeout
    while (pending):
        if (not node.waitForReport(deadline)):
            break
        report = node.readReport()
        if (report is None):
            continue
        if (len(report) >= 5 and report[2] in (RECEIVER_ERROR, DEVICE_ERROR) and report[3] == FEATURE_ROOT and (report[1], report[4]) in pending):
            slot = pending.pop((report[1], report[4]))
            # a busy receiver had the device there and couldn't pass the ping on, so the slot is looked at again instead of taken as empty
            if (busy is not None and report[2] == RECEIVER_ERROR and len(report) >= 6 and report[5] == BUSY_ERROR):
                busy.add(slot)
            continue
        if (len(report) >= 7 and report[2] == FEATURE_ROOT and (report[1], report[3]) in pending and report[6] == 0xAA):
            answered.append(pending.pop((report[1], report[3])))
            continue
        if (node.onEvent is not None):
            node.onEvent(report)
    return sorted(answered)


def failureText(node, request, kind):
    if (kind == TIMEOUT):
        return "the " + request + " request got no answer in time"
    code = "" if node.lastErrorCode is None else " 0x" + format(node.lastErrorCode, "02x")
    if (kind == UNREACHABLE):
        return "the receiver couldn't reach the device for the " + request + " request (error" + code + ")"
    return "the " + request + " request answered with error" + code


def identifySlot(node, slot, deadline=None):
    if (deadline is None):
        deadline = time.monotonic() + IDENTIFY_BUDGET
    kind, deviceType = readDeviceType(node, slot, deadline)
    if (kind != ANSWER):
        return (UNKNOWN, failureText(node, "device type", kind))
    if (deviceType not in MOUSE_KINDS):
        return (SKIP, None)
    kind, feature = findBattery(node, slot, deadline)
    if (kind != ANSWER):
        return (UNKNOWN, failureText(node, "battery feature", kind))
    if (feature is None):
        return (SKIP, None)
    kind, unitId = readUnitId(node, slot, deadline)
    if (kind != ANSWER):
        return (UNKNOWN, failureText(node, "unit id", kind))
    # the battery goes first, since a device decides how slowly it answers each name chunk and the reading is what the identify is for
    outcome, reading = readBattery(node, feature, deadline)
    readAt = time.monotonic()
    # a read cut off by the budget says the identify ran out of time, not that the mouse went quiet, so the mouse is kept and read again later as one that answered with an error
    if (outcome == TIMEOUT and time.monotonic() >= deadline):
        return (FOUND, FoundMouse(slot, unitId, None, feature, None, ERROR))
    wakeAnswered, wakeIndex = findWakeIndex(node, slot, deadline)
    name = readName(node, slot, deadline)
    return (FOUND, FoundMouse(slot, unitId, name, feature, reading, outcome, readAt, wakeIndex, wakeAnswered, wakeAsked=True))


def findWakeIndex(node, deviceIndex, deadline=None):
    # a lookup that fails is told apart from a device without the feature, and it doesn't fail the identify
    kind, featureIndex = lookupFeature(node, deviceIndex, FEATURE_WIRELESS_STATUS, deadline)
    if (kind != ANSWER):
        return (False, None)
    return (True, featureIndex or None)


def searchNode(node, skipped=frozenset(), pingTimeout=None, deadline=None):
    if (deadline is None):
        deadline = time.monotonic() + SEARCH_BUDGET
    mice = []
    newSkipped = set()
    busy = set()
    answered = pingSlots(node, [slot for slot in DEVICE_SLOTS if slot not in skipped], pingTimeout, busy=busy)
    unknown = set(busy)
    reasons = {slot: "the receiver was busy when it was pinged" for slot in busy}
    for slot in answered:
        # one slot's budget can't eat the whole search, and a search that runs out leaves the rest unknown so they're looked at again
        outcome, found = identifySlot(node, slot, min(deadline, time.monotonic() + IDENTIFY_BUDGET))
        if (outcome == FOUND):
            mice.append(found)
        elif (outcome == SKIP):
            newSkipped.add(slot)
        else:
            unknown.add(slot)
            reasons[slot] = found
    return SearchResult(tuple(mice), frozenset(newSkipped), frozenset(unknown), tuple(sorted(reasons.items())), frozenset(busy))


def statusCharging(status):
    # battery status (0x1000) codes mapped onto the unified battery ones
    if (status == 0):
        return CHARGING_DISCHARGING
    if (status in (1, 2)):
        return CHARGING_CHARGING
    if (status == 3):
        return CHARGING_FULL
    if (status == 4):
        return CHARGING_SLOW
    return CHARGING_ERROR


def voltageCharging(flags):
    # bit 7 means external power, and the low 3 bits then give the charge state
    if (not (flags & 0x80)):
        return CHARGING_DISCHARGING
    state = flags & 0x07
    # as in the kernel's hidpp20_battery_map_status_voltage, where 2 is plugged in but not charging
    if (state == 0):
        return CHARGING_CHARGING
    if (state == 1):
        return CHARGING_FULL
    if (state == 2):
        return CHARGING_PENDING
    return CHARGING_UNKNOWN


def parseBatteryStatus(level, status):
    # as in the kernel's hidpp20_batterylevel_map_status_capacity, a level of 0 means unknown outside discharging, and a full charge means 100
    if (status == 3):
        return BatteryReading(100, statusCharging(status))
    if (level == 0 and status != 0):
        return BatteryReading(None, statusCharging(status))
    return BatteryReading(min(level, 100), statusCharging(status))


def unifiedLevelName(flags):
    for flag, name in LEVEL_FLAGS:
        if (flags & flag):
            return name
    return None


def parseUnifiedStatus(params, hasPercent):
    charging = params[2] if params[2] < HIDPP_STATUS_COUNT else CHARGING_ERROR
    # a short report holds only three parameter bytes, so the power byte isn't there to read
    power = params[3] if len(params) > 3 else None
    if (hasPercent):
        return BatteryReading(min(params[0], 100), charging, power=power)
    return BatteryReading(None, charging, level=unifiedLevelName(params[1]), power=power)


def readBattery(node, feature, deadline=None):
    function = 1 if feature.featureId == FEATURE_UNIFIED_BATTERY else 0
    kind, reply = node.requestOutcome(feature.deviceIndex, feature.featureIndex, function, timeout=timeLeft(deadline))
    if (kind != ANSWER):
        return (kind, None)
    if (feature.featureId == FEATURE_UNIFIED_BATTERY):
        return (ANSWER, parseUnifiedStatus(reply, feature.hasPercent))
    if (feature.featureId == FEATURE_BATTERY_STATUS):
        return (ANSWER, parseBatteryStatus(reply[0], reply[2]))
    return (ANSWER, BatteryReading(None, voltageCharging(reply[2]), (reply[0] << 8) | reply[1]))


def isReply(report):
    # the device sends its own events with software id 0, so anything else answers some program's request
    if (len(report) < 5):
        return False
    # HID++ 1.0 register access carries no software id, and a device never sends a register reply or its error on its own, the same call Solaar's make_notification makes
    if (report[2] in REGISTER_SUB_IDS):
        return True
    if (report[2] in (RECEIVER_ERROR, DEVICE_ERROR)):
        return report[3] in REGISTER_SUB_IDS or (report[4] & 0x0F) != 0
    if (report[2] == CONNECTION_NOTIFICATION):
        return False
    return (report[3] & 0x0F) != 0


def parseEvent(report, feature, wakeIndex=None):
    if (len(report) < 5 or report[1] != feature.deviceIndex):
        return (EVENT_NONE, None)
    if (isReply(report)):
        return (EVENT_NONE, None)
    if (report[2] == CONNECTION_NOTIFICATION):
        # HID++ 1.0 connection notice, bit 6 of the device info byte means the link is down
        if (report[4] & 0x40):
            return (EVENT_LINK_DOWN, None)
        return (EVENT_LINK_UP, None)
    # the device sends a wireless status event with function 0 and software id 0 each time it connects, waking included
    if (wakeIndex is not None and report[2] == wakeIndex and report[3] == 0x00):
        return (EVENT_WAKE, None)
    # a feature event has function 0 and software id 0, since the device sent it on its own
    if (report[2] == feature.featureIndex and report[3] == 0x00 and len(report) >= 7):
        if (feature.featureId == FEATURE_UNIFIED_BATTERY):
            return (EVENT_BATTERY, parseUnifiedStatus(report[4:], feature.hasPercent))
        if (feature.featureId == FEATURE_BATTERY_STATUS):
            return (EVENT_BATTERY, parseBatteryStatus(report[4], report[6]))
        if (feature.featureId == FEATURE_BATTERY_VOLTAGE):
            return (EVENT_BATTERY, BatteryReading(None, voltageCharging(report[6]), (report[4] << 8) | report[5]))
    return (EVENT_OTHER, None)


def chargingName(code):
    if (0 <= code < len(CHARGING_NAMES)):
        return CHARGING_NAMES[code]
    return "status " + str(code)


# a rough level has no percent, so charts draw it at a fixed height
LEVEL_HEIGHTS = {"full": 100, "high": 85, "good": 70, "normal": 55, "low": 25, "critical": 10}
# low and critical stand at the two warning lines, so a mouse that only says it's low gets the low warning and a red icon
ROUGH_WARNING_PERCENTS = {"low": 10, "critical": 5}
# hid-logitech-hidpp's hidpp20_map_battery_capacity, from 100% down to 1%, which the kernel itself says won't fit every battery
VOLTAGE_CURVE = (
    4186, 4156, 4143, 4133, 4122, 4113, 4103, 4094, 4086, 4075,
    4067, 4059, 4051, 4043, 4035, 4027, 4019, 4011, 4003, 3997,
    3989, 3983, 3976, 3969, 3961, 3955, 3949, 3942, 3935, 3929,
    3922, 3916, 3909, 3902, 3896, 3890, 3883, 3877, 3870, 3865,
    3859, 3853, 3848, 3842, 3837, 3833, 3828, 3824, 3819, 3815,
    3811, 3808, 3804, 3800, 3797, 3793, 3790, 3787, 3784, 3781,
    3778, 3775, 3772, 3770, 3767, 3764, 3762, 3759, 3757, 3754,
    3751, 3748, 3744, 3741, 3737, 3734, 3730, 3726, 3724, 3720,
    3717, 3714, 3710, 3706, 3702, 3697, 3693, 3688, 3683, 3677,
    3671, 3666, 3662, 3658, 3654, 3646, 3633, 3612, 3579, 3537,
)


def estimatedPercent(reading):
    # a mouse that gives only a rough level or a voltage still needs a fill and its warnings
    if (reading.percent is not None):
        return reading.percent
    if (reading.level is not None):
        return ROUGH_WARNING_PERCENTS.get(reading.level, LEVEL_HEIGHTS.get(reading.level))
    if (reading.millivolts is not None):
        return next((len(VOLTAGE_CURVE) - index for index, millivolts in enumerate(VOLTAGE_CURVE) if reading.millivolts >= millivolts), 0)
    return None


def levelText(reading):
    if (reading.percent is not None):
        return str(reading.percent) + "%"
    if (reading.millivolts is not None):
        return str(reading.millivolts) + " mV"
    if (reading.level is not None):
        return reading.level
    return "unknown level"


def describeReading(reading):
    return levelText(reading) + ", " + chargingName(reading.charging)


def cleanText(text):
    # device strings reach the menu, notices, and the terminal, so control characters such as an escape are dropped, and so are the line and paragraph separators a host may break a line at
    if (text is None):
        return None
    return "".join(character for character in text if not unicodedata.category(character).startswith("C") and unicodedata.category(character) not in ("Zl", "Zp")).strip()


def escapedText(text):
    # a key has to stay the device's own text, so a log line shows each character cleanText would drop as an escape instead, and a backslash doubled so a real escape can't be faked
    return "".join(character.encode("unicode_escape").decode("ascii") if (character == "\\" or unicodedata.category(character).startswith("C") or unicodedata.category(character) in ("Zl", "Zp")) else character for character in text)
