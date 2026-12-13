import bisect
import contextlib
import copy
import json
import math
import os
import sqlite3
import statistics
import time
import urllib.parse
from collections import Counter, deque
from dataclasses import dataclass, field, replace

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

import hidpp
from exceptionHooks import printLine

FILE_NAME = "history.sqlite3"
# corruption found during a run leaves this beside the database, so the next start runs the full check, since quick_check doesn't compare indexes with their tables
INTEGRITY_FLAG = "history.check-integrity"
SCHEMA_VERSION = 1
# raise this when a release changes how sessions or steps are worked out from the readings, so a history saved under the old rules is brought up to the new ones at its next open, which rebuildMouse does by editing the saved sessions, so it has to learn each new change
RULES_VERSION = 1
OPEN_RETRY_SECONDS = 600
# a history that turns corrupt this often in one run is left closed until the next start, so a failing disk can't fill the folder with broken copies
CORRUPT_REOPENS = 3
HOLD_SECONDS = 10
# the hold already keeps a change of percent alone to one row per 10 s, so this only bites on codes, power, and markers that flood in
WRITE_BURST = 30
WRITE_REFILL_SECONDS = HOLD_SECONDS
# the rows memory keeps for a mouse while the history can't take them, which bounds both the memory and the one transaction that saves them
UNSAVED_ROWS = 1000
# measured on the X3 on 2026-10-09: one cable charge rose a point every few seconds for about a minute before it settled, and a full reading on going from the cable to the pad counted down to the real level within about 20 s
CHARGE_SETTLE_SECONDS = 2 * 60
DISCHARGE_SETTLE_SECONDS = 60
# after a charge the X3's reading kept falling a point every few minutes for 5 to 10 minutes before each point took over half an hour (2026-10-09), so a discharge's drops are measured only after this
DISCHARGE_MEASURE_SECONDS = 30 * 60
# a month's drain figure from the X3's first three measured drops said 12 hours a charge, so a figure waits for this many
MONTH_DRAIN_STEPS = 5
# a mouse's row in mice is made the first time it's seen, so a device that names a new unit id at each identify would add one a second without a limit of its own
NEW_MICE_BURST = 10
NEW_MICE_REFILL_SECONDS = 5 * 60
# a run that ends without its gap rows leaves at most this much of a mouse's old level standing, while an idle machine syncs the heartbeat to the disk only this often
HEARTBEAT_SECONDS = 5 * 60
# the wall clock moves against the boot clock only when it's set or slewed, so a move of more than this between two looks moves the rows this run saved along with it, while the slow drift of a normal slew stays under it
CLOCK_STEP_SECONDS = 2
# the probe saw a wake's battery event come with or after its wireless status event, but only on two wakes, so a reading this close before a wake counts as part of it
WAKE_SET_SECONDS = 2
# a friend's PRO X Wireless woke 5 to 8 points higher after a rest and lost half of it within 6 minutes after 9 of 10 rests, while their MX Master 3S did within 22 minutes on 6 of 8 (2026-12-08), so a rise across a rest that falls back this soon was the battery recovering, not a charge
REBOUND_SECONDS = 30 * 60
REBOUND_ROUNDING = 1e-6
CHARGE_RISE = 5
# that MX Master 3S reports in steps of 5 and often woke a step higher, so a mouse whose readings have all been in fives needs two steps
COARSE_CHARGE_RISE = 10
COARSE_READINGS = 100
COARSE_STEP = 5
# a mouse whose newest drops have all gone from one five to the next reports in steps of 5, while a finer mouse's drops of a point or two can't
COARSE_DROPS = 4
# that MX Master 3S held a step across an overnight gap 18 times, each slower than the steps with no gap, which looks like the computer was off and not like use elsewhere, while a step with only seconds watched around a gap can't say how long it took
COARSE_WATCHED_SECONDS = 60 * 60
# a coarse mouse's chart reaches this far back for the step it was already in when the range starts
SMOOTH_LOOKBACK_SECONDS = 14 * 24 * 60 * 60
MILLIVOLT_STEP = 20
REPORTS_ITSELF_AFTER_SECONDS = 60
# how long UPower waits at the start before it claims a key or takes one from HID++, which gives the HID++ search time to find its mice
STARTUP_WAIT_SECONDS = 60
CLEAR_POINTS = 2
CORRUPTION_CODES = (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)
FAILED_OPEN = "open"
FAILED_SAVE = "save"
FAILED_UPDATE = "update"
FAILED_READ = "read"
FAILED_EXPORT = "export"
FAILED_BUDGET = "budget "
FAILED_NEW_MICE = "new mice"

ORIGIN_EVENT = 0
ORIGIN_READ = 1
ORIGIN_WAKE = 2
ORIGIN_ASLEEP = 3
ORIGIN_GAP = 4
ORIGIN_UPOWER = 5
READING_ORIGINS = (ORIGIN_EVENT, ORIGIN_READ, ORIGIN_UPOWER)
MARKER_ORIGINS = (ORIGIN_WAKE, ORIGIN_ASLEEP, ORIGIN_GAP)
SOURCE_HIDPP = "hidpp"
SOURCE_UPOWER = "upower"
# the source of the newest reading saved in the second a session started, which is the reading that started it unless another session started in that second too
SESSION_START_SOURCE = "(select case when readings.origin = " + str(ORIGIN_UPOWER) + " then '" + SOURCE_UPOWER + "' else '" + SOURCE_HIDPP + "' end from readings where readings.mouseId = sessions.mouseId and readings.at = sessions.startAt and readings.origin in (" + ", ".join(str(origin) for origin in READING_ORIGINS) + ") order by readings.seq desc limit 1)"
EVENT_READING = "reading"
EVENT_QUIET = "quiet"
EVENT_MARKER = "marker"
EVENT_FLAG = "flag"
# a source that hasn't made a flag call this run, apart from None, a call that didn't answer
UNSET = object()

DISCHARGE = 0
CHARGE = 1
CHARGING_CODES = (hidpp.CHARGING_CHARGING, hidpp.CHARGING_SLOW)
HISTORY_VERSION = 1
# a drop belongs to the bucket its start falls in, 80 to 71 down to 30 to 21, and has to end at 20 or above
DRAIN_BUCKETS = (80, 70, 60, 50, 40, 30)
# a rise belongs to the bucket its start falls in, 20 to 29 up to 70 to 79, and has to end at 80 or below
CHARGE_BUCKETS = (20, 30, 40, 50, 60, 70)
SESSION_STEPS = 3
LARGE_SESSION_STEPS = 1
# the newest rises a large step mouse's charge profile is built from, which is a few dozen charges of 5 point rises
PROFILE_RISES = 500
BASELINE_SESSIONS = 20
WINDOW_SESSIONS = 20
WINDOWS = 3
# the early check compares smaller groups, so it's ready after about a dozen charges instead of 42, and health.py gives it wider lines
EARLY_BASELINE_SESSIONS = 5
EARLY_WINDOW_SESSIONS = 5
LARGE_STEP = 5
LARGE_STEP_COUNT = 20
# a large step mouse's discharge shorter than this is a few steps long, and each end can be off by most of a step
ESTIMATE_POINTS = 30
SESSION_DAYS = 90
SESSION_LIMIT = 500
SLOTS = 84
SLOT_SECONDS = 2 * 60 * 60
# each range's slot count and length, where None is a calendar month
LEVEL_RANGES = {"day": (48, 30 * 60), "week": (SLOTS, SLOT_SECONDS), "month": (60, 12 * 60 * 60), "halfYear": (26, 7 * 24 * 60 * 60), "year": (52, 7 * 24 * 60 * 60), "all": (120, None)}
# a long slot's level at its end says little, so these hold the lowest and highest level in each slot
SPAN_RANGES = ("halfYear", "year", "all")
LEVELS_VERSION = 1
# a reading's height on the chart, which is its percent, or its rough level's height, or its millivolts for a mouse that reports only voltage
VALUE_SQL = "coalesce(percent, case level " + " ".join("when '" + name + "' then " + str(height) for name, height in hidpp.LEVEL_HEIGHTS.items()) + " end, millivolts)"
SESSION_COLUMNS = ("kind", "startAt", "endAt", "startPercent", "endPercent", "power", "readingCount", "slowCount", "errorCount", "inferred")
# a mouse's last reading from at to millivolts, its last power, what its open session's own row doesn't hold, and its newest row of any kind
TRACK_COLUMNS = ("session", "readingCount", "at", "origin", "percent", "level", "charging", "power", "millivolts", "lastPower", "lastPercent", "lowest", "powers", "newestAt", "newestOrigin")

SCHEMA = (
    "create table mice (id integer primary key, key text not null unique, name text, source text not null, firstSeen integer not null, reportsItselfSince integer, wakeSupport integer not null default 0)",
    "create table readings (mouseId integer not null, at integer not null, seq integer not null, percent integer, level text, charging integer, power integer, millivolts integer, origin integer not null, primary key (mouseId, at, seq)) without rowid",
    # session isn't in the spec's column list, and it's what lets a bucket take one figure per session without joining on time ranges
    "create table steps (mouseId integer not null, kind integer not null, at integer not null, seq integer not null, minutesPerPercent real not null, fromPercent integer not null, toPercent integer not null, power integer, unbroken integer not null, session integer not null, primary key (mouseId, kind, at, seq)) without rowid",
    "create table sessions (id integer primary key, mouseId integer not null, kind integer not null, startAt integer not null, endAt integer, startPercent integer, endPercent integer, power integer, readingCount integer not null, slowCount integer not null, errorCount integer not null, inferred integer not null)",
    "create index sessionsByMouse on sessions (mouseId, startAt)",
)


class CorruptHistory(sqlite3.DatabaseError):
    # quick_check reports corruption as rows instead of raising, so it's turned into this
    pass


def rebuildBackup():
    # each rules version keeps its own copy, so a later rebuild can't write over the only history from before an earlier one
    return FILE_NAME + ".before-rebuild-" + str(RULES_VERSION)


def checkCopy(path, db):
    # a copy that fails its check is a reason to wait, never a sign the history itself is corrupt
    expected = [db.execute("select count(*) from " + table).fetchone()[0] for table in ("sessions", "readings")]
    # read only, so a copy that's gone fails instead of coming back as a new empty database
    uri = "file:" + urllib.parse.quote(os.path.abspath(path)) + "?mode=ro"
    try:
        copied = sqlite3.connect(uri, uri=True)
        try:
            found = copied.execute("pragma quick_check").fetchall()
            counted = [copied.execute("select count(*) from " + table).fetchone()[0] for table in ("sessions", "readings")] if found == [("ok",)] else None
        finally:
            copied.close()
            # a read only connection can't take away the write log files it opened beside a copy in write ahead mode
            for extension in ("-wal", "-shm"):
                try:
                    os.remove(path + extension)
                except OSError:
                    pass
    except sqlite3.Error as error:
        reason = describe(error)
        if (str(error) and str(error) != reason):
            reason += ", " + str(error)
        return "the copy didn't pass its check: " + reason
    if (found != [("ok",)]):
        return "the copy didn't pass its check: " + checkDetail(found)
    if (counted != expected):
        return "the copy didn't pass its check: it holds " + str(counted[0]) + " sessions and " + str(counted[1]) + " readings, while the history holds " + str(expected[0]) + " and " + str(expected[1])
    return None


def checkDetail(found):
    # quick_check heads its findings with the database's name, and the first line after that says what's wrong
    lines = [line for row in found for line in str(row[0]).splitlines() if line.strip()]
    details = [line for line in lines if not line.startswith("*** in database")]
    if (details):
        return details[0][:200]
    return lines[0][:200] if lines else "no answer"


def chargesOn(key, count):
    return hidpp.escapedText(key) + " (" + str(count) + (" charge" if count == 1 else " charges") + ")"


def isCorruption(error):
    if (isinstance(error, CorruptHistory)):
        return True
    # Python's own sqlite3 errors, such as one on a closed connection, carry no code
    code = getattr(error, "sqlite_errorcode", None)
    return code is not None and (code & 0xFF) in CORRUPTION_CODES


def describe(error):
    return getattr(error, "sqlite_errorname", None) or str(error) or type(error).__name__


@dataclass(frozen=True)
class Row:
    at: int
    origin: int
    percent: int | None = None
    level: str | None = None
    charging: int | None = None
    power: int | None = None
    millivolts: int | None = None
    # the monotonic moment a row came in, which the wake set and the hold count from, so a wall clock that steps back can't hold them up
    arrived: float | None = field(default=None, compare=False)
    # the boot clock when the row came in, which counts suspend as the wall clock does but never jumps when the wall clock is set, so a length inside one run comes from it
    elapsed: float | None = field(default=None, compare=False)
    # the wake flag its source had sent when the row came, so a row saved later is judged with what was known then
    wakeFlag: object = field(default=UNSET, compare=False)


def readingRow(reading, origin, at, arrived, elapsed):
    return Row(int(at), origin, reading.percent, reading.level, reading.charging, reading.power, reading.millivolts, arrived, elapsed)


def sourceOf(origin):
    if (origin == ORIGIN_UPOWER):
        return SOURCE_UPOWER
    if (origin in (ORIGIN_EVENT, ORIGIN_READ)):
        return SOURCE_HIDPP
    return None


def otherSource(source):
    return SOURCE_UPOWER if source == SOURCE_HIDPP else SOURCE_HIDPP


def secondsBetween(startAt, startElapsed, endAt, endElapsed):
    # a row from an earlier run, or from a recorder without a boot clock, has none, so only the wall clock can measure from it
    if (startElapsed is None or endElapsed is None):
        return endAt - startAt
    return endElapsed - startElapsed


def bootClock():
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def savedTrack(db, mouseId, percents=False):
    columns = TRACK_COLUMNS + ("percents",) if percents else TRACK_COLUMNS
    # an older release writes rows without updating the saved state, which the open session's id and reading count then no longer match
    found = db.execute("select " + ", ".join("tracks." + name for name in columns) + " from tracks join sessions on sessions.id = tracks.session where tracks.mouseId = ? and sessions.endAt is null and sessions.readingCount = tracks.readingCount", (mouseId,)).fetchone()
    if (found is None):
        return None
    saved = dict(zip(columns, found))
    try:
        saved["powers"] = Counter({power: count for power, count in json.loads(saved["powers"])})
    except (ValueError, TypeError):
        return None
    if (percents and saved["percents"] is not None):
        # percents that don't decode only cost the coarse test its exact start, so the newest readings stand in for them
        try:
            saved["percents"] = [int(percent) for percent in json.loads(saved["percents"])]
        except (ValueError, TypeError):
            saved["percents"] = None
    return saved


def newestRow(db, mouseId):
    saved = savedTrack(db, mouseId)
    if (saved is not None):
        return (saved["newestAt"], saved["newestOrigin"])
    return db.execute("select at, origin from readings where mouseId = ? order by at desc, seq desc limit 1", (mouseId,)).fetchone()


def onExternalPower(row):
    return row.charging in hidpp.EXTERNAL_POWER or bool(row.power)


def differs(row, saved):
    if (saved is None):
        return True
    if ((row.percent, row.level, row.charging) != (saved.percent, saved.level, saved.charging)):
        return True
    if (powerChanged(row, saved)):
        return True
    return row.millivolts is not None and saved.millivolts is not None and abs(row.millivolts - saved.millivolts) >= MILLIVOLT_STEP


def changesCodeOrPower(row, saved):
    if (saved is None):
        return True
    if (row.charging != saved.charging):
        return True
    return powerChanged(row, saved)


def powerChanged(row, saved):
    # a power of None means the report didn't carry the byte, which says nothing about a change, while a nonzero byte after a report without one is the first sign of the dock or the cable
    if (row.power is None):
        return False
    if (saved.power is None):
        return row.power != 0
    return row.power != saved.power


class Store:
    def __init__(self, folder, clock=time.time, monotonic=time.monotonic):
        self.folder = folder
        self.clock = clock
        self.monotonic = monotonic
        self.db = None
        self.tooNew = False
        # a history that kept turning corrupt serves none until the next start
        self.brokenThisRun = False
        self.corruptCount = 0
        self.rebuilds = 0
        # corruption found during a run runs the full check at the reopen, even when the flag file couldn't be written
        self.checkFully = False
        self.lastAttempt = None
        # the last run's gaps go in before anything this open saves, since a row saved first would sit where the gap belongs
        self.caughtUp = False
        self.catchUpAt = None
        # true once the open finds the column in the file, since a failed add leaves the history saving without it until the next open
        self.sessionSource = False
        self.trackPercents = False
        # counts the opens, so a mouse loaded from an earlier one is loaded again
        self.opened = 0
        self.beatAt = None
        self.printed = set()
        # the lines each kind of failure still going on has printed, so its end gets a line and the next outage prints again
        self.failing = {}

    def path(self, suffix=""):
        return os.path.join(self.folder, FILE_NAME + suffix)

    def say(self, line, kind=None):
        if (kind is not None):
            self.failing.setdefault(kind, set()).add(line)
        if (line in self.printed):
            return
        self.printed.add(line)
        printLine(line)

    def works(self, kind, line):
        lines = self.failing.pop(kind, None)
        if (lines is None):
            return
        self.printed -= lines
        printLine(line)

    def isOpen(self):
        return self.db is not None

    def canSave(self):
        return self.db is not None and self.caughtUp

    def neverOpens(self):
        return self.folder is None or self.tooNew or self.brokenThisRun

    def retryAt(self):
        # the monotonic time the open or the catch up is tried again, or None when nothing waits on one
        if (self.neverOpens()):
            return None
        if (self.db is None):
            return None if self.lastAttempt is None else self.lastAttempt + OPEN_RETRY_SECONDS
        if (not self.caughtUp):
            return self.catchUpAt + OPEN_RETRY_SECONDS
        return None

    def expireWaits(self):
        # a stop or a handover drops the rows it can't save, so it tries the open and the catch up at once, while a reopen after corruption still runs the full check
        if (self.neverOpens()):
            return None
        waits = (self.db is None, self.lastAttempt, self.catchUpAt)
        self.lastAttempt = None
        if (self.catchUpAt is not None):
            self.catchUpAt = self.monotonic() - OPEN_RETRY_SECONDS
        return waits

    def keepWaits(self, waits):
        # a forced try that failed keeps the deadline set before it, so another mouse's rows aren't put off a full wait
        if (waits is None or self.neverOpens()):
            return
        wasClosed, lastAttempt, catchUpAt = waits
        if (wasClosed and self.db is None and lastAttempt is not None):
            self.lastAttempt = lastAttempt
        elif (not wasClosed and self.db is not None and not self.caughtUp):
            self.catchUpAt = catchUpAt

    def ensureOpen(self):
        if (self.db is not None):
            return True
        if (self.neverOpens()):
            return False
        now = self.monotonic()
        if (self.lastAttempt is not None and now - self.lastAttempt < OPEN_RETRY_SECONDS):
            return False
        self.lastAttempt = now
        return self.open()

    def ensureReady(self):
        if (not self.ensureOpen()):
            return False
        if (self.caughtUp):
            return True
        if (self.monotonic() - self.catchUpAt < OPEN_RETRY_SECONDS):
            return False
        try:
            if (not self.catchUp()):
                return False
            self.addColumns()
            return True
        except sqlite3.Error as error:
            self.markCorrupt(error)
            return False

    def open(self):
        try:
            return self.openOnce()
        except sqlite3.Error as error:
            if (not isCorruption(error)):
                self.closeQuietly()
                self.say("Couldn't open the history: " + describe(error), FAILED_OPEN)
                return False
        # closing a connection deletes the write log beside the file, so the files move aside while it's still open
        renamed = self.renameBroken()
        self.closeQuietly()
        if (not renamed):
            return False
        try:
            return self.openOnce()
        except sqlite3.Error as error:
            self.closeQuietly()
            self.say("Couldn't start a new history: " + describe(error), FAILED_OPEN)
            return False

    def openOnce(self):
        flag = os.path.join(self.folder, INTEGRITY_FLAG)
        fullCheck = self.checkFully or os.path.exists(flag)
        # autocommit, so every transaction here is an explicit BEGIN, schema creation included
        self.db = sqlite3.connect(self.path(), timeout=1.0, isolation_level=None)
        rows = self.db.execute("pragma integrity_check" if fullCheck else "pragma quick_check").fetchall()
        if (rows != [("ok",)]):
            raise CorruptHistory("the check found " + str(rows[:3]))
        version = self.db.execute("pragma user_version").fetchone()[0]
        if (version > SCHEMA_VERSION):
            self.tooNew = True
            self.closeQuietly()
            self.say("The history was written by a newer version of Mouse Battery, so it's left as it is")
            return False
        self.db.execute("pragma journal_mode=wal")
        # a laptop can lose power with the history open, and FULL keeps every commit that returned, at the cost of a sync per commit, which the write budget keeps rare
        self.db.execute("pragma synchronous=full")
        if (version == 0):
            with self.transaction():
                for statement in SCHEMA:
                    self.db.execute(statement)
                self.db.execute("pragma user_version = " + str(SCHEMA_VERSION))
        self.opened += 1
        self.caughtUp = False
        # a catch up that can't save leaves the history readable, and the columns an earlier open added still scope what it reads
        self.sessionSource = self.hasColumn("sessions", "source")
        self.trackPercents = self.hasColumn("tracks", "percents")
        if (self.catchUp()):
            self.addColumns()
        if (fullCheck):
            try:
                os.remove(flag)
            except OSError:
                pass
        self.checkFully = False
        self.lastAttempt = None
        self.works(FAILED_OPEN, "The history is open again")
        return True

    def catchUp(self):
        self.catchUpAt = self.monotonic()
        try:
            old = self.rulesVersion() < RULES_VERSION
            # a history with no sessions has nothing a rebuild could change, so it only takes the current version
            empty = old and self.db.execute("select 1 from sessions limit 1").fetchone() is None
            # one transaction, so a failure keeps the old heartbeat for the retry to find
            with self.transaction():
                # a build from earlier in 1.2.0's work saved clock offsets here and moved a boot's rows by them at its next start, which would move rows saved since then a second time
                self.db.execute("drop table if exists boots")
                # older releases ignore a table they don't know, so this one comes without a new version, which would lock them out of the file
                self.db.execute("create table if not exists tracks (mouseId integer primary key, session integer not null, readingCount integer not null, at integer not null, origin integer not null, percent integer, level text, charging integer, power integer, millivolts integer, lastPower integer, lastPercent integer, lowest integer, powers text not null, newestAt integer not null, newestOrigin integer not null)")
                self.recover(int(self.clock()))
                # older releases ignore a table they don't know, so this one comes without a new version, which would lock them out of the file
                self.db.execute("create table if not exists rules (id integer primary key, version integer not null)")
                if (empty):
                    self.db.execute("insert or replace into rules (id, version) values (0, ?)", (RULES_VERSION,))
        except sqlite3.Error as error:
            if (isCorruption(error)):
                raise
            # a disk that's full or read only, or another process holding the file, can still serve the history it has while the retry waits
            self.say("Couldn't save to the history: " + describe(error), FAILED_SAVE)
            return False
        self.caughtUp = True
        self.beatAt = self.monotonic()
        if (old and not empty):
            self.rebuild()
        return True

    def addColumns(self):
        # a session's own readings name its source, while the mouse's saved source can have changed since, through a handover saved before the column was there
        self.sessionSource, sessionsDone = self.addColumn("sessions", "source", "text", "update sessions set source = coalesce(" + SESSION_START_SOURCE + ", (select source from mice where mice.id = sessions.mouseId)) where source is null", self.sessionSource)
        self.trackPercents, tracksDone = self.addColumn("tracks", "percents", "text", known=self.trackPercents)
        if (sessionsDone and tracksDone):
            self.works(FAILED_UPDATE, "The history is updated for this version")

    def addColumn(self, table, column, definition, backfill=None, known=False):
        # older releases name every column they write, so a new one comes without a new version, and the backfill runs at every open for the rows an older release inserted since
        # a column the open found is still there when a check here fails, so the failure can't turn it off
        found = known
        try:
            # the rollback of a failed add or backfill leaves the column as it was before, so a column an earlier open added is still written
            found = self.hasColumn(table, column)
            with self.transaction():
                if (not self.hasColumn(table, column)):
                    self.db.execute("alter table " + table + " add column " + column + " " + definition)
                if (backfill is not None):
                    self.db.execute(backfill)
        except sqlite3.Error as error:
            if (isCorruption(error)):
                raise
            # its own kind of failure, so a save that works elsewhere doesn't say the history is saving again while the column still waits
            self.say("Couldn't update the history for this version (" + describe(error) + "), so that waits until the history opens again", FAILED_UPDATE)
            return found, False
        return True, True

    def hasColumn(self, table, column):
        return column in [row[1] for row in self.db.execute("pragma table_info(" + table + ")")]

    def rulesVersion(self):
        if (self.db.execute("select 1 from sqlite_master where type = 'table' and name = 'rules'").fetchone() is None):
            return 0
        found = self.db.execute("select version from rules where id = 0").fetchone()
        return 0 if found is None else found[0]

    def backUp(self):
        # the history passed its check as it opened, so even a corruption code here comes from the copy, which is a reason to wait and never to move the history aside
        try:
            problem = self.writeBackup()
        except Exception as error:
            problem = describe(error)
        if (problem is not None):
            self.say("Couldn't keep a copy of the history before working out its charges again (" + problem + "), so that waits until the history opens again")
            return False
        return True

    def snapshot(self):
        # SQLite can be built without its serialize API, so the copy comes through the backup API into a file that's read back and removed
        if (hasattr(self.db, "serialize")):
            return self.db.serialize()
        path = os.path.join(self.folder, "export.partial")
        try:
            self.copyInto(path)
            with open(path, "rb") as f:
                return f.read()
        except OSError as error:
            raise sqlite3.OperationalError(str(error)) from error
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    def writeBackup(self):
        # written beside the history and moved into place, so a crash never leaves half a copy under the name
        partial = os.path.join(self.folder, rebuildBackup() + ".partial")
        try:
            self.copyInto(partial)
            # a read error part way through mustn't leave a broken copy as the only history from before the rebuild, so only a copy that passes its check takes the name
            problem = checkCopy(partial, self.db)
            if (problem is not None):
                try:
                    os.remove(partial)
                except FileNotFoundError:
                    pass
                return problem
            copy = os.open(partial, os.O_RDONLY)
            try:
                os.fsync(copy)
            finally:
                os.close(copy)
            os.replace(partial, os.path.join(self.folder, rebuildBackup()))
            # the new name is only on the disk once the folder is, and a power loss mustn't keep the rebuild's commit without it
            folder = os.open(self.folder, os.O_RDONLY)
            try:
                os.fsync(folder)
            finally:
                os.close(folder)
        except Exception:
            try:
                os.remove(partial)
            except OSError:
                pass
            raise
        return None

    def copyInto(self, path):
        # a copy a crash left behind would be opened as a database instead of written over, and its journal or write log would be played into the new one
        for extension in ("", "-journal", "-wal", "-shm"):
            try:
                os.remove(path + extension)
            except FileNotFoundError:
                pass
        target = sqlite3.connect(path)
        try:
            self.db.backup(target)
        finally:
            target.close()

    def rebuild(self):
        # a transaction of its own after the catch up, so a rebuild that fails only waits until the history opens again, while it opens and keeps saving
        if (not self.backUp()):
            return
        removed = 0
        taken = []
        unchecked = []
        try:
            with self.transaction():
                for mouseId, key in self.db.execute("select id, key from mice").fetchall():
                    count, left = rebuildMouse(self.db, mouseId)
                    removed += count
                    if (count):
                        taken.append(chargesOn(key, count))
                    if (left):
                        unchecked.append(chargesOn(key, left))
                self.db.execute("insert or replace into rules (id, version) values (0, ?)", (RULES_VERSION,))
        except sqlite3.Error as error:
            if (isCorruption(error)):
                raise
            self.say("Couldn't save the history's charges worked out again (" + describe(error) + "), so it's left as it was until the history opens again")
            return
        except Exception as error:
            self.say("Couldn't work out the history's charges again (" + repr(error) + "), so it's left as it was until the history opens again")
            return
        self.rebuilds += 1
        fromMice = ", from " + ("mouse " if len(taken) == 1 else "mice ") + ", ".join(taken) if taken else ""
        self.say("The history's charges were worked out again under this version's rules, which took out " + str(removed) + (" charge" if removed == 1 else " charges") + " saved across a rest" + fromMice + ", and the history before that was kept as " + rebuildBackup())
        if (unchecked):
            self.say("Some charges saved across a rest that this version's rules don't save were left as they were, since the discharges saved on either side of them can't be joined into one from what they saved, on " + ("mouse " if len(unchecked) == 1 else "mice ") + ", ".join(unchecked))

    def recover(self, now):
        # older releases ignore a table they don't know, so this one comes without a new version, which would lock them out of the file
        self.db.execute("create table if not exists heartbeat (id integer primary key, at integer not null)")
        found = self.db.execute("select at from heartbeat where id = 0").fetchone()
        if (found is not None):
            self.addRecoveryGaps(found[0], now)
        self.db.execute("insert or replace into heartbeat (id, at) values (0, ?)", (now,))

    def addRecoveryGaps(self, savedAt, now):
        # a run that ended without its gap rows, on a power loss or a kill, would leave each mouse's last level standing over the time nothing watched, so a gap goes where that run was last seen
        for (mouseId,) in self.db.execute("select id from mice").fetchall():
            last = newestRow(self.db, mouseId)
            if (last is None or last[1] == ORIGIN_GAP):
                continue
            # a heartbeat saved while the wall clock was ahead would put the gap after the rows this run saves
            at = min(max(savedAt, last[0]), now)
            DbWriter(self.db, mouseId).insertReading(Row(at, ORIGIN_GAP))
            self.db.execute("update tracks set newestAt = ?, newestOrigin = ? where mouseId = ?", (at, ORIGIN_GAP, mouseId))

    def beat(self):
        # the attempt counts even when it fails, so a full disk is tried only as often as a working one
        self.beatAt = self.monotonic()
        try:
            with self.transaction():
                self.db.execute("insert or replace into heartbeat (id, at) values (0, ?)", (int(self.clock()),))
        except sqlite3.Error as error:
            if (isCorruption(error)):
                self.markCorrupt(error)
            else:
                self.say("Couldn't save to the history: " + describe(error), FAILED_SAVE)

    def renameBroken(self):
        suffix = ".broken-" + str(int(self.clock()))
        try:
            # the write log keeps the name SQLite looks for beside the renamed file, so the two stay a pair
            for extension in ("", "-wal", "-shm"):
                if (os.path.exists(self.path(extension))):
                    os.replace(self.path(extension), self.path(suffix + extension))
        except OSError as error:
            self.say("Couldn't move the broken history aside: " + str(error), FAILED_OPEN)
            return False
        self.say("The history was corrupt, so it was kept as " + FILE_NAME + suffix + " and a new one was started")
        return True

    def markCorrupt(self, error):
        self.closeQuietly()
        self.corruptCount += 1
        self.checkFully = True
        # the reopen waits like a failed open, and runs the same full check and move aside a start would
        self.lastAttempt = self.monotonic()
        if (self.corruptCount >= CORRUPT_REOPENS):
            self.brokenThisRun = True
            self.say("The history turned corrupt " + str(self.corruptCount) + " times in this run (" + describe(error) + "), so none is kept until Mouse Battery starts again")
        else:
            self.say("The history is corrupt (" + describe(error) + "), so it's closed and checked again in " + str(OPEN_RETRY_SECONDS // 60) + " minutes", FAILED_OPEN)
        try:
            with open(os.path.join(self.folder, INTEGRITY_FLAG), "w"):
                pass
        except OSError:
            pass

    def closeQuietly(self):
        if (self.db is None):
            return
        try:
            self.db.close()
        except sqlite3.Error:
            pass
        self.db = None

    @contextlib.contextmanager
    def transaction(self):
        self.db.execute("begin immediate")
        try:
            yield self.db
            self.db.execute("commit")
        except BaseException:
            try:
                self.db.execute("rollback")
            except sqlite3.Error:
                pass
            raise
        self.works(FAILED_SAVE, "The history is saving again")


class DbWriter:
    def __init__(self, db, mouseId, sessionSource=False, trackPercents=False):
        self.db = db
        self.mouseId = mouseId
        self.sessionSource = sessionSource
        self.trackPercents = trackPercents

    def insertReading(self, row):
        # a clock that steps back can land on a second that already has rows, so the next free seq is looked up instead of counted
        self.db.execute("insert into readings (mouseId, at, seq, percent, level, charging, power, millivolts, origin) values (?, ?, (select coalesce(max(seq) + 1, 0) from readings where mouseId = ? and at = ?), ?, ?, ?, ?, ?, ?)", (self.mouseId, row.at, self.mouseId, row.at, row.percent, row.level, row.charging, row.power, row.millivolts, row.origin))

    def insertSession(self, session):
        columns = ["mouseId", "kind", "startAt", "endAt", "startPercent", "endPercent", "power", "readingCount", "slowCount", "errorCount", "inferred"]
        values = [self.mouseId, session.kind, session.startAt, session.endAt, session.startPercent, session.endPercent, session.power(), session.readingCount, session.slowCount, session.errorCount, int(session.inferred)]
        if (self.sessionSource):
            columns.append("source")
            values.append(session.source)
        cursor = self.db.execute("insert into sessions (" + ", ".join(columns) + ") values (" + ", ".join("?" * len(values)) + ")", values)
        return cursor.lastrowid

    def updateSession(self, session):
        self.db.execute("update sessions set startPercent = ?, endAt = ?, endPercent = ?, power = ?, readingCount = ?, slowCount = ?, errorCount = ? where id = ?", (session.startPercent, session.endAt, session.endPercent, session.power(), session.readingCount, session.slowCount, session.errorCount, session.id))

    def deleteSession(self, sessionId):
        self.db.execute("delete from sessions where id = ? and mouseId = ?", (sessionId, self.mouseId))

    def moveSteps(self, fromSession, toSession):
        self.db.execute("update steps set session = ? where mouseId = ? and session = ?", (toSession, self.mouseId, fromSession))

    def insertStep(self, kind, at, minutesPerPercent, fromPercent, toPercent, power, unbroken, sessionId):
        self.db.execute("insert into steps (mouseId, kind, at, seq, minutesPerPercent, fromPercent, toPercent, power, unbroken, session) values (?, ?, ?, (select coalesce(max(seq) + 1, 0) from steps where mouseId = ? and kind = ? and at = ?), ?, ?, ?, ?, ?, ?)", (self.mouseId, kind, at, self.mouseId, kind, at, minutesPerPercent, fromPercent, toPercent, power, int(unbroken), sessionId))

    def updateReportsItself(self, since):
        self.db.execute("update mice set reportsItselfSince = ? where id = ?", (since, self.mouseId))

    def saveTrack(self, track, newest):
        # a reboot can set the clock back behind rows already saved, so loading takes the last reading and the open session from here instead of from the newest dates
        session = track.session
        last = track.last
        if (session is None or last is None):
            return
        columns = TRACK_COLUMNS
        values = (self.mouseId, session.id, session.readingCount, last.at, last.origin, last.percent, last.level, last.charging, last.power, last.millivolts, track.lastPower, session.lastPercent, session.lowest, json.dumps(list(session.powers.items())), newest.at, newest.origin)
        if (self.trackPercents):
            columns += ("percents",)
            values += (json.dumps(list(track.percents)),)
        self.db.execute("insert or replace into tracks (mouseId, " + ", ".join(columns) + ") values (?" + ", ?" * len(columns) + ")", values)

    def shift(self, since, moved):
        # each row goes to the next free seq of its new second in the order it was saved, so rows that land on one second keep their order
        for at, seq in self.db.execute("select at, seq from readings where mouseId = ? and at >= ? order by at, seq", (self.mouseId, since)).fetchall():
            self.db.execute("update readings set at = ?, seq = (select coalesce(max(seq) + 1, 0) from readings where mouseId = ? and at = ?) where mouseId = ? and at = ? and seq = ?", (at + moved, self.mouseId, at + moved, self.mouseId, at, seq))
        for kind in (DISCHARGE, CHARGE):
            for at, seq in self.db.execute("select at, seq from steps where mouseId = ? and kind = ? and at >= ? order by at, seq", (self.mouseId, kind, since)).fetchall():
                self.db.execute("update steps set at = ?, seq = (select coalesce(max(seq) + 1, 0) from steps where mouseId = ? and kind = ? and at = ?) where mouseId = ? and kind = ? and at = ? and seq = ?", (at + moved, self.mouseId, kind, at + moved, self.mouseId, kind, at, seq))
        self.db.execute("update sessions set startAt = startAt + ? where mouseId = ? and startAt >= ?", (moved, self.mouseId, since))
        self.db.execute("update sessions set endAt = endAt + ? where mouseId = ? and endAt >= ?", (moved, self.mouseId, since))
        self.db.execute("update mice set firstSeen = firstSeen + ? where id = ? and firstSeen >= ?", (moved, self.mouseId, since))
        self.db.execute("update mice set reportsItselfSince = reportsItselfSince + ? where id = ? and reportsItselfSince >= ?", (moved, self.mouseId, since))
        self.db.execute("update tracks set at = at + ? where mouseId = ? and at >= ?", (moved, self.mouseId, since))
        self.db.execute("update tracks set newestAt = newestAt + ? where mouseId = ? and newestAt >= ?", (moved, self.mouseId, since))


class SavedSession:
    def __init__(self, found):
        self.id, self.kind, self.startAt, self.endAt, self.startPercent, self.endPercent, self.power, self.readingCount, self.slowCount, self.errorCount, self.inferred = found
        # the lowest level it reached, worked out from its saved columns and drops the first time a join needs it
        self.lowest = None


def rebuildMouse(db, mouseId):
    # a clock set back while the service was stopped leaves the readings out of the order they came in, so each charge across a rest is judged by what the live rules saved with it, the sessions on either side and the drops of the discharge it started, while a reading on power at the rise, or a charging code or a gap saved in its fall, can only keep it
    sessions = [SavedSession(found) for found in db.execute("select id, kind, startAt, endAt, startPercent, endPercent, power, readingCount, slowCount, errorCount, inferred from sessions where mouseId = ? order by id", (mouseId,)).fetchall()]
    charges = [index for index, session in enumerate(sessions) if (0 < index < len(sessions) - 1 and session.kind == CHARGE and session.inferred and not session.readingCount)]
    if (not charges):
        return 0, 0
    # the live rules see a mouse whose every percent is in fives as coarse at every point, in whatever order the clock put its readings
    fives = db.execute("select 1 from readings where mouseId = ? and percent is not null and percent % ? != 0 limit 1", (mouseId, COARSE_STEP)).fetchone() is None
    powered = []
    charging = []
    for at, code in db.execute("select at, charging from readings where mouseId = ? and (charging in (?, ?, ?) or power != 0) order by at", (mouseId,) + hidpp.EXTERNAL_POWER).fetchall():
        powered.append(at)
        if (code in CHARGING_CODES):
            charging.append(at)
    # the rows saved in each second that holds a gap, in the order they were saved, which says whether a gap in the rise's own second came before its reading or after it
    gaps = {}
    for at, origin, percent in db.execute("select at, origin, percent from readings where mouseId = ? and at in (select at from readings where mouseId = ? and origin = ?) order by at, seq", (mouseId, mouseId, ORIGIN_GAP)).fetchall():
        gaps.setdefault(at, []).append((origin, percent))
    gapDates = sorted(gaps)
    drops = {}
    for session, at, minutesPerPercent, fromPercent, toPercent in db.execute("select session, at, minutesPerPercent, fromPercent, toPercent from steps where mouseId = ? and kind = ? order by at, seq", (mouseId, DISCHARGE)).fetchall():
        drops.setdefault(session, []).append((at, minutesPerPercent * (fromPercent - toPercent) * 60, fromPercent, toPercent))
    # a discharge joined into the one before it hands that one on to the charge after it
    into = {}
    removed = 0
    unchecked = 0
    for index in charges:
        charge = sessions[index]
        ended = sessions[index - 1]
        while (ended.id in into):
            ended = into[ended.id]
        after = sessions[index + 1]
        if (ended.kind != DISCHARGE or after.kind != DISCHARGE or charge.startPercent is None or charge.endPercent is None):
            continue
        if (not (risesOneStep(charge, fives) or fallsBack(charge, drops.get(after.id, []), charging, gaps, gapDates))):
            continue
        # a reading on the cable at the rise, such as a mouse reporting full there, keeps the charge
        if (anyDatedWithin(powered, charge.endAt, charge.endAt)):
            continue
        if (not joins(charge, ended, after)):
            unchecked += 1
            continue
        joinDischarges(db, mouseId, ended, after, charge, drops)
        into[after.id] = ended
        removed += 1
    return removed, unchecked


def risesOneStep(charge, fives):
    rise = charge.endPercent - charge.startPercent
    return fives and 0 < rise < COARSE_CHARGE_RISE


def fallsBack(charge, drops, charging, gaps, gapDates):
    # the drops were saved live and measured on the boot clock, and a chain of them, each starting where the one before it ended, shows the fall only when no gap came in it, since every load and every link coming back writes one at its first reading, and the first drop after it starts there, which a clock set back can put in the second of the rise
    rise = charge.endPercent - charge.startPercent
    if (rise <= 0):
        return False
    at = charge.endAt
    percent = charge.endPercent
    seconds = 0
    for dropAt, length, fromPercent, toPercent in drops:
        if (fromPercent != percent or abs(dropAt - length - at) > 1):
            return False
        seconds += length
        # a length comes back from minutes per point, which can add up to a hair over the wait for a fall that took exactly that long
        if (seconds > REBOUND_SECONDS + REBOUND_ROUNDING):
            return False
        if (charge.endPercent - toPercent >= (rise + 1) // 2):
            # a charging code ends the wait live, and a charging code or a gap dated in that time, even one another session saved, can only keep the charge
            last = max(charge.endAt, dropAt)
            return not (anyDatedWithin(charging, charge.endAt, last) or gapAfterRise(charge, gaps, gapDates, last))
        at = dropAt
        percent = toPercent
    return False


def gapAfterRise(charge, gaps, gapDates, last):
    if (anyDatedWithin(gapDates, charge.endAt + 1, last)):
        return True
    # a load or a link coming back writes its gap just before the reading it came back with, which can be the rise, so in the rise's own second only a gap saved after that reading counts, and a second without the reading can't say
    rows = gaps.get(charge.endAt, [])
    rise = next((index for index, (origin, percent) in enumerate(rows) if origin not in MARKER_ORIGINS and percent == charge.endPercent), None)
    if (rise is None):
        return bool(rows)
    return any(origin == ORIGIN_GAP for origin, percent in rows[rise + 1:])


def anyDatedWithin(dates, first, last):
    index = bisect.bisect_left(dates, first)
    return index < len(dates) and dates[index] <= last


def joins(charge, ended, after):
    # the discharges have to meet the charge on what they saved, while the one the rise started may have followed a fall in its first minute below the rise
    if (ended.endAt != charge.startAt or ended.endPercent != charge.startPercent or after.startAt != charge.endAt):
        return False
    # the joined discharge saves one power, which only both saving the same one can say
    if (ended.power != after.power):
        return False
    # the live rejoin follows a fall in the joined discharge's first minute into its start, which the saved columns can't show
    return charge.endAt - ended.startAt > DISCHARGE_SETTLE_SECONDS


def lowestReached(session, drops):
    if (session.lowest is None):
        levels = [percent for percent in (session.startPercent, session.endPercent) if percent is not None]
        levels.extend(toPercent for at, length, fromPercent, toPercent in drops.get(session.id, []))
        session.lowest = min(levels, default=None)
    return session.lowest


def joinDischarges(db, mouseId, ended, after, charge, drops):
    # the discharge the rise ended goes on through the one the rise started, as rejoin does live, and the charge between them goes away
    lowest = lowestReached(ended, drops)
    # a drop is measured only from below the lowest level its discharge reached before it, which now takes in the discharge before the rise, so a drop can lose its measure here but never gain one
    if (lowest is not None):
        db.execute("update steps set unbroken = 0 where mouseId = ? and kind = ? and session = ? and fromPercent >= ?", (mouseId, DISCHARGE, after.id, lowest))
    db.execute("update steps set session = ? where mouseId = ? and session = ?", (ended.id, mouseId, after.id))
    # a saved state an older release left stale stays stale, so the next load still counts the session from its readings
    saved = savedTrack(db, mouseId) if after.endAt is None else None
    if (saved is not None and saved["session"] == after.id):
        powers = Counter()
        if (ended.power is not None):
            powers[ended.power] = ended.readingCount
        powers.update(saved["powers"])
        tracked = min((value for value in (saved["lowest"], lowest) if value is not None), default=None)
        db.execute("update tracks set session = ?, readingCount = ?, lowest = ?, powers = ? where mouseId = ?", (ended.id, ended.readingCount + saved["readingCount"], tracked, json.dumps(list(powers.items())), mouseId))
    afterLowest = lowestReached(after, drops)
    if (afterLowest is not None):
        ended.lowest = afterLowest if lowest is None else min(lowest, afterLowest)
    ended.endAt = after.endAt
    ended.endPercent = after.endPercent
    ended.readingCount += after.readingCount
    ended.slowCount += after.slowCount
    ended.errorCount += after.errorCount
    db.execute("update sessions set endAt = ?, endPercent = ?, readingCount = ?, slowCount = ?, errorCount = ? where id = ?", (ended.endAt, ended.endPercent, ended.readingCount, ended.slowCount, ended.errorCount, ended.id))
    db.execute("delete from sessions where mouseId = ? and id in (?, ?)", (mouseId, after.id, charge.id))


class NullWriter:
    # the in memory rules still run for a mouse with no history, so its reports on its own flag stays right
    def __init__(self):
        self.nextId = -1

    def insertReading(self, row):
        pass

    def insertSession(self, session):
        self.nextId -= 1
        return self.nextId

    def updateSession(self, session):
        pass

    def deleteSession(self, sessionId):
        pass

    def moveSteps(self, fromSession, toSession):
        pass

    def insertStep(self, *args):
        pass

    def updateReportsItself(self, since):
        pass


class Session:
    def __init__(self, kind, row, fromCode=False, inferred=False):
        self.id = None
        self.kind = kind
        self.startAt = row.at
        self.startElapsed = row.elapsed
        self.startPercent = row.percent
        self.endAt = None
        self.endPercent = None
        self.lastAt = row.at
        self.lastPercent = row.percent
        self.powers = Counter()
        self.readingCount = 0
        self.slowCount = 0
        self.errorCount = 0
        self.fromCode = fromCode
        self.inferred = inferred
        self.source = sourceOf(row.origin)
        self.lowest = None
        # a rebound that rejoined this discharge, whose drops settle the way a new discharge's do
        self.settleAt = None
        self.settleElapsed = None

    def power(self):
        if (not self.powers):
            return None
        return self.powers.most_common(1)[0][0]

    def count(self, row):
        self.readingCount += 1
        if (row.charging == hidpp.CHARGING_SLOW):
            self.slowCount += 1
        if (row.charging == hidpp.CHARGING_ERROR):
            self.errorCount += 1
        if (row.power is not None):
            self.powers[row.power] += 1
        self.lastAt = row.at
        if (row.percent is not None):
            self.lastPercent = row.percent
            self.lowest = row.percent if self.lowest is None else min(self.lowest, row.percent)


class Step:
    def __init__(self, row, live, lowestBefore):
        self.startPercent = row.percent
        self.startAt = row.at
        self.startElapsed = row.elapsed
        # the start row came in at the moment its percent was reached
        self.live = live
        # a wake or a sleep fell inside the step
        self.broken = False
        self.lowestBefore = lowestBefore
        self.power = row.power

    def seePower(self, power):
        if (power is None):
            return
        if (self.power is None or power != 0):
            self.power = power


class Rebound:
    def __init__(self, ended, chargeId, sessionId, row, rise):
        # the discharge the rise ended, which goes on if the rise falls back
        self.ended = ended
        self.chargeId = chargeId
        # the discharge the rise started, which only a rise still open can rejoin
        self.sessionId = sessionId
        self.at = row.at
        self.elapsed = row.elapsed
        self.percent = row.percent
        self.rise = rise


class Track:
    def __init__(self, wakeSupport=False, reportsItselfSince=None):
        self.wakeSupport = wakeSupport
        self.reportsItselfSince = reportsItselfSince
        # the receiver doesn't know the wireless status index yet, so it can't see a wake, whatever the saved flag says
        self.wakesUnseen = False
        # the last saved row that holds a reading, which every rule compares against
        self.last = None
        # a wake, asleep, or gap row came after it
        self.boundary = True
        self.asleep = False
        self.lastWakeOrGap = None
        self.lastWakeOrGapElapsed = None
        self.session = None
        self.step = None
        self.rises = 0
        self.lastPower = None
        # the newest saved percents, all in fives while the mouse may report in steps of 5, which a load restores from the saved column so a restart doesn't change what counts as coarse, and the column keeps the sources apart, while a track saved before the column fills from the newest readings, which can mix the sources until the next boundary
        self.percents = deque(maxlen=COARSE_READINGS)
        self.coarse = True
        # a rise across a rest saved as a charge that can still turn out to be a rebound
        self.rebound = None

    def copy(self):
        twin = copy.copy(self)
        if (self.session is not None):
            twin.session = copy.copy(self.session)
            twin.session.powers = Counter(self.session.powers)
        if (self.step is not None):
            twin.step = copy.copy(self.step)
        twin.percents = copy.copy(self.percents)
        if (self.rebound is not None):
            twin.rebound = copy.copy(self.rebound)
            twin.rebound.ended = copy.copy(self.rebound.ended)
            twin.rebound.ended.powers = Counter(self.rebound.ended.powers)
        return twin

    def shift(self, since, moved):
        # only the dates this run saved moved in the database, so only those move here
        def follow(at):
            return at + moved if at is not None and at >= since else at

        if (self.last is not None):
            self.last = replace(self.last, at=follow(self.last.at))
        self.lastWakeOrGap = follow(self.lastWakeOrGap)
        self.reportsItselfSince = follow(self.reportsItselfSince)
        if (self.session is not None):
            self.session.startAt = follow(self.session.startAt)
            self.session.lastAt = follow(self.session.lastAt)
            self.session.endAt = follow(self.session.endAt)
            self.session.settleAt = follow(self.session.settleAt)
        if (self.step is not None):
            self.step.startAt = follow(self.step.startAt)
        if (self.rebound is not None):
            self.rebound.at = follow(self.rebound.at)
            ended = self.rebound.ended
            ended.startAt = follow(ended.startAt)
            ended.lastAt = follow(ended.lastAt)
            ended.endAt = follow(ended.endAt)

    def applyMarker(self, row, writer):
        writer.insertReading(row)
        self.boundary = True
        # a gap ends the step in progress without saving it, while a wake or a sleep leaves it to be saved as not whole, and a rise still waiting to turn out a rebound or a rebound's settle wait lasts through it, since a receiver's link coming back writes one with the battery event of the same wake before it, and only a restart or a mouse found again after it left starts without them, while a load later in the same run takes them back from the last commit when its session and newest reading still match
        if (row.origin == ORIGIN_GAP):
            self.step = None
        elif (self.step is not None):
            self.step.broken = True
        self.rises = 0
        if (row.origin == ORIGIN_WAKE):
            self.asleep = False
            self.lastWakeOrGap = row.at
            self.lastWakeOrGapElapsed = row.elapsed
        elif (row.origin == ORIGIN_ASLEEP):
            self.asleep = True
        else:
            self.lastWakeOrGap = row.at
            self.lastWakeOrGapElapsed = row.elapsed

    def applyReading(self, row, writer):
        writer.insertReading(row)
        previous = self.last
        boundary = self.boundary
        rowSource = sourceOf(row.origin)
        # a session an older release kept open across a takeover can hold the other source's readings while it's labeled with its first one's
        mislabeled = self.session is not None and self.session.source != rowSource
        if ((previous is not None and sourceOf(previous.origin) != rowSource) or mislabeled):
            # the two sources measure the level their own ways, so a reading from the other one is compared with nothing, while the first after a gap is still compared with the last reading so a charge across the gap is seen
            self.crossSource(writer)
            previous = None
            boundary = True
        if (row.percent is not None):
            self.percents.append(row.percent)
            self.coarse = all(percent % COARSE_STEP == 0 for percent in self.percents)
        self.updateReportsItself(row, previous, writer)
        self.checkRebound(row, writer)
        session = self.session
        if (session is None):
            self.startSession(row, previous, boundary, writer, CHARGE if row.charging in CHARGING_CODES else DISCHARGE, fromCode=row.charging in CHARGING_CODES)
        elif (session.kind == DISCHARGE):
            rise = None if (previous is None or previous.percent is None or row.percent is None) else row.percent - previous.percent
            # the kernel driver behind UPower reports charging itself, while its percent can come from a voltage table where 3 mV is a percent, so a rise there is no charge
            guessesCharges = row.origin != ORIGIN_UPOWER
            if (row.charging in CHARGING_CODES):
                # a charging code wins over the rise rules, so no inferred charge is saved and this one starts normally
                self.endSession(writer)
                self.startSession(row, previous, boundary, writer, CHARGE, fromCode=True)
            elif (boundary and rise is not None and rise >= (CHARGE_RISE if onExternalPower(row) or not self.coarse else COARSE_CHARGE_RISE)):
                # a charge done while the mouse slept or the service was down shows only its two ends
                ended = session
                self.endSession(writer)
                chargeId = self.saveChargeAcross(previous, row, writer) if guessesCharges else None
                self.startSession(row, previous, boundary, writer, DISCHARGE)
                # a mouse found on its cable, such as one reporting full there, was charged, so its level falling once it's off the cable is no rebound
                if (guessesCharges and not onExternalPower(row)):
                    self.rebound = Rebound(ended, chargeId, self.session.id, row, rise)
            elif (not boundary and guessesCharges and self.risesToCharge(rise)):
                self.endSession(writer)
                self.startSession(row, previous, boundary, writer, CHARGE, inferred=True)
            else:
                self.addToSession(row, previous, boundary, writer)
        elif (self.chargeEnds(previous, row)):
            self.endSession(writer)
            self.startSession(row, previous, boundary, writer, DISCHARGE)
        else:
            self.addToSession(row, previous, boundary, writer)
        if (row.power is not None):
            self.lastPower = row.power
        self.last = row
        self.boundary = False

    def crossSource(self, writer):
        if (self.session is not None):
            self.endSession(writer)
        self.rebound = None
        self.step = None
        self.lastPower = None
        self.rises = 0
        self.percents.clear()
        self.coarse = True

    def seesWakes(self):
        return self.wakeSupport and not self.wakesUnseen

    def risesToCharge(self, rise):
        if (rise is None):
            self.rises = 0
            return False
        # without wake rows a rebound after a rest can't be told from a charge, so those mice need more
        needed = 2 if self.seesWakes() else 5
        inARow = 2 if self.seesWakes() else 3
        if (rise >= needed):
            self.rises = 0
            return True
        if (rise == 1):
            self.rises += 1
            if (self.rises >= inARow):
                self.rises = 0
                return True
            return False
        if (rise != 0):
            self.rises = 0
        return False

    def chargeEnds(self, previous, row):
        session = self.session
        if (row.charging == hidpp.CHARGING_FULL):
            return True
        if (row.charging == hidpp.CHARGING_DISCHARGING and session.fromCode):
            return True
        # a power of None never counts as a change, so only a known nonzero going to 0 does
        if (row.power == 0 and self.lastPower not in (None, 0)):
            return True
        if (session.inferred and previous is not None and previous.percent is not None and row.percent is not None and row.percent < previous.percent):
            return True
        return False

    def startSession(self, row, previous, boundary, writer, kind, fromCode=False, inferred=False):
        session = Session(kind, row, fromCode, inferred)
        session.count(row)
        session.id = writer.insertSession(session)
        self.session = session
        self.rises = 0
        self.step = self.newStep(row, previous, boundary, None)

    def saveChargeAcross(self, previous, row, writer):
        session = Session(CHARGE, previous, inferred=True)
        session.endAt = row.at
        session.endPercent = row.percent
        return writer.insertSession(session)

    def checkRebound(self, row, writer):
        rebound = self.rebound
        if (rebound is None or row.percent is None):
            return
        if (self.session is None or self.session.id != rebound.sessionId or row.charging in CHARGING_CODES):
            self.rebound = None
            return
        seconds = secondsBetween(rebound.at, rebound.elapsed, row.at, row.elapsed)
        if (seconds < 0 or seconds > REBOUND_SECONDS):
            self.rebound = None
            return
        if (rebound.percent - row.percent >= (rebound.rise + 1) // 2):
            self.rejoin(rebound, writer)

    def rejoin(self, rebound, writer):
        # the rise was the battery recovering from its rest, so the discharge it ended goes on and the charge across the rest goes away
        ended = rebound.ended
        current = self.session
        ended.endAt = None
        ended.endPercent = None
        ended.readingCount += current.readingCount
        ended.slowCount += current.slowCount
        ended.errorCount += current.errorCount
        ended.powers.update(current.powers)
        ended.lastAt = current.lastAt
        ended.lastPercent = current.lastPercent
        if (current.lowest is not None):
            ended.lowest = current.lowest if ended.lowest is None else min(ended.lowest, current.lowest)
        # the steps the rise's own discharge began were judged against its lowest alone, so the measure wait counts again from the rise, which covers them while REBOUND_SECONDS is no longer than DISCHARGE_MEASURE_SECONDS
        ended.settleAt = rebound.at
        ended.settleElapsed = rebound.elapsed
        writer.updateSession(ended)
        writer.moveSteps(current.id, ended.id)
        writer.deleteSession(current.id)
        if (rebound.chargeId is not None):
            writer.deleteSession(rebound.chargeId)
        self.session = ended
        self.rebound = None

    def endSession(self, writer):
        session = self.session
        # a session ends at its own last saved reading, and the reading that ended it starts the next one
        session.endAt = session.lastAt
        session.endPercent = session.lastPercent
        writer.updateSession(session)
        self.session = None
        self.step = None

    def newStep(self, row, previous, boundary, lowestBefore):
        if (row.percent is None):
            return None
        live = previous is not None and previous.percent is not None and previous.percent != row.percent and not boundary
        return Step(row, live, lowestBefore)

    def addToSession(self, row, previous, boundary, writer):
        session = self.session
        lowestBefore = session.lowest
        session.count(row)
        # a reading that fell in a discharge's first minute shows its start was the level settling, such as a full reading counting down to the real one, so the start follows it
        if (session.kind == DISCHARGE and row.percent is not None and session.startPercent is not None and row.percent < session.startPercent and 0 <= secondsBetween(session.startAt, session.startElapsed, row.at, row.elapsed) <= DISCHARGE_SETTLE_SECONDS):
            session.startPercent = row.percent
        writer.updateSession(session)
        if (row.percent is None):
            # a dock seen only on a reading with no percent still means the step in progress wasn't all on battery
            if (self.step is not None):
                self.step.seePower(row.power)
            return
        step = self.step
        if (step is None):
            self.step = self.newStep(row, previous, boundary, lowestBefore)
            return
        if (row.percent == step.startPercent):
            # a change of code or power at the same percent stays inside the step
            step.seePower(row.power)
            return
        self.saveStep(step, row, writer)
        self.step = self.newStep(row, previous, boundary, lowestBefore)

    def saveStep(self, step, row, writer):
        session = self.session
        moved = row.percent - step.startPercent
        if ((moved < 0 and session.kind != DISCHARGE) or (moved > 0 and session.kind != CHARGE)):
            return
        minutes = secondsBetween(step.startAt, step.startElapsed, row.at, row.elapsed) / 60
        # a clock that stepped back or stood still gives no length to measure
        if (minutes <= 0):
            return
        whole = step.live and not step.broken
        sinceStart = secondsBetween(session.startAt, session.startElapsed, step.startAt, step.startElapsed)
        if (moved < 0 and session.settleAt is not None):
            sinceStart = min(sinceStart, secondsBetween(session.settleAt, session.settleElapsed, step.startAt, step.startElapsed))
        if (moved < 0):
            newLow = step.lowestBefore is None or step.startPercent < step.lowestBefore
            # a discharge's first minutes can count down from a full reading and then fall fast while the level settles, so those steps aren't measured
            unbroken = whole and self.seesWakes() and newLow and not step.power and sinceStart >= DISCHARGE_MEASURE_SECONDS
            kind = DISCHARGE
        else:
            # a charge's first minutes can rise faster than the battery fills while the level catches up, so those steps aren't measured
            unbroken = whole and sinceStart >= CHARGE_SETTLE_SECONDS
            kind = CHARGE
        writer.insertStep(kind, row.at, minutes / abs(moved), step.startPercent, row.percent, step.power, unbroken, session.id)

    def updateReportsItself(self, row, previous, writer):
        if (self.reportsItselfSince is not None or row.origin != ORIGIN_EVENT or not self.seesWakes()):
            return
        if (self.session is None or self.session.kind != DISCHARGE):
            return
        if (previous is None or previous.percent is None or row.percent is None or row.percent >= previous.percent):
            return
        if (self.lastWakeOrGap is not None and secondsBetween(self.lastWakeOrGap, self.lastWakeOrGapElapsed, row.at, row.elapsed) < REPORTS_ITSELF_AFTER_SECONDS):
            return
        self.reportsItselfSince = row.at
        writer.updateReportsItself(row.at)


class KeptReading:
    def __init__(self, reading, origin, name, arrived):
        self.reading = reading
        self.origin = origin
        self.name = name
        self.arrived = arrived


class SourceState:
    # what one source has done with one key this run, on the monotonic clock, kept apart from the entry since forget can drop the entry and load replaces the track
    def __init__(self):
        self.kept = None
        self.flag = UNSET
        self.readAt = None
        self.quietAt = None
        # UPower sends its cached values again on any property change, so a repeat keeps the time they first came
        self.seen = None
        self.seenAt = None


class MouseEntry:
    def __init__(self, key, persist):
        self.key = key
        self.persist = persist
        self.name = None
        # the source that owns the key this run, and the one the mouse's row has saved with that source's wake flag
        self.source = None
        self.savedSource = None
        self.savedWakeSupport = None
        self.mouseId = None
        self.loaded = False
        # the track holds the saved reports on its own flag once a load put it there, which a lookup alone or a failed load doesn't
        self.knowsSavedFlag = False
        self.track = Track()
        self.pending = []
        self.held = None
        self.lastWriteAt = None
        self.revision = 0
        self.needsGap = False
        self.budget = WRITE_BURST
        self.budgetAt = None
        # the name often comes after the mouse's row was made, so it's saved with the next write
        self.nameChanged = False
        # the newest reading seen, saved or not, and whether a marker came after it, for the rule that clears reports on its own
        self.latest = None
        self.latestBroken = True
        # flag changes memory already has but the database doesn't, which the next transaction that succeeds saves, load's included
        self.pendingFlags = {}
        # the first date saved this run and the newest one saved before it, so a step of the wall clock moves this run's rows and nothing older, which only works while the two don't overlap
        self.runTracked = False
        self.runSince = None
        self.runAfter = None
        # the rows memory took that the database didn't, in the order they came, which go in ahead of anything newer once it takes saves again
        self.unsavedRows = []
        # the level a reopen carries over, which the database already has, so only the retry timer or a stop saves it and nothing counts it lost
        self.carried = None
        self.retryAt = None
        # a save of the rows waiting failed, so only the retry wait, a handover, or a stop tries them again
        self.queueFailed = False
        # the wake flag and source the mouse's row held when the rows waiting were first loaded, which those rows are judged with, captured once per queue and cleared when the queue saves or is dropped
        self.loadedWake = None
        # the track as the history last took it this run, since no column holds a rise still waiting to turn out a rebound or a rejoined discharge's settle wait, which a load of the same open session takes back
        self.committed = None


class Recorder(QObject):
    changed = pyqtSignal(str)

    def __init__(self, folder=None, clock=time.time, timers=True, monotonic=time.monotonic, boottime=None, startupWait=None):
        super().__init__()
        # the wall clock dates the rows, while every wait runs on the monotonic one
        self.clock = clock
        self.monotonic = monotonic
        # the real boot clock only measures the same lengths as the real wall clock, so a wall clock passed in has to bring its own
        if (boottime is None and clock is time.time and hasattr(time, "CLOCK_BOOTTIME")):
            boottime = bootClock
        self.boottime = boottime
        # the wall clock minus the boot clock at the last look, which moves only when the wall clock is set
        self.offset = None
        self.store = Store(folder, clock, monotonic) if folder is not None else None
        # the store's open this recorder's loaded mice came from
        self.opened = 0
        self.rebuilds = 0
        self.entries = {}
        # each key's state by source, for keys with a history only, since a path key can't be handed over
        self.sources = {}
        # one count for the whole recorder, so a mouse forgotten and seen again never gets a revision an old reply already has
        self.revisions = 0
        self.newMice = NEW_MICE_BURST
        self.newMiceAt = None
        self.startupWait = STARTUP_WAIT_SECONDS if startupWait is None else startupWait
        self.startedAt = monotonic()
        # the first event or timer run after the wait's end settles UPower's kept readings, and nothing waits on it after that
        self.waitSettled = self.startupWait <= 0
        self.timer = None
        if (timers):
            self.timer = QTimer(self)
            self.timer.setSingleShot(True)
            self.timer.timeout.connect(self.tick)

    def available(self):
        if (self.store is None):
            return False
        if (not self.store.ensureOpen()):
            # the retry runs on the timer too, so the last run's gaps go in once the disk frees up even with no mouse around
            self.schedule()
            return False
        self.followOpens()
        return True

    def ready(self):
        if (not self.available()):
            return False
        if (not self.store.ensureReady()):
            self.schedule()
            return False
        if (self.rebuilds != self.store.rebuilds):
            self.rebuilds = self.store.rebuilds
            # a summary served before the rebuild holds the old sessions, so each mouse gets a revision the cached one doesn't have
            for entry in self.entries.values():
                self.revisions += 1
                entry.revision = self.revisions
                self.changed.emit(entry.key)
        return True

    def markCorrupt(self, error):
        self.store.markCorrupt(error)
        self.schedule()

    def followOpens(self):
        if (self.opened == self.store.opened):
            return
        self.opened = self.store.opened
        # a reopen can bring another file, or the same one with a gap where it was closed, so each mouse loads again and saves the level memory holds
        for entry in self.entries.values():
            if (entry.loaded):
                self.unload(entry, keepLevel=True)
        self.schedule()

    def unload(self, entry, keepLevel=False):
        entry.loaded = False
        entry.needsGap = True
        # the level is carried only into a reopened history, since after a failed transaction on the same file the copy would save a row the database already has
        if (keepLevel and not entry.unsavedRows and entry.carried is None and not entry.track.boundary and entry.track.last is not None):
            entry.carried = entry.track.last

    def entryFor(self, key, pathKey=False):
        entry = self.entries.get(key)
        if (entry is None):
            # a key built from a path can pass to a different mouse later, so it gets no history
            entry = MouseEntry(key, not pathKey)
            self.entries[key] = entry
        return entry

    def forget(self, key, source=SOURCE_HIDPP):
        # a mouse that left is dropped after its rows go out, so identities that come and go don't pile up, and one that comes back loads its saved flags again
        self.followClock()
        self.followWait()
        entry = self.entries.get(key)
        if (key in self.sources):
            self.noteQuiet(key, source, self.monotonic())
        if (entry is None or (entry.source is not None and entry.source != source)):
            self.dropSource(key, source)
            # the owner left while its rows waited, and this source was the last with the key
            if (entry is not None and entry.persist and key not in self.sources and not self.waitsToSave(entry)):
                del self.entries[key]
                self.schedule()
            return
        pending = entry.pending
        entry.pending = []
        for row in pending:
            self.process(entry, row)
        self.flushHeld(entry)
        # the handover check reads the owner's times before they're dropped, and a key it hands over stays for the other source
        handedOver = entry.persist and self.afterQuiet(entry)
        self.dropSource(key, source)
        if (handedOver):
            self.schedule()
            return
        # a row or a flag change the database hasn't taken yet would be lost, so that entry stays for the retry, unless no save ever will
        if (self.waitsToSave(entry) and self.store is not None and not self.store.neverOpens()):
            self.schedule()
            return
        del self.entries[key]
        self.schedule()

    def reportsItself(self, key):
        entry = self.entries.get(key)
        return entry is not None and entry.track.reportsItselfSince is not None

    def revision(self, key):
        entry = self.entries.get(key)
        return 0 if entry is None else entry.revision

    def summary(self, key):
        self.followClock()
        if (not self.available()):
            raise HistoryUnavailable()
        try:
            summary = readSummary(self.store.db, self.entries.get(key), key, self.clock(), self.store.sessionSource)
        except sqlite3.Error as error:
            if (isCorruption(error)):
                self.markCorrupt(error)
            else:
                self.store.say("Couldn't read the history: " + describe(error), FAILED_READ)
            raise HistoryUnavailable() from error
        self.store.works(FAILED_READ, "The history can be read again")
        return summary

    def levels(self, key, rangeName):
        if (rangeName not in LEVEL_RANGES):
            raise ValueError("unknown range " + repr(rangeName))
        self.followClock()
        if (not self.available()):
            raise HistoryUnavailable()
        try:
            levels = readLevels(self.store.db, key, rangeName, self.clock(), self.store.sessionSource)
        except sqlite3.Error as error:
            if (isCorruption(error)):
                self.markCorrupt(error)
            else:
                self.store.say("Couldn't read the history: " + describe(error), FAILED_READ)
            raise HistoryUnavailable() from error
        self.store.works(FAILED_READ, "The history can be read again")
        return levels

    def export(self):
        # serialize and the backup API both read through the write log, so the copy holds every commit, which copying the file alone would miss
        self.followClock()
        if (not self.available()):
            raise HistoryUnavailable()
        try:
            data = self.store.snapshot()
        except sqlite3.Error as error:
            if (isCorruption(error)):
                self.markCorrupt(error)
            else:
                self.store.say("Couldn't copy the history for an export: " + describe(error), FAILED_EXPORT)
            raise HistoryUnavailable() from error
        self.store.works(FAILED_EXPORT, "The history can be copied for an export again")
        return data

    def claimPath(self, entry, source):
        # a path key can't be handed over, so HID++ takes it and UPower gets it unless HID++ has it
        if (source == SOURCE_HIDPP):
            if (entry.source == SOURCE_UPOWER):
                entry.pending = []
                entry.held = None
                entry.latest = None
                entry.latestBroken = True
            entry.source = SOURCE_HIDPP
            return True
        if (entry.source == SOURCE_HIDPP):
            return False
        entry.source = SOURCE_UPOWER
        return True

    def sourceState(self, key, source):
        states = self.sources.setdefault(key, {})
        if (source not in states):
            states[source] = SourceState()
        return states[source]

    def dropSource(self, key, source):
        states = self.sources.get(key)
        if (states is None):
            return
        states.pop(source, None)
        if (not states):
            del self.sources[key]

    def isAwake(self, key, source):
        state = self.sources.get(key, {}).get(source)
        if (state is None or state.readAt is None):
            return False
        return state.quietAt is None or state.quietAt < state.readAt

    def inWait(self):
        return not self.waitSettled and self.monotonic() < self.startedAt + self.startupWait

    def mayClaim(self, entry, source):
        # in the wait UPower claims only a key it saved itself, since the HID++ search may not have found that mouse yet
        if (source == SOURCE_HIDPP or not self.inWait()):
            return True
        return self.savedSourceOf(entry) == SOURCE_UPOWER

    def savedSourceOf(self, entry):
        if (self.store is None):
            return None
        # a history that can't answer may still call the key HID++'s, so the reading is kept and the next one asks again
        if (not self.available()):
            return SOURCE_HIDPP
        try:
            found = self.store.db.execute("select source from mice where key = ?", (entry.key,)).fetchone()
        except sqlite3.Error as error:
            if (isCorruption(error)):
                self.markCorrupt(error)
            else:
                self.store.say("Couldn't read the history: " + describe(error), FAILED_READ)
            return SOURCE_HIDPP
        self.store.works(FAILED_READ, "The history can be read again")
        return None if found is None else found[0]

    def followWait(self):
        if (self.waitSettled or self.monotonic() < self.startedAt + self.startupWait):
            return
        self.waitSettled = True
        settled = False
        for key in list(self.sources):
            state = self.sources.get(key, {}).get(SOURCE_UPOWER)
            if (state is None or state.kept is None):
                continue
            kept = state.kept
            entry = self.entryFor(key)
            if (entry.source is None):
                self.claimKey(entry, SOURCE_UPOWER, EVENT_READING, self.monotonic())
            elif (entry.source == SOURCE_HIDPP and not self.isAwake(key, SOURCE_HIDPP)):
                owner = self.sources[key].get(SOURCE_HIDPP)
                if (owner is not None and owner.readAt is not None and kept.arrived <= owner.readAt):
                    continue
                self.handOver(entry, SOURCE_UPOWER)
            else:
                continue
            self.writeKept(entry, kept)
            settled = True
        if (settled):
            self.schedule()

    def clearUPower(self):
        # the UPower feed stopping isn't an event, so it leaves the wait as it is and only makes sure no key changes hands on the way out
        for states in self.sources.values():
            state = states.get(SOURCE_UPOWER)
            if (state is not None):
                state.kept = None

    def ownerFlag(self, entry):
        state = self.sources.get(entry.key, {}).get(entry.source)
        return UNSET if state is None else state.flag

    def wakesFor(self, entry, flag, savedWakeSupport, savedSource):
        # a UPower flag says its link drops on sleep while a HID++ one says the mouse has the wake feature, so the track only takes its owner's own flag
        saved = bool(savedWakeSupport)
        if (flag is UNSET):
            return saved and entry.source == savedSource, False
        if (flag is None):
            return saved and savedSource == SOURCE_HIDPP, True
        return flag, False

    def applyOwnerFlag(self, entry):
        entry.track.wakeSupport, entry.track.wakesUnseen = self.wakesFor(entry, self.ownerFlag(entry), entry.savedWakeSupport, entry.savedSource)

    def takeWakeFlag(self, entry, track, flag, savedWake):
        wakeSupport, wakesUnseen = self.wakesFor(entry, flag, *savedWake)
        if (track.wakesUnseen and not wakesUnseen and track.step is not None):
            # as in setWakeSupport, the step in progress began while a sleep could pass unseen
            track.step.broken = True
        track.wakeSupport = wakeSupport
        track.wakesUnseen = wakesUnseen

    def noteQuiet(self, key, source, arrived):
        state = self.sourceState(key, source)
        state.quietAt = arrived if state.quietAt is None else max(state.quietAt, arrived)
        state.kept = None

    def admit(self, entry, source, kind, arrived, kept=None):
        state = self.sourceState(entry.key, source)
        if (kind == EVENT_QUIET):
            self.noteQuiet(entry.key, source, arrived)
        # a reading that arrived before its source's newest quiet event was taken while the source still had the mouse, so it says nothing about now
        stale = kind == EVENT_READING and state.quietAt is not None and arrived < state.quietAt
        if (kind == EVENT_READING and not stale):
            state.readAt = arrived if state.readAt is None else max(state.readAt, arrived)
        owner = entry.source
        if (owner == source):
            return True
        if (stale):
            return False
        if (owner is None):
            if (not self.mayClaim(entry, source)):
                if (kind == EVENT_READING):
                    state.kept = kept
                return False
            self.claimKey(entry, source, kind, arrived)
            return True
        # an owner that left has no state, and making one for it here would keep the key after its last source goes
        other = self.sources[entry.key].get(owner)
        # HID++ readings are finer, so they always take the key, while UPower's take it only from an idle owner whose newest reading is older
        if (kind == EVENT_READING and (source == SOURCE_HIDPP or (not self.inWait() and not self.isAwake(entry.key, owner) and (other is None or other.readAt is None or arrived > other.readAt)))):
            self.handOver(entry, source)
            return True
        if (kind == EVENT_READING):
            state.kept = kept
        return False

    def claimKey(self, entry, source, kind, arrived):
        entry.source = source
        states = self.sources[entry.key]
        states[source].kept = None
        other = states.get(otherSource(source))
        if (kind == EVENT_READING and other is not None and other.kept is not None and other.kept.arrived < arrived):
            other.kept = None
        self.applyOwnerFlag(entry)
        self.queueOwnerFlag(entry)

    def handOver(self, entry, source):
        # the old owner's rows in memory go in under it first, the way forget writes them
        pending = entry.pending
        entry.pending = []
        for row in pending:
            self.process(entry, row)
        self.flushHeld(entry)
        # the old owner's rows and wake flag the database didn't take are tried once more while it still owns the key, since a retry after the gap would save them as the new owner's
        if (entry.unsavedRows or "wakeSupport" in entry.pendingFlags):
            waits = None if self.store is None else self.store.expireWaits()
            if (self.ensureLoaded(entry, force=True)):
                self.saveFlags(entry)
            if (waits is not None):
                self.store.keepWaits(waits)
                self.schedule()
        # the level a reload carries is already saved, and a reopen inside that load carries it again, so it's never saved under the old owner
        entry.carried = None
        # rows still unsaved can't go in after the new owner's rows without breaking their order, so they're dropped
        if (entry.unsavedRows):
            count = len(entry.unsavedRows)
            printLine("Mouse " + hidpp.escapedText(entry.key) + " lost " + ("a row" if count == 1 else str(count) + " rows") + " the history didn't take when it moved to " + source)
        entry.unsavedRows = []
        entry.queueFailed = False
        entry.loadedWake = None
        # the wake flag belongs to the source that sent it, while reports on its own are about the mouse
        entry.pendingFlags.pop("wakeSupport", None)
        entry.source = source
        # a HID++ read is never compared with a UPower level for a missed step
        entry.latest = None
        entry.latestBroken = True
        entry.needsGap = True
        entry.track.boundary = True
        self.sourceState(entry.key, source).kept = None
        self.applyOwnerFlag(entry)
        self.queueOwnerFlag(entry)

    def queueOwnerFlag(self, entry):
        # a flag its source learned while the other one had the key was only remembered, so the database gets it now even when the row already names this source
        state = self.sources.get(entry.key, {}).get(entry.source)
        if (state is None or state.flag is UNSET or state.flag is None):
            return
        entry.pendingFlags["wakeSupport"] = state.flag

    def afterQuiet(self, entry):
        # once the owner goes quiet, the other source's kept reading takes the key when it's newer than the owner's newest reading, dated now
        if (self.inWait() or entry.source is None):
            return False
        states = self.sources.get(entry.key, {})
        owner = states.get(entry.source)
        other = states.get(otherSource(entry.source))
        if (other is None or other.kept is None):
            return False
        kept = other.kept
        if (owner is not None and owner.readAt is not None and kept.arrived <= owner.readAt):
            return False
        self.handOver(entry, otherSource(entry.source))
        self.writeKept(entry, kept)
        return True

    def writeKept(self, entry, kept):
        # dated when its source gets the key, so its row can't land before the old owner's last one
        row = readingRow(kept.reading, kept.origin, int(self.clock()), self.monotonic(), self.bootNow())
        if (kept.name and kept.name != entry.name):
            entry.name = kept.name
            entry.nameChanged = True
        self.write(entry, row)
        entry.latest = row
        entry.latestBroken = False

    def cantRead(self, key, pathKey=False, arrived=None):
        # HID++ lost the mouse by a route that saves no marker, so only its quiet time moves, though a quiet time that hands the key to UPower writes UPower's kept reading after a gap
        self.followClock()
        self.followWait()
        entry = self.entries.get(key)
        if (pathKey or (entry is not None and not entry.persist)):
            return
        # a key neither source holds has nothing to hand over, and nothing would drop the state a quiet time made for it
        if (entry is None and key not in self.sources):
            return
        self.noteQuiet(key, SOURCE_HIDPP, self.monotonic() if arrived is None else arrived)
        if (entry is not None and entry.source == SOURCE_HIDPP and self.afterQuiet(entry)):
            self.schedule()

    def setWakeSupport(self, key, supported, pathKey=False, source=SOURCE_HIDPP):
        # None is a lookup that didn't answer, which leaves the saved flag as it is and counts wakes as unseen until one answers
        self.followClock()
        self.followWait()
        entry = self.entryFor(key, pathKey)
        if (not entry.persist):
            if (not self.claimPath(entry, source)):
                return
        else:
            # the call is kept for its source even when another owns the key, so it's the flag that source brings when it takes the key
            self.sourceState(key, source).flag = supported
            if (not self.admit(entry, source, EVENT_FLAG, self.monotonic())):
                return
        if (supported is None):
            entry.track.wakesUnseen = True
            # a flag this source sent earlier in the run isn't saved yet while the row names the other source, so it can't stand in for the one that didn't answer
            if (entry.source != entry.savedSource):
                entry.track.wakeSupport = False
            self.ensureLoaded(entry)
            return
        if (entry.track.wakesUnseen and entry.track.step is not None):
            # the step in progress began while a sleep could pass unseen
            entry.track.step.broken = True
        entry.track.wakesUnseen = False
        entry.track.wakeSupport = supported
        entry.pendingFlags["wakeSupport"] = supported
        self.saveFlags(entry)

    def saveFlags(self, entry):
        if (not self.ensureLoaded(entry) or not entry.pendingFlags):
            return
        try:
            with self.store.transaction() as db:
                self.writeFlags(db, entry)
        except sqlite3.Error as error:
            self.writeFailed(entry, error)
            return
        if ("wakeSupport" in entry.pendingFlags):
            entry.savedWakeSupport = bool(entry.pendingFlags["wakeSupport"])
        entry.pendingFlags = {}

    def writeFlags(self, db, entry):
        if ("wakeSupport" in entry.pendingFlags):
            if (entry.source == entry.savedSource):
                db.execute("update mice set wakeSupport = ? where id = ?", (int(entry.pendingFlags["wakeSupport"]), entry.mouseId))
            else:
                # the row's flag belongs to the source it names, so this one is saved with its own source's first reading instead, from the track
                del entry.pendingFlags["wakeSupport"]
        if ("reportsItselfSince" in entry.pendingFlags):
            DbWriter(db, entry.mouseId, self.store.sessionSource, self.store.trackPercents).updateReportsItself(entry.pendingFlags["reportsItselfSince"])

    def addReading(self, key, reading, origin, name=None, source=SOURCE_HIDPP, pathKey=False, at=None, arrived=None):
        self.followClock()
        self.followWait()
        at = self.clock() if at is None else at
        # a report carries the moment the worker read it, which can be well before the Qt thread gets to it
        arrived = self.monotonic() if arrived is None else arrived
        elapsed = self.bootNow()
        entry = self.entryFor(key, pathKey)
        if (not entry.persist):
            if (not self.claimPath(entry, source)):
                return
        else:
            compareAt = arrived
            if (source == SOURCE_UPOWER):
                state = self.sourceState(key, source)
                seen = (reading.percent, reading.level, reading.charging)
                # values first seen before the newest quiet point were read before the mouse slept, so the same values after it are a new reading
                if (seen == state.seen and (state.quietAt is None or state.seenAt >= state.quietAt)):
                    compareAt = state.seenAt
                else:
                    state.seen = seen
                    state.seenAt = arrived
            if (not self.admit(entry, source, EVENT_READING, compareAt, KeptReading(reading, origin, name, compareAt))):
                # a reading kept through the wait is settled on the timer, which may be the next thing to run
                self.schedule()
                return
        if (name and name != entry.name):
            entry.name = name
            entry.nameChanged = True
        row = readingRow(reading, origin, at, arrived, elapsed)
        if (origin == ORIGIN_READ):
            self.checkMissedStep(entry, row)
        entry.latest = row
        entry.latestBroken = False
        entry.pending.append(row)
        self.schedule()

    def bootNow(self):
        return None if self.boottime is None else self.boottime()

    def followClock(self):
        if (self.boottime is None):
            return
        offset = self.clock() - self.boottime()
        previous = self.offset
        # comparing each look with the one before keeps the slow slewing of the wall clock from adding up to a step
        self.offset = offset
        if (previous is None or abs(offset - previous) <= CLOCK_STEP_SECONDS):
            return
        moved = round(offset - previous)
        for entry in list(self.entries.values()):
            self.shiftEntry(entry, moved)

    def shiftEntry(self, entry, moved):
        # the rows waiting were dated on the wall clock before the step too
        entry.pending = [replace(row, at=row.at + moved) for row in entry.pending]
        if (entry.held is not None):
            entry.held = replace(entry.held, at=entry.held.at + moved)
        firstUnsaved = entry.unsavedRows[0].at if entry.unsavedRows else None
        entry.unsavedRows = [replace(row, at=row.at + moved) for row in entry.unsavedRows]
        if (entry.carried is not None):
            entry.carried = replace(entry.carried, at=entry.carried.at + moved)
        # a flag date set by a row still waiting moves with that row
        if (not entry.loaded and firstUnsaved is not None and entry.pendingFlags.get("reportsItselfSince") is not None and entry.pendingFlags["reportsItselfSince"] >= firstUnsaved):
            entry.pendingFlags["reportsItselfSince"] += moved
        if (not entry.loaded or not entry.runTracked or entry.runSince is None):
            return
        since = entry.runSince
        tracked = entry.runAfter is None or since + moved > entry.runAfter
        if (not self.store.canSave() or self.opened != self.store.opened):
            # the rows this run saved keep their dates, as rows do when the clock is set while nothing runs, and loading again tracks the run from its next row, so only a copy moves and the committed snapshot still matches them
            entry.track = entry.track.copy()
            entry.track.shift(since, moved)
            self.unload(entry, keepLevel=True)
            return
        try:
            with self.store.transaction() as db:
                DbWriter(db, entry.mouseId, self.store.sessionSource, self.store.trackPercents).shift(since, moved)
        except sqlite3.Error as error:
            entry.track = entry.track.copy()
            entry.track.shift(since, moved)
            self.writeFailed(entry, error)
            # the rows kept their dates, so the track is loaded from them again, and the next reading loads it even at the same level
            self.unload(entry)
            entry.track.boundary = True
            return
        entry.track.shift(since, moved)
        if (entry.pendingFlags.get("reportsItselfSince") is not None and entry.pendingFlags["reportsItselfSince"] >= since):
            entry.pendingFlags["reportsItselfSince"] += moved
        entry.runSince = since + moved
        entry.runTracked = tracked
        # a reply cached before the move holds the old dates, so the move counts as a saved change
        self.revisions += 1
        entry.revision = self.revisions
        self.changed.emit(entry.key)

    def checkMissedStep(self, entry, row):
        base = entry.latest
        # a read after a marker isn't compared, since the mouse may have charged elsewhere or while the PC was off
        # memory knows the saved flag once a load put it in the track, while before that a clear goes in with the load
        if ((entry.track.reportsItselfSince is None and entry.knowsSavedFlag) or base is None or entry.latestBroken):
            return
        if (base.percent is None or row.percent is None or abs(row.percent - base.percent) < CLEAR_POINTS):
            return
        # the mouse moved two points without a battery event, so it doesn't report every step after all
        entry.track.reportsItselfSince = None
        entry.pendingFlags["reportsItselfSince"] = None
        # a mouse not loaded yet saves the clear with this reading's own load, since loading here too would wait on a held lock twice
        if (entry.loaded):
            self.saveFlags(entry)

    def addMarker(self, key, origin, source=SOURCE_HIDPP, pathKey=False, at=None, arrived=None):
        self.followClock()
        self.followWait()
        at = int(self.clock() if at is None else at)
        arrived = self.monotonic() if arrived is None else arrived
        entry = self.entryFor(key, pathKey)
        if (not entry.persist):
            if (not self.claimPath(entry, source)):
                return
        elif (not self.admit(entry, source, EVENT_QUIET if origin == ORIGIN_ASLEEP else EVENT_MARKER, arrived)):
            return
        marker = Row(at, origin, arrived=arrived, elapsed=self.bootNow())
        if (origin == ORIGIN_WAKE):
            early = [row for row in entry.pending if row.arrived < arrived - WAKE_SET_SECONDS]
            late = [row for row in entry.pending if row.arrived >= arrived - WAKE_SET_SECONDS]
        else:
            early = list(entry.pending)
            late = []
        entry.pending = []
        for row in early:
            self.process(entry, row)
        self.flushHeld(entry)
        self.write(entry, marker)
        # a reading this close before the wake belongs to the wake set, so it goes in after the wake row and at its time
        for row in late:
            self.process(entry, Row(at, row.origin, row.percent, row.level, row.charging, row.power, row.millivolts, row.arrived, marker.elapsed))
        entry.latestBroken = True
        if (entry.persist and origin == ORIGIN_ASLEEP):
            self.afterQuiet(entry)
        self.schedule()

    def tick(self):
        self.followClock()
        self.followWait()
        now = self.monotonic()
        for entry in list(self.entries.values()):
            while (entry.pending and entry.pending[0].arrived <= now - WAKE_SET_SECONDS):
                self.process(entry, entry.pending.pop(0))
            if (entry.held is not None and entry.lastWriteAt is not None and now >= entry.lastWriteAt + HOLD_SECONDS):
                self.flushHeld(entry)
        if (self.store is not None):
            retry = self.store.retryAt()
            if (retry is not None and now >= retry):
                self.ready()
            for entry in list(self.entries.values()):
                if (self.waitsToSave(entry) and self.store.canSave() and (entry.retryAt is None or now >= entry.retryAt)):
                    self.retrySave(entry, now)
                    # a mouse that left while its rows waited goes once they're saved, unless a source has it again
                    if (entry.persist and entry.key not in self.sources and not self.waitsToSave(entry)):
                        del self.entries[entry.key]
        if (self.watching() and now >= self.store.beatAt + HEARTBEAT_SECONDS):
            self.store.beat()
        self.schedule()

    def waitsToSave(self, entry):
        # a mouse the new mice budget left out saves its flags with its next reading, so only a mouse with a row is retried for flags alone
        return entry.persist and (bool(entry.unsavedRows) or entry.carried is not None or (bool(entry.pendingFlags) and entry.mouseId is not None))

    def retrySave(self, entry, now):
        entry.retryAt = now + OPEN_RETRY_SECONDS
        # loading saves the rows memory holds first, in the order they came
        if (not self.ensureLoaded(entry, force=True)):
            return
        copy = entry.carried
        if (copy is None):
            self.saveFlags(entry)
            return
        # a mouse whose readings don't change never reaches a write, so the level a reopen carries is saved here
        try:
            dated = self.datedRows(entry, [copy])
        except sqlite3.Error as error:
            self.writeFailed(entry, error)
            return
        if (not self.commit(entry, dated)):
            # the copy goes back to where it waited, never into the rows, since the database already has it
            self.unload(entry)
            entry.carried = copy

    def watching(self):
        # a machine with no mouse in the history has nothing to keep a heartbeat for
        return self.store is not None and self.store.canSave() and any(entry.loaded for entry in self.entries.values())

    def schedule(self):
        if (self.timer is None):
            return
        due = []
        for entry in self.entries.values():
            if (entry.pending):
                due.append(entry.pending[0].arrived + WAKE_SET_SECONDS)
            if (entry.held is not None and entry.lastWriteAt is not None):
                due.append(entry.lastWriteAt + HOLD_SECONDS)
        if (self.watching()):
            due.append(self.store.beatAt + HEARTBEAT_SECONDS)
        if (self.store is not None):
            retry = self.store.retryAt()
            if (retry is not None):
                due.append(retry)
            if (self.store.canSave()):
                due += [self.monotonic() if entry.retryAt is None else entry.retryAt for entry in self.entries.values() if self.waitsToSave(entry)]
        if (not self.waitSettled and any(states.get(SOURCE_UPOWER) is not None and states[SOURCE_UPOWER].kept is not None for states in self.sources.values())):
            due.append(self.startedAt + self.startupWait)
        if (not due):
            self.timer.stop()
            return
        wait = min(due) - self.monotonic()
        self.timer.start(max(1, int(wait * 1000) + 1))

    def stop(self):
        self.followClock()
        # rows and flags the history doesn't have yet are lost at a stop, so the store's waits end for them, while a carried level is already saved
        if (self.store is not None and any(entry.persist and (entry.unsavedRows or entry.pendingFlags or entry.pending or entry.held is not None) for entry in self.entries.values())):
            self.store.expireWaits()
            self.ready()
        for entry in self.entries.values():
            pending = entry.pending
            entry.pending = []
            for row in pending:
                self.process(entry, row)
            self.flushHeld(entry)
            # the retry wait can still be running when the store takes saves again, so rows waiting get one more try
            if (self.waitsToSave(entry) and self.store is not None and self.store.canSave()):
                self.retrySave(entry, self.monotonic())
            if (entry.unsavedRows):
                count = len(entry.unsavedRows)
                printLine("Mouse " + hidpp.escapedText(entry.key) + " lost " + ("a row" if count == 1 else str(count) + " rows") + " the history didn't take before the service stopped")
        # a clean stop saves when it stopped, so a mouse whose source writes no gap row on the way out still gets one at the next start
        if (self.watching()):
            self.store.beat()
        if (self.timer is not None):
            self.timer.stop()
        if (self.store is not None):
            self.store.closeQuietly()

    def process(self, entry, row):
        if (entry.track.boundary and entry.held is not None):
            # a reading held from before the boundary goes in ahead of the newer one
            self.flushHeld(entry)
        saved = entry.track.last
        if (entry.track.boundary or saved is None):
            # the first reading after a marker is always written, so the level the mouse woke at is known
            self.write(entry, row)
            return
        if (entry.held is not None):
            if (not differs(row, saved)):
                # a reading that flickered away and came back leaves nothing behind
                entry.held = None
                return
            if (changesCodeOrPower(row, saved)):
                self.flushHeld(entry)
                self.write(entry, row)
                return
            entry.held = row
            return
        if (not differs(row, saved)):
            return
        if (changesCodeOrPower(row, saved) or entry.lastWriteAt is None or row.arrived - entry.lastWriteAt >= HOLD_SECONDS):
            self.write(entry, row)
            return
        entry.held = row

    def flushHeld(self, entry):
        if (entry.held is None):
            return
        row = entry.held
        entry.held = None
        self.write(entry, row)

    def ensureLoaded(self, entry, force=False):
        if (not entry.persist or not self.ready()):
            return False
        if (entry.loaded):
            return True
        # each try loads and saves every row waiting, so after one fails only the retry wait, a handover, or a stop tries again
        if (entry.unsavedRows and entry.queueFailed and not force and entry.retryAt is not None and self.monotonic() < entry.retryAt):
            return False
        memory = entry.track
        flags = dict(entry.pendingFlags)
        knew = entry.knowsSavedFlag
        try:
            self.load(entry)
        except sqlite3.Error as error:
            self.writeFailed(entry, error)
        if (not entry.loaded):
            return False
        if (self.saveUnsaved(entry, flags)):
            return True
        # memory took every row when it came, with what it knew then, so a failed save leaves it as it was
        entry.queueFailed = True
        self.unload(entry)
        entry.track = memory
        entry.pendingFlags = flags
        entry.knowsSavedFlag = knew
        # the load learned the saved flag, which the rows still to come are judged with, as after any load
        self.applyOwnerFlag(entry)
        return False

    def saveUnsaved(self, entry, flags):
        rows = entry.unsavedRows
        if (not rows):
            entry.loadedWake = None
            return True
        try:
            dated = self.datedRows(entry, rows)
        except sqlite3.Error as error:
            self.writeFailed(entry, error)
            return False
        return self.commit(entry, dated, flags)

    def datedRows(self, entry, rows):
        # the reopen's gap can go in ahead of the first row, though never after now, since a row saved while the clock was ahead can be newer, and no row goes in before the one ahead of it
        newest = newestRow(self.store.db, entry.mouseId)
        first = rows[0]
        if (newest is not None):
            at = min(newest[0], int(self.clock()))
            if (at > first.at):
                first = replace(first, at=at)
                if (newest == (at, ORIGIN_GAP)):
                    entry.needsGap = False
        dated = [first]
        for row in rows[1:]:
            dated.append(row if row.at >= dated[-1].at else replace(row, at=dated[-1].at))
        return dated

    def load(self, entry):
        db = self.store.db
        found = db.execute("select id, reportsItselfSince, wakeSupport, source from mice where key = ?", (entry.key,)).fetchone()
        if (found is None and not self.takeNewMouse()):
            # the mouse waits in memory like one whose history is closed, and its first saved row follows a gap
            entry.needsGap = True
            self.store.say("More new mice showed up than the history adds at once, so some aren't saved yet", FAILED_NEW_MICE)
            return
        if (found is None):
            # a mouse saved first after an outage was seen when its first row waiting came
            firstSeen = min([int(self.clock())] + [row.at for row in entry.unsavedRows[:1]])
            with self.store.transaction():
                cursor = db.execute("insert into mice (key, name, source, firstSeen, reportsItselfSince, wakeSupport) values (?, ?, ?, ?, ?, ?)", (entry.key, entry.name, entry.source, firstSeen, entry.track.reportsItselfSince, int(entry.track.wakeSupport)))
            entry.mouseId = cursor.lastrowid
            if (entry.loadedWake is None):
                entry.loadedWake = (False, None)
            entry.savedSource = entry.source
            entry.savedWakeSupport = bool(entry.track.wakeSupport)
            entry.runSince = firstSeen
            entry.runAfter = None
            # a row made after some were left out means they're being saved again
            self.store.works(FAILED_NEW_MICE, "New mice are saved to the history again")
            track = Track(entry.track.wakeSupport, entry.track.reportsItselfSince)
        else:
            entry.mouseId = found[0]
            if (entry.loadedWake is None):
                entry.loadedWake = (bool(found[2]), found[3])
            entry.savedSource = found[3]
            entry.savedWakeSupport = bool(found[2])
            track = Track(bool(found[2]), found[1])
            # a flag change made while the history wasn't open is newer than the saved one
            track.reportsItselfSince = entry.pendingFlags.get("reportsItselfSince", track.reportsItselfSince)
            with self.store.transaction():
                db.execute("update mice set name = coalesce(?, name) where id = ?", (entry.name, entry.mouseId))
                self.writeFlags(db, entry)
            if ("wakeSupport" in entry.pendingFlags):
                entry.savedWakeSupport = bool(entry.pendingFlags["wakeSupport"])
            saved = savedTrack(db, entry.mouseId, self.store.trackPercents)
            if (saved is not None):
                track.last = Row(*(saved[name] for name in ("at", "origin", "percent", "level", "charging", "power", "millivolts")))
                track.lastPower = saved["lastPower"]
            else:
                # a history an older release wrote last has no saved state to trust, so the newest dates stand in for the order the rows were saved in
                last = db.execute("select at, origin, percent, level, charging, power, millivolts from readings where mouseId = ? and origin in (0, 1, 5) order by at desc, seq desc limit 1", (entry.mouseId,)).fetchone()
                if (last is not None):
                    track.last = Row(*last)
                power = db.execute("select power from readings where mouseId = ? and power is not null order by at desc, seq desc limit 1", (entry.mouseId,)).fetchone()
                track.lastPower = None if power is None else power[0]
            track.session = self.loadOpenSession(db, entry.mouseId, saved, int(self.clock()), self.bootNow(), entry.savedSource)
            if (saved is not None and saved.get("percents") is not None):
                # the track's own percents were cleared at the last source boundary, which the newest readings know nothing of
                track.percents.extend(saved["percents"])
            else:
                # the newest readings are enough to tell, and reading them all would scan a coarse mouse's whole history at every load
                track.percents.extend(reversed(newestPercents(db, entry.mouseId)))
            track.coarse = all(percent % COARSE_STEP == 0 for percent in track.percents)
            # a step during this run moves only rows it saves, so nothing older than the newest date saved before it
            entry.runSince = None
            entry.runAfter = db.execute("select max(at) from readings where mouseId = ?", (entry.mouseId,)).fetchone()[0]
            # what happened while nothing was watching is unknown, so the first row after loading follows a gap row
            entry.needsGap = True
            committed = entry.committed
            if (committed is not None and committed.session is not None and track.session is not None and (committed.session.id, committed.session.startAt, committed.last) == (track.session.id, track.session.startAt, track.last)):
                track.rebound = committed.rebound
                track.session.settleAt = committed.session.settleAt
                track.session.settleElapsed = committed.session.settleElapsed
        entry.runTracked = True
        track.boundary = True
        entry.track = track
        entry.committed = track
        entry.loaded = True
        entry.knowsSavedFlag = True
        entry.pendingFlags = {}
        # the saved row's flag can be another source's, so the owner's own call from this run goes over it
        self.applyOwnerFlag(entry)

    def loadOpenSession(self, db, mouseId, saved, now, elapsed, mouseSource):
        sourceColumn = ", coalesce(source, " + SESSION_START_SOURCE + ")" if self.store.sessionSource else ", " + SESSION_START_SOURCE
        found = db.execute("select id, kind, startAt, startPercent, readingCount, slowCount, errorCount, inferred" + sourceColumn + " from sessions where mouseId = ? and endAt is null order by id desc limit 1", (mouseId,)).fetchone()
        if (found is None):
            return None
        sessionId, kind, startAt, startPercent, readingCount, slowCount, errorCount, inferred, source = found
        session = Session(kind, Row(startAt, ORIGIN_READ, startPercent), inferred=bool(inferred))
        session.id = sessionId
        # the start row stands in for a reading, so the source comes from the session, or from the reading it started with when it saved none, and from the mouse when neither says
        session.source = mouseSource if source is None else source
        session.readingCount = readingCount
        session.slowCount = slowCount
        session.errorCount = errorCount
        # a charge a code started is the only kind a code 0 ends, and a saved charge that isn't inferred was started by one
        session.fromCode = (kind == CHARGE and not inferred)
        if (saved is not None and saved["session"] == sessionId):
            # every reading goes into the session open when it comes, so the session's last reading is the mouse's
            session.powers = saved["powers"]
            session.lowest = saved["lowest"]
            session.lastAt = saved["at"]
            session.lastPercent = saved["lastPercent"]
        else:
            self.countOpenSession(db, mouseId, session, readingCount)
        # an earlier run's start has no boot clock reading, so it goes on this run's as long ago as the wall clock says, or, when the wall clock is behind the session's own last reading, as long as its saved readings span
        if (elapsed is not None):
            session.startElapsed = elapsed - max(0, max(now, session.lastAt) - startAt)
        return session

    def countOpenSession(self, db, mouseId, session, readingCount):
        # the session's readings are the last readingCount saved, which leaves out one the session before it saved in the same second, and its powers are counted in order so a tie goes to the power seen first, as it would have without the restart
        counted = db.execute("select power, percent from readings where mouseId = ? and at >= ? and origin in (0, 1, 5) order by at desc, seq desc limit ?", (mouseId, session.startAt, readingCount)).fetchall()
        session.powers = Counter(power for power, percent in reversed(counted) if power is not None)
        session.lowest = min((percent for power, percent in counted if percent is not None), default=None)
        # a mouse that reports only voltage or a rough level has no percent, so the last time comes from any reading
        lastAt = db.execute("select at from readings where mouseId = ? and at >= ? and origin in (0, 1, 5) order by at desc, seq desc limit 1", (mouseId, session.startAt)).fetchone()
        if (lastAt is not None):
            session.lastAt = lastAt[0]
        lastPercent = db.execute("select percent from readings where mouseId = ? and at >= ? and percent is not null order by at desc, seq desc limit 1", (mouseId, session.startAt)).fetchone()
        if (lastPercent is not None):
            session.lastPercent = lastPercent[0]

    def write(self, entry, row):
        # one mouse never gets two sources' readings mixed in, so a reading from the source that doesn't own the key is left out
        rowSource = sourceOf(row.origin)
        if (rowSource is not None and rowSource != entry.source):
            return
        row = replace(row, wakeFlag=self.ownerFlag(entry))
        # the level a reload carries is already saved, so a marker never puts it in again ahead of itself
        if (row.origin in MARKER_ORIGINS):
            entry.carried = None
        # loading saves the rows memory holds first, so this one goes in after them
        if (not self.ensureLoaded(entry)):
            self.keepInMemory(entry, row)
            return
        if (not self.takeBudget(entry)):
            # a row left out is handled like a failed write, so the next one saved follows a gap and nothing across it counts as whole
            entry.needsGap = True
            self.store.say("Mouse " + hidpp.escapedText(entry.key) + " sent more changes than the history saves, so some were left out", FAILED_BUDGET + entry.key)
            return
        if (not self.commit(entry, [row])):
            self.keepInMemory(entry, row)

    def commit(self, entry, rows, queuedFlags=None):
        try:
            with self.store.transaction() as db:
                writer = DbWriter(db, entry.mouseId, self.store.sessionSource, self.store.trackPercents)
                if (entry.nameChanged):
                    db.execute("update mice set name = ? where id = ?", (entry.name, entry.mouseId))
                self.writeFlags(db, entry)
                # only a reading saves a new source, so a claim with nothing but a marker or a flag leaves the saved one, and the flag goes with it since it's that source's own
                savesSource = any(sourceOf(row.origin) is not None for row in rows) and entry.savedSource != entry.source
                savedFlag = entry.track.wakeSupport
                if (savesSource):
                    db.execute("update mice set source = ?, wakeSupport = ? where id = ?", (entry.source, int(savedFlag), entry.mouseId))
                track = entry.track.copy()
                if (entry.needsGap and rows[0].origin != ORIGIN_GAP):
                    track.applyMarker(Row(rows[0].at, ORIGIN_GAP, elapsed=rows[0].elapsed), writer)
                for row in rows:
                    if (queuedFlags is not None):
                        self.takeWakeFlag(entry, track, row.wakeFlag, entry.loadedWake)
                    self.apply(track, row, writer)
                if (queuedFlags is not None):
                    # the track goes on with the flag its source has now
                    self.takeWakeFlag(entry, track, self.ownerFlag(entry), (entry.savedWakeSupport, entry.savedSource))
                    # memory took each row when it came, so its last call on reports on its own stands over a replay of older drops
                    if ("reportsItselfSince" in queuedFlags and queuedFlags["reportsItselfSince"] != track.reportsItselfSince):
                        track.reportsItselfSince = queuedFlags["reportsItselfSince"]
                        writer.updateReportsItself(track.reportsItselfSince)
                writer.saveTrack(track, rows[-1])
        except sqlite3.Error as error:
            # the rollback undid the database, so the caller keeps the rows in memory as it would with the history closed
            self.writeFailed(entry, error)
            return False
        entry.needsGap = False
        entry.nameChanged = False
        if ("wakeSupport" in entry.pendingFlags):
            entry.savedWakeSupport = bool(entry.pendingFlags["wakeSupport"])
        entry.pendingFlags = {}
        entry.unsavedRows = []
        entry.carried = None
        entry.retryAt = None
        entry.queueFailed = False
        entry.loadedWake = None
        entry.track = track
        entry.committed = track
        if (savesSource):
            # each saved switch gets its line, while say would skip one that repeats an earlier switch in this run
            printLine("Mouse " + hidpp.escapedText(entry.key) + "'s history now comes from " + entry.source + " instead of " + entry.savedSource)
            entry.savedSource = entry.source
            entry.savedWakeSupport = bool(savedFlag)
        if (entry.runTracked):
            earliest = min(row.at for row in rows)
            entry.runSince = earliest if entry.runSince is None else min(entry.runSince, earliest)
            entry.runTracked = entry.runAfter is None or entry.runSince > entry.runAfter
        self.revisions += 1
        entry.revision = self.revisions
        # only a budget back to full counts as over, so a slow flood that keeps nibbling at it can't fill the journal with pairs of lines
        if (entry.budget >= WRITE_BURST - 1):
            self.store.works(FAILED_BUDGET + entry.key, "Mouse " + hidpp.escapedText(entry.key) + "'s changes are saved again")
        for row in rows:
            self.noteWrite(entry, row)
        self.changed.emit(entry.key)
        return True

    def keepInMemory(self, entry, row):
        if (entry.persist and entry.loaded):
            # the database went away under a loaded mouse, or didn't take its row, so it's loaded again once it's back, after a gap
            self.unload(entry)
        track = entry.track.copy()
        self.apply(track, row, NullWriter())
        flagChanged = (track.reportsItselfSince is None) != (entry.track.reportsItselfSince is None)
        if (flagChanged and entry.persist):
            entry.pendingFlags["reportsItselfSince"] = track.reportsItselfSince
        if (entry.persist):
            self.queueUnsaved(entry, row)
        entry.track = track
        self.noteWrite(entry, row)
        # nothing was saved, so the revision stays, but the service still has to pick up the new flag
        if (flagChanged):
            self.changed.emit(entry.key)

    def queueUnsaved(self, entry, row):
        # a newer row takes the place of the level a reload carries, which the database already has
        entry.carried = None
        # a history that won't open this run saves nothing, so nothing is kept for it
        if (self.store is None or self.store.neverOpens()):
            entry.unsavedRows = []
            return
        entry.unsavedRows.append(row)
        if (len(entry.unsavedRows) > UNSAVED_ROWS):
            self.trimUnsaved(entry)

    def trimUnsaved(self, entry):
        rows = entry.unsavedRows
        # the rest of the outage is saved as a gap, which counts none of it as awake, since even a reading that repeats the one before it can hold a charging error or end an unseen sleep
        rows.pop()
        if (rows[-1].origin != ORIGIN_GAP):
            rows[-1] = Row(rows[-1].at, ORIGIN_GAP, arrived=rows[-1].arrived, elapsed=rows[-1].elapsed, wakeFlag=rows[-1].wakeFlag)
        self.store.say("Mouse " + hidpp.escapedText(entry.key) + " sent more changes than memory keeps while the history isn't saving, so the rest are left out after a gap", FAILED_SAVE)

    def takeNewMouse(self):
        now = self.monotonic()
        if (self.newMiceAt is not None):
            self.newMice = min(NEW_MICE_BURST, self.newMice + (now - self.newMiceAt) / NEW_MICE_REFILL_SECONDS)
        self.newMiceAt = now
        if (self.newMice < 1):
            return False
        self.newMice -= 1
        return True

    def takeBudget(self, entry):
        now = self.monotonic()
        if (entry.budgetAt is not None):
            entry.budget = min(WRITE_BURST, entry.budget + (now - entry.budgetAt) / WRITE_REFILL_SECONDS)
        entry.budgetAt = now
        if (entry.budget < 1):
            return False
        entry.budget -= 1
        return True

    def noteWrite(self, entry, row):
        # a wake set's reading or a search's reading can have come in before the row written last, and the hold still counts from the latest write
        if (row.arrived is not None and (entry.lastWriteAt is None or row.arrived > entry.lastWriteAt)):
            entry.lastWriteAt = row.arrived

    def apply(self, track, row, writer):
        if (row.origin in MARKER_ORIGINS):
            track.applyMarker(row, writer)
        else:
            track.applyReading(row, writer)

    def writeFailed(self, entry, error):
        entry.needsGap = True
        entry.retryAt = self.monotonic() + OPEN_RETRY_SECONDS
        if (isCorruption(error)):
            self.markCorrupt(error)
            self.unload(entry, keepLevel=True)
            return
        self.store.say("Couldn't save to the history: " + describe(error), FAILED_SAVE)
        self.schedule()


class HistoryUnavailable(Exception):
    pass


def drainBucket(percent):
    return (percent + 9) // 10 * 10 if 21 <= percent <= 80 else None


def chargeBucket(percent):
    return percent // 10 * 10 if 20 <= percent <= 79 else None


def monthOf(at):
    moment = time.gmtime(at)
    return "%04d-%02d" % (moment.tm_year, moment.tm_mon)


def bucketEntries(rows, bucketOf, buckets, sessionSteps=SESSION_STEPS):
    # one figure per session and bucket, the median of its steps there, kept in the order the sessions came
    perBucket = {bucket: {} for bucket in buckets}
    for sessionId, fromPercent, minutes in rows:
        bucket = bucketOf(fromPercent)
        if (bucket is None):
            continue
        perBucket[bucket].setdefault(sessionId, []).append(minutes)
    return [bucketEntry(bucket, [statistics.median(values) for values in perBucket[bucket].values() if len(values) >= sessionSteps]) for bucket in buckets]


def baselineAndWindows(figures, baselineSessions, windowSessions):
    # the baseline is the first sessions, and the three windows end at the newest session and the two before it, so they overlap each other but never the baseline
    first = statistics.median(figures[:baselineSessions]) if len(figures) >= baselineSessions else None
    last = None
    if (len(figures) >= baselineSessions + windowSessions + WINDOWS - 1):
        last = [statistics.median(figures[len(figures) - windowSessions - back:len(figures) - back]) for back in range(WINDOWS)]
    return first, last


def bucketEntry(bucket, figures):
    first, last = baselineAndWindows(figures, BASELINE_SESSIONS, WINDOW_SESSIONS)
    earlyFirst, earlyLast = baselineAndWindows(figures, EARLY_BASELINE_SESSIONS, EARLY_WINDOW_SESSIONS)
    return {"bucket": bucket, "sessions": len(figures), "first": first, "last": last, "earlyFirst": earlyFirst, "earlyLast": earlyLast}


def emptyHistory(key):
    return {"version": HISTORY_VERSION, "key": key, "name": None, "source": None, "firstSeen": None, "reportsItself": False, "wakeSupport": False, "wakesVisible": True, "open": None, "drain": {"buckets": bucketEntries([], drainBucket, DRAIN_BUCKETS), "largeSteps": False, "wearLargeSteps": False}, "charge": [], "lastCharge": None, "lastError": None, "monthly": [], "sessionColumns": list(SESSION_COLUMNS), "sessions": [], "recent": [], "recentEstimated": [], "recentReadings": False, "chargeProfile": []}


def readSummary(db, entry, key, now, sessionSource=False):
    found = db.execute("select id, name, source, firstSeen, reportsItselfSince, wakeSupport from mice where key = ?", (key,)).fetchone()
    if (found is None):
        return emptyHistory(key)
    mouseId, name, source, firstSeen, reportsItselfSince, wakeSupport = found
    summary = emptyHistory(key)
    summary.update({"name": name, "source": source, "firstSeen": firstSeen, "reportsItself": reportsItselfSince is not None, "wakeSupport": bool(wakeSupport)})
    # memory holds the owner's flags, which go over the saved row only while it names the owner, so one source's flag never shows as the other's
    owned = entry is not None and entry.source == source
    if (owned and entry.loaded):
        # a flag change that couldn't be saved yet is in memory, and the next transaction that succeeds saves it
        summary["reportsItself"] = entry.track.reportsItselfSince is not None
        summary["wakeSupport"] = entry.track.wakeSupport
    elif (owned):
        # a track that was never loaded holds defaults, so only the changes waiting to be saved go over the saved row
        if ("reportsItselfSince" in entry.pendingFlags):
            summary["reportsItself"] = entry.pendingFlags["reportsItselfSince"] is not None
        if ("wakeSupport" in entry.pendingFlags):
            summary["wakeSupport"] = bool(entry.pendingFlags["wakeSupport"])
    # a lookup that hasn't answered keeps the saved wakeSupport, while no drop can be measured until one does
    summary["wakesVisible"] = not owned or not entry.track.wakesUnseen
    summary["open"] = openSummary(db, mouseId)
    # sessions are numbered in the order they were saved, which their dates lose once a reboot sets the clock back behind them, and the wear checks compare the first sessions with the newest
    # the wear check compares sessions of the source reading the mouse now, so a switch can't set one source's pace against the other's, and a session saved with no source yet counts as that source
    # a history without the column can't tell the two sources' sessions apart, so its wear check waits for the open that adds it
    scope = " and 0"
    scopeArgs = ()
    if (sessionSource):
        scope = " and steps.session in (select id from sessions where mouseId = ? and (source = ? or source is null))"
        scopeArgs = (mouseId, source)
    drops = db.execute("select session, fromPercent, minutesPerPercent from steps where mouseId = ? and kind = 0 and unbroken = 1 and fromPercent <= 80 and toPercent >= 20" + scope + " order by session, at, seq", (mouseId,) + scopeArgs).fetchall()
    sizes = [moved for (moved,) in db.execute("select fromPercent - toPercent from steps where mouseId = ? and kind = 0 order by at desc, seq desc limit ?", (mouseId, LARGE_STEP_COUNT))]
    largeSteps = len(sizes) == LARGE_STEP_COUNT and all(moved >= LARGE_STEP for moved in sizes)
    wearSizes = [moved for (moved,) in db.execute("select fromPercent - toPercent from steps where mouseId = ? and kind = 0" + scope + " order by at desc, seq desc limit ?", (mouseId,) + scopeArgs + (LARGE_STEP_COUNT,))]
    wearLargeSteps = len(wearSizes) == LARGE_STEP_COUNT and all(moved >= LARGE_STEP for moved in wearSizes)
    # the chart's estimates and the Health card's step size lines are about the mouse's own steps, whichever source saw them, while the wear lines say their figures are estimates from the saved source's steps
    summary["drain"] = {"buckets": bucketEntries(drops, drainBucket, DRAIN_BUCKETS), "largeSteps": largeSteps, "wearLargeSteps": wearLargeSteps}
    rises = db.execute("select sessions.power, steps.session, steps.fromPercent, steps.minutesPerPercent from steps join sessions on sessions.id = steps.session where steps.mouseId = ? and steps.kind = 1 and steps.unbroken = 1 and steps.fromPercent >= 20 and steps.toPercent <= 80" + scope + " order by steps.session, steps.at, steps.seq", (mouseId,) + scopeArgs).fetchall()
    powers = []
    for power, sessionId, fromPercent, minutes in rises:
        if (power not in powers):
            powers.append(power)
    # each rise of a large step mouse is 5 points on its own, so one in a range is a charge's figure there, the same as its drops
    sessionSteps = LARGE_SESSION_STEPS if wearLargeSteps else SESSION_STEPS
    summary["charge"] = [{"power": power, "buckets": bucketEntries([(sessionId, fromPercent, minutes) for rowPower, sessionId, fromPercent, minutes in rises if rowPower == power], chargeBucket, CHARGE_BUCKETS, sessionSteps)} for power in powers]
    if (summary["drain"]["largeSteps"]):
        summary["chargeProfile"] = chargeProfile(db, mouseId)
    # sessions are numbered in the order they were saved, which their dates lose once a reboot sets the clock back behind them
    lastCharge = db.execute("select " + ", ".join(SESSION_COLUMNS) + " from sessions where mouseId = ? and kind = 1 order by id desc limit 1", (mouseId,)).fetchone()
    summary["lastCharge"] = None if lastCharge is None else dict(zip(SESSION_COLUMNS, lastCharge))
    summary["lastError"] = db.execute("select max(at) from readings where mouseId = ? and charging = ?", (mouseId, hidpp.CHARGING_ERROR)).fetchone()[0]
    summary["monthly"] = monthlySummary(db, mouseId)
    # a mouse that doesn't show its wakes can't tell idle time from use, so its readings give no drain figures, the same as its drops aren't measured
    if ((largeSteps or wearLargeSteps) and summary["wakeSupport"]):
        estimates, stepDrops = largeStepFigures(db, mouseId, source if sessionSource else None)
        if (largeSteps):
            addDischargeEstimates(summary["monthly"], estimates)
        if (wearLargeSteps):
            # each whole step is 5 points on its own, so one in a range is a session's figure there
            summary["drain"]["buckets"] = bucketEntries(stepDrops, drainBucket, DRAIN_BUCKETS, LARGE_SESSION_STEPS)
    sessions = db.execute("select " + ", ".join(SESSION_COLUMNS) + " from sessions where mouseId = ? and startAt >= ? order by startAt desc, id desc limit ?", (mouseId, int(now) - SESSION_DAYS * 24 * 60 * 60, SESSION_LIMIT)).fetchall()
    summary["sessions"] = [list(row) for row in reversed(sessions)]
    summary["recent"], summary["recentEstimated"] = recentSlots(db, mouseId, int(now), coarse=isCoarse(db, mouseId))
    summary["recentReadings"] = readsInRange(db, mouseId, int(now) - SLOTS * SLOT_SECONDS, int(now))
    return summary


def chargeProfile(db, mouseId):
    # a large step mouse's level jumps several steps in its first minutes on a charger and then fills more slowly near the top, so its time to full adds up its past pace in each range instead of using the charge's own first rises
    paces = {}
    for power, fromPercent, minutes in db.execute("select sessions.power, steps.fromPercent, steps.minutesPerPercent from steps join sessions on sessions.id = steps.session where steps.mouseId = ? and steps.kind = 1 and steps.unbroken = 1 order by steps.at desc, steps.seq desc limit ?", (mouseId, PROFILE_RISES)):
        paces.setdefault(power, {}).setdefault(fromPercent // 10 * 10, []).append(minutes)
    return [[power, [[start, statistics.median(values)] for start, values in sorted(ranges.items())]] for power, ranges in sorted(paces.items(), key=lambda item: (item[0] is None, item[0] or 0))]


def openSummary(db, mouseId):
    found = db.execute("select id, kind, startAt, startPercent, power from sessions where mouseId = ? and endAt is null order by id desc limit 1", (mouseId,)).fetchone()
    if (found is None):
        return None
    sessionId, kind, startAt, startPercent, power = found
    # time left and time to full use the open session's steps at any level, found by the session alone, since a reboot that sets the clock back dates some before its start
    values = [minutes for (minutes,) in db.execute("select minutesPerPercent from steps where mouseId = ? and kind = ? and session = ? and unbroken = 1", (mouseId, kind, sessionId))]
    return {"kind": kind, "startAt": startAt, "startPercent": startPercent, "power": power, "median": statistics.median(values) if values else None, "count": len(values)}


def monthlySummary(db, mouseId):
    months = {}

    def month(key):
        return months.setdefault(key, {"month": key, "drainValues": [], "chargeValues": {}, "drained": 0, "sessions": 0})

    for at, minutes in db.execute("select at, minutesPerPercent from steps where mouseId = ? and kind = 0 and unbroken = 1 and fromPercent <= 80 and toPercent >= 20", (mouseId,)):
        month(monthOf(at))["drainValues"].append(minutes)
    for power, at, minutes in db.execute("select sessions.power, steps.at, steps.minutesPerPercent from steps join sessions on sessions.id = steps.session where steps.mouseId = ? and steps.kind = 1 and steps.unbroken = 1 and steps.fromPercent >= 20 and steps.toPercent <= 80", (mouseId,)):
        month(monthOf(at))["chargeValues"].setdefault(power, []).append(minutes)
    # drained points come from each discharge's own ends, so a rebound or a gap inside it doesn't change them
    for endAt, startPercent, endPercent in db.execute("select endAt, startPercent, endPercent from sessions where mouseId = ? and kind = 0 and endAt is not null and startPercent is not null and endPercent is not null", (mouseId,)):
        month(monthOf(endAt))["drained"] += max(0, startPercent - endPercent)
    for (startAt,) in db.execute("select startAt from sessions where mouseId = ?", (mouseId,)):
        month(monthOf(startAt))["sessions"] += 1
    result = []
    for key in sorted(months):
        values = months[key]
        result.append({"month": key, "drain": statistics.median(values["drainValues"]) if len(values["drainValues"]) >= MONTH_DRAIN_STEPS else None, "charge": [[power, statistics.median(minutes)] for power, minutes in values["chargeValues"].items()], "drained": values["drained"], "sessions": values["sessions"]})
    return result


def onBattery(charging, power):
    # a charging error, a pending charge, or an unknown state doesn't say the mouse was off power, so only a reading that says discharging with no power byte counts as use
    return charging == hidpp.CHARGING_DISCHARGING and not power


def dischargeUse(rows, startPercent):
    # the seconds a discharge was awake on battery and the points it fell to new lows then, both from the same stretches between two readings, so a stretch on a charger or dock, or one whose level changed across a gap or a sleep nobody saw, adds neither and only moves the lowest level on
    seconds = 0
    points = 0
    # the start already follows a reading that fell in the discharge's first minute
    lowest = startPercent
    previous = None
    awake = 0
    since = None
    unseen = False
    plugged = False
    for at, origin, percent, charging, power in rows:
        # a mouse is awake from a reading or a wake until it's seen asleep or nothing watched it, and a wake with no sleep before it means a sleep went unseen
        if (since is not None and origin != ORIGIN_WAKE):
            awake += max(0, at - since)
        if (origin == ORIGIN_GAP or (origin == ORIGIN_WAKE and since is not None)):
            unseen = True
        since = None if origin in (ORIGIN_ASLEEP, ORIGIN_GAP) else at
        if (origin not in READING_ORIGINS):
            continue
        plugged = plugged or not onBattery(charging, power)
        if (percent is None):
            continue
        # a level that held across a gap or an unseen sleep lost no points there, so the time watched around it still counts
        if (previous is not None and not plugged and not (unseen and percent != previous)):
            seconds += awake
            points += max(0, lowest - percent)
        lowest = min(lowest, percent)
        previous = percent
        awake = 0
        unseen = False
        plugged = not onBattery(charging, power)
    return seconds, points


def largeStepFigures(db, mouseId, source=None):
    # a mouse that reports in large steps never gives a whole drop, so its minutes per point come from whole discharges, the time it was awake on battery over the points it used then, and its wear check from whole steps, the time awake between falling into a step and out of it
    # a UPower mouse shows its wakes only from the first one seen, and a discharge that began before then counted idle time as use
    firstWake = db.execute("select at from readings where mouseId = ? and origin = ? order by at, seq limit 1", (mouseId, ORIGIN_WAKE)).fetchone()
    if (firstWake is None):
        return {}, []
    wearSessions = None if source is None else wearDischarges(db, mouseId, source, firstWake[0])
    saved = savedTrack(db, mouseId)
    months = {}
    drops = []
    for sessionId, startAt, endAt, startPercent, readingCount in db.execute("select id, startAt, endAt, startPercent, readingCount from sessions where mouseId = ? and kind = ? and startPercent is not null order by id", (mouseId, DISCHARGE)).fetchall():
        if (startAt < firstWake[0]):
            continue
        # the open discharge ends at the reading its saved state names, since a reboot that set the clock back can leave an older reading dated after it
        if (endAt is None and saved is not None and saved["session"] == sessionId):
            endAt = saved["at"]
        rows = dischargeRows(db, mouseId, sessionId, startAt, endAt, readingCount)
        # a clock set back can date another session's readings among this one's, and then its own can't be told apart
        if (rows is None):
            continue
        readings = [row for row in rows if row[1] in READING_ORIGINS]
        awakeTotals, runs = stepRuns(rows, startAt)
        # a clock set back can date the other source's readings among this discharge's, and a step entered from one source's level and left at the other's isn't the mouse's own
        wear = wearSessions is None or (sessionId in wearSessions and all(sourceOf(row[1]) in (None, source) for row in rows))
        for run in runs:
            seconds = awakeTotals[run["end"]] - awakeTotals[run["start"]] if run["single"] else 0
            if (seconds > 0 and wear):
                drops.append((sessionId, run["percent"], seconds / 60 / COARSE_STEP))
        seconds, points = dischargeUse(rows, startPercent)
        if (points < ESTIMATE_POINTS or seconds <= 0):
            continue
        totals = months.setdefault(monthOf(readings[-1][0]), [0, 0])
        totals[0] += seconds
        totals[1] += points
    return {month: seconds / 60 / points for month, (seconds, points) in months.items()}, drops


def wearDischarges(db, mouseId, source, firstWake):
    # the discharges the wear check reads, from the runs by id of the source's sessions that another source's session splits, each from its own run's first wake, which its own source saved
    runs = []
    current = None
    switched = False
    for sessionId, kind, startAt, sessionSource in db.execute("select id, kind, startAt, source from sessions where mouseId = ? order by id", (mouseId,)):
        if (sessionSource is not None and sessionSource != source):
            current = None
            switched = True
            continue
        if (current is None):
            # the first run reaches back to the history's start, so a mouse that never switched counts from its first wake as before
            current = {"start": startAt if switched else None, "discharges": []}
            runs.append(current)
        if (kind == DISCHARGE):
            current["discharges"].append((sessionId, startAt))
    wear = set()
    for run in runs:
        if (not run["discharges"]):
            continue
        wearFrom = firstWake
        if (run["start"] is not None):
            found = db.execute("select at from readings where mouseId = ? and origin = ? and at >= ? order by at, seq limit 1", (mouseId, ORIGIN_WAKE, run["start"])).fetchone()
            if (found is None):
                continue
            wearFrom = found[0]
        wear.update(sessionId for sessionId, startAt in run["discharges"] if startAt >= wearFrom)
    return wear


def dischargeRows(db, mouseId, sessionId, startAt, endAt, readingCount):
    # the rows of one discharge, or None when its own readings can't be told from another session's
    if (endAt is None):
        rows = db.execute("select at, seq, origin, percent, charging, power from readings where mouseId = ? and at >= ? order by at, seq", (mouseId, startAt)).fetchall()
    else:
        rows = db.execute("select at, seq, origin, percent, charging, power from readings where mouseId = ? and at >= ? and at <= ? order by at, seq", (mouseId, startAt, endAt)).fetchall()
    readings = [row for row in rows if row[2] in READING_ORIGINS]
    # a session that ends in the second the next one starts holds the lower seqs in that second, so the session before can own the first readings of the start second and the one after the last of the end second, while a charge saved across a rest owns no readings
    before = db.execute("select id, startAt, endAt, readingCount from sessions where mouseId = ? and id < ? order by id desc limit 1", (mouseId, sessionId)).fetchone()
    after = db.execute("select startAt, readingCount from sessions where mouseId = ? and id > ? order by id limit 1", (mouseId, sessionId)).fetchone()
    startShared = before is not None and before[3] > 0 and before[2] == startAt
    endShared = endAt is not None and endAt != startAt and after is not None and after[1] > 0 and after[0] == endAt
    spare = len(readings) - readingCount
    dropStart = 0
    if (startShared):
        # the session before says how many of the start second's readings are its own, as long as its own start second isn't shared too
        if (db.execute("select 1 from sessions where mouseId = ? and id < ? and readingCount > 0 and endAt = ? limit 1", (mouseId, before[0], before[1])).fetchone() is not None):
            return None
        earlier = db.execute("select count(*) from readings where mouseId = ? and at >= ? and at < ? and origin in (0, 1, 5)", (mouseId, before[1], startAt)).fetchone()[0]
        dropStart = before[3] - earlier
    dropEnd = spare - dropStart if endShared else 0
    atStart = [row for row in readings if row[0] == startAt]
    atEnd = [row for row in readings if row[0] == endAt]
    # each session keeps at least its own first or last reading in the shared second
    if (dropStart < 0 or dropEnd < 0 or dropStart + dropEnd != spare or (dropStart and dropStart >= len(atStart)) or (dropEnd and dropEnd >= len(atEnd))):
        return None
    # the markers in a shared second go with the readings beside them
    first = atStart[dropStart][1] if dropStart else None
    last = atEnd[len(atEnd) - dropEnd - 1][1] if dropEnd else None
    kept = [row for row in rows if not (first is not None and row[0] == startAt and row[1] < first) and not (last is not None and row[0] == endAt and row[1] > last)]
    return [(at, origin, percent, charging, power) for at, seq, origin, percent, charging, power in kept]


def addDischargeEstimates(monthly, estimates):
    # a month with measured drops keeps its figure, and one with only an estimate gets that
    byMonth = {entry["month"]: entry for entry in monthly}
    for month, minutes in estimates.items():
        entry = byMonth.get(month)
        if (entry is None):
            entry = {"month": month, "drain": None, "charge": [], "drained": 0, "sessions": 0}
            monthly.append(entry)
        if (entry["drain"] is None):
            entry["drain"] = minutes
    monthly.sort(key=lambda entry: entry["month"])


def readLevels(db, key, rangeName, now, sessionSource=False):
    # estimated lists the slots filled in across a stretch nothing watched, in a field of its own so a window from before it still reads the slots
    levels = {"version": LEVELS_VERSION, "key": key, "range": rangeName, "slots": [], "estimated": []}
    found = db.execute("select id, firstSeen from mice where key = ?", (key,)).fetchone()
    if (found is None):
        return levels
    mouseId, firstSeen = found
    count, seconds = LEVEL_RANGES[rangeName]
    now = int(now)
    coarse = isCoarse(db, mouseId)
    if (rangeName not in SPAN_RANGES):
        # a month slot is half a day, long enough that a charge's level has mostly fallen back by its end
        levels["slots"], levels["estimated"] = recentSlots(db, mouseId, now, count, seconds, coarse, peaks=rangeName == "month", sessionSource=sessionSource)
        levels["readings"] = readsInRange(db, mouseId, now - count * seconds, now)
        return levels
    if (seconds is None):
        levels["slots"] = spanSlots(db, mouseId, monthEdges(firstSeen, now)[-count:])
    else:
        levels["slots"] = spanSlots(db, mouseId, [(now - (count - slot) * seconds, now - (count - slot - 1) * seconds) for slot in range(count)])
    levels["estimated"] = fillSpanGaps(levels["slots"])
    return levels


def readsInRange(db, mouseId, start, end):
    # every slot can be empty while the range holds readings, such as when each one is followed by a gap before its slot ends, so the chart doesn't say there were none
    return db.execute("select 1 from readings where mouseId = ? and at >= ? and at <= ? and origin in (0, 1, 5) and " + VALUE_SQL + " is not null limit 1", (mouseId, start, end)).fetchone() is not None


def blend(start, end, share):
    if (start is None or end is None):
        return None
    return math.floor(start + (end - start) * share + 0.5)


def emptyRuns(slots, isEmpty):
    # each run of empty slots with a known slot after it, as its first index and the index of that known slot
    index = 0
    while (index < len(slots)):
        if (not isEmpty(slots[index])):
            index += 1
            continue
        end = index
        while (end < len(slots) and isEmpty(slots[end])):
            end += 1
        if (end < len(slots)):
            yield index, end
        index = end


def fillRecentGaps(slots, seen, arrived):
    # nothing watched the mouse over an empty run, mostly while the computer was off, so its level is drawn as a straight line from the last reading before to the first after
    estimated = []
    for first, after in emptyRuns(slots, lambda slot: slot[1:4] == [None, None, None]):
        # the slots before the mouse's first reading are empty too, and stay so
        first = next((index for index in range(first, after) if seen[index] is not None), after)
        if (first == after):
            continue
        start = seen[first]
        # the slot after the run can end higher than it started, such as after a charge, so the line heads for the first level read in it
        end = slots[after][1:4] if arrived[after] is None else arrived[after]
        for index in range(first, after):
            share = (index - first + 1) / (after - first + 1)
            values = [blend(start[0], end[0], share), start[1], blend(start[2], end[2], share)]
            # a percent at one end and a rough level at the other give no line to draw, so the slot stays empty
            if (values == [None, None, None]):
                continue
            slots[index][1:4] = values
            estimated.append(index)
    return estimated


def fillSpanGaps(slots):
    estimated = []
    for first, after in emptyRuns(slots, lambda slot: slot[1] is None):
        if (first == 0):
            continue
        # the lowest level before the run is where it was left, and the highest after it is where it was found
        start = slots[first - 1][1]
        end = slots[after][2]
        for index in range(first, after):
            value = blend(start, end, (index - first + 1) / (after - first + 1))
            slots[index][1:3] = [value, value]
            estimated.append(index)
    return estimated


def monthEdges(firstSeen, now):
    # local months, since the window labels them in local time, with the current one ending now
    moment = time.localtime(min(firstSeen, now))
    year, month = moment.tm_year, moment.tm_mon
    edges = []
    start = time.mktime((year, month, 1, 0, 0, 0, 0, 0, -1))
    while (start <= now):
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        end = time.mktime((year, month, 1, 0, 0, 0, 0, 0, -1))
        edges.append((int(start), min(int(end), now)))
        start = end
    return edges


def spanSlots(db, mouseId, edges):
    if (not edges):
        return []
    # a reading with no value, such as an incomplete UPower reply, says nothing about the level, so only a gap clears the one carried
    before = db.execute("select origin, " + VALUE_SQL + " from readings where mouseId = ? and at < ? and (origin = 4 or (origin in (0, 1, 5) and " + VALUE_SQL + " is not null)) order by at desc, seq desc limit 1", (mouseId, edges[0][0])).fetchone()
    carried = None if before is None or before[0] == ORIGIN_GAP else before[1]
    slots = []
    for slot, (start, end) in enumerate(edges):
        # the newest slot ends at the query's own second, and a reading made during that second belongs in it
        limit = end + 1 if slot == len(edges) - 1 else end
        # each slot is a range scan on the primary key, so ten years of readings cost a few hundred indexed queries
        low, high = db.execute("select min(" + VALUE_SQL + "), max(" + VALUE_SQL + ") from readings where mouseId = ? and at >= ? and at < ? and origin in (0, 1, 5)", (mouseId, start, limit)).fetchone()
        last = db.execute("select origin, " + VALUE_SQL + " from readings where mouseId = ? and at >= ? and at < ? and (origin = 4 or (origin in (0, 1, 5) and " + VALUE_SQL + " is not null)) order by at desc, seq desc limit 1", (mouseId, start, limit)).fetchone()
        charges = db.execute("select count(*) from sessions where mouseId = ? and kind = ? and startAt >= ? and startAt < ?", (mouseId, CHARGE, start, limit)).fetchone()[0]
        values = [value for value in (low, high, carried) if value is not None]
        slots.append([end, min(values), max(values), charges] if values else [end, None, None, charges])
        if (last is not None):
            carried = None if last[0] == ORIGIN_GAP else last[1]
    return slots


def newestPercents(db, mouseId):
    # the newest readings are enough to tell, and reading them all would scan a coarse mouse's whole history
    return [percent for (percent,) in db.execute("select percent from readings where mouseId = ? and percent is not null order by at desc, seq desc limit ?", (mouseId, COARSE_READINGS))]


def isCoarse(db, mouseId):
    # a polled mouse holds one level for hundreds of readings, so its drops tell what it is
    drops = db.execute("select fromPercent, toPercent from steps where mouseId = ? and kind = ? order by at desc, seq desc limit ?", (mouseId, DISCHARGE, COARSE_DROPS)).fetchall()
    return len(drops) == COARSE_DROPS and all(fromPercent % COARSE_STEP == 0 and toPercent % COARSE_STEP == 0 for fromPercent, toPercent in drops)


def stepRuns(rows, settleFrom=None):
    # each reading's running total of seconds awake, and the runs of readings that held one level
    awake = []
    total = 0
    since = None
    # each row's count of readings on external power up to it
    plugged = []
    count = 0
    for at, origin, percent, charging, power in rows:
        # the same as dischargeUse, where a wake with no sleep before it leaves out the time since the last row
        if (since is not None and origin != ORIGIN_WAKE):
            total += max(0, at - since)
        awake.append(total)
        since = None if origin in (ORIGIN_ASLEEP, ORIGIN_GAP) else at
        if (origin in READING_ORIGINS and not onBattery(charging, power)):
            count += 1
        plugged.append(count)
    runs = []
    marked = False
    gapped = False
    cut = False
    previous = None
    lowest = None
    settled = settleFrom
    # the level settles again after time on power, the same as at a discharge's start, and a docked full mouse saves nothing until it leaves, so the wait starts at the first reading back on battery
    powered = False
    for index, (at, origin, percent, charging, power) in enumerate(rows):
        if (origin in MARKER_ORIGINS):
            marked = True
            gapped = gapped or origin == ORIGIN_GAP
            continue
        if (origin not in READING_ORIGINS):
            continue
        battery = onBattery(charging, power)
        if (not battery):
            powered = True
        elif (powered):
            settled = at
            powered = False
        if (percent is None):
            if (not battery):
                # a charger with no percent still ends the level held before it
                marked = True
                cut = True
                lowest = None
            continue
        if (marked and previous is not None and percent - rows[previous][2] >= COARSE_CHARGE_RISE):
            # a rise this large across a rest was a charge, as the recorder saves one, unless it's inside one saved discharge, where the recorder rejoined it as a rebound and the fall back isn't a new low
            settled = at
            if (settleFrom is None):
                lowest = None
        # a step of 5 nearly always spans a sleep or a night with the computer off, so the same level after either goes on
        if (runs and not cut and battery and not runs[-1]["powered"] and runs[-1]["percent"] == percent):
            if (gapped):
                runs[-1]["gaps"].append(index)
        else:
            # a wake, a sleep, or a gap between two levels hides when the level changed, the same as it breaks a live step
            # the measured drops also need a new low, half an hour settled, and no external power, so a rebound's fall back or a level settling after a charge isn't a whole step
            runs.append({"start": index, "previous": previous, "percent": percent, "powered": not battery, "unseen": marked, "gaps": [], "newLow": lowest is None or percent < lowest, "settled": settled is None or at - settled >= DISCHARGE_MEASURE_SECONDS})
        marked = False
        gapped = False
        cut = False
        previous = index
        if (not battery):
            lowest = None
        elif (lowest is None or percent < lowest):
            lowest = percent
    for position, run in enumerate(runs):
        before = runs[position - 1] if position > 0 else None
        after = runs[position + 1] if position + 1 < len(runs) else None
        run["end"] = None if after is None else after["start"]
        last = len(rows) - 1 if run["end"] is None else run["end"]
        # the mouse may have been used where nothing watched it, so a step that went on across a gap measures its pace only with an hour of it watched
        run["watched"] = not run["gaps"] or awake[last] - awake[run["start"]] >= COARSE_WATCHED_SECONDS
        fall = lambda higher, lower: 0 if higher is None or lower is None or higher["powered"] or lower["powered"] else higher["percent"] - lower["percent"]
        run["entered"] = fall(before, run) > 0 and not run["unseen"]
        run["left"] = fall(run, after) > 0 and not after["unseen"]
        run["rose"] = fall(before, run) < 0
        # from the reading it fell from to the one it fell to, nothing was on external power
        onBatteryThrough = run["previous"] is not None and run["end"] is not None and plugged[run["end"]] == plugged[run["previous"]] and onBattery(rows[run["previous"]][3], rows[run["previous"]][4])
        # a step fallen into from a rebound started partway down, so only one fallen into from a step that was itself fallen into measures a whole step
        run["single"] = fall(before, run) == COARSE_STEP and fall(run, after) == COARSE_STEP and not before["rose"] and run["entered"] and run["left"] and run["watched"] and run["newLow"] and run["settled"] and onBatteryThrough
    return awake, runs


def smoothPercents(rows):
    # a mouse that reports in steps of 5 holds each one for hours, so its line is drawn falling through the step over the time it was awake, with the step's middle at the reported level
    half = COARSE_STEP / 2
    awake, runs = stepRuns(rows)
    # the pace comes from whole steps, each the time between falling into it and out of it, while a larger fall means steps went by unseen
    paces = [(awake[run["end"]] - awake[run["start"]]) / COARSE_STEP for run in runs if run["single"] and awake[run["end"]] > awake[run["start"]]]
    pace = statistics.median(paces) if paces else None
    result = [None] * len(rows)
    for position, run in enumerate(runs):
        last = run["end"] if run["end"] is not None else len(rows)
        top = run["percent"] + half
        bottom = run["percent"] - half
        for index in range(run["start"], last):
            percent = rows[index][2]
            if (rows[index][1] not in READING_ORIGINS or percent is None):
                continue
            entered = run["entered"]
            left = run["left"]
            if (not run["watched"]):
                # too little was watched to draw the step whole, so the part before its first gap falls from the top and the part after its last gap towards the bottom
                entered = entered and index < run["gaps"][0]
                left = left and index >= run["gaps"][-1]
            if (run["powered"]):
                value = percent
            elif (entered and left and awake[run["end"]] > awake[run["start"]]):
                value = top - COARSE_STEP * (awake[index] - awake[run["start"]]) / (awake[run["end"]] - awake[run["start"]])
            elif (entered and pace is not None):
                value = max(bottom, top - (awake[index] - awake[run["start"]]) / pace)
            elif (left and pace is not None):
                value = min(top, bottom + (awake[run["end"]] - awake[index]) / pace)
            else:
                value = percent
            result[index] = min(100, max(0, value))
    return result


def smoothRows(db, mouseId, start, end):
    rows = db.execute("select at, origin, percent, level, millivolts, charging, power from readings where mouseId = ? and at >= ? and at <= ? order by at, seq", (mouseId, start, end)).fetchall()
    smoothed = smoothPercents([(at, origin, percent, charging, power) for at, origin, percent, level, millivolts, charging, power in rows])
    # a whole number keeps the chart's readout the same as for any other mouse, and the reported percent stays last for a charge's peak
    return [(at, origin, percent if value is None else math.floor(value + 0.5), level, millivolts, charging, percent) for (at, origin, percent, level, millivolts, charging, power), value in zip(rows, smoothed)]


def rowValue(percent, level, millivolts):
    # the same as VALUE_SQL, so a month slot's peak weighs a rough level or a voltage the way the long ranges do
    if (percent is not None):
        return percent
    if (level is not None):
        return hidpp.LEVEL_HEIGHTS.get(level)
    return millivolts


def chargeReach(charge):
    startAt, endAt, source, nextStart, readingCount = charge
    # a charge ends at its own last reading, while the reading that ended it starts the session after it
    if (nextStart is not None and nextStart > endAt):
        return nextStart
    return endAt


def countsInCharge(charge, at, origin, charging, firstInSecond):
    startAt, endAt, source, nextStart, readingCount = charge
    # the two sources measure the level their own ways, so a reading from the other one, such as one just after a handover, isn't this charge's
    if (source is not None and sourceOf(origin) != source):
        return False
    if (startAt < at <= endAt):
        return True
    # a charge a reading started counts that reading, while one saved across a rest starts at the reading before the rest and counts none
    if (at == startAt and readingCount > 0):
        return True
    # a full report ends the charge it finishes, and the level it reports is where that charge got to
    return charging == hidpp.CHARGING_FULL and firstInSecond and nextStart is not None and nextStart > endAt and at == nextStart


def recentSlots(db, mouseId, now, count=SLOTS, seconds=SLOT_SECONDS, coarse=False, peaks=False, sessionSource=False):
    start = now - count * seconds
    first = start - SMOOTH_LOOKBACK_SECONDS if coarse else start
    # a gap before the window means nothing is known at its start, the same as a gap inside it, while a reading with no value, such as an incomplete UPower reply, says nothing about the level
    before = db.execute("select origin, percent, level, millivolts from readings where mouseId = ? and at < ? and (origin = 4 or (origin in (0, 1, 5) and " + VALUE_SQL + " is not null)) order by at desc, seq desc limit 1", (mouseId, first)).fetchone()
    if (coarse):
        rows = smoothRows(db, mouseId, first, now)
    else:
        rows = db.execute("select at, origin, percent, level, millivolts, charging, percent from readings where mouseId = ? and at >= ? and at <= ? order by at, seq", (mouseId, start, now)).fetchall()
    if (peaks):
        sourceColumn = "coalesce(source, " + SESSION_START_SOURCE + ")" if sessionSource else SESSION_START_SOURCE
        # the session after a charge starts at the reading that ended it or at the charge's own end, and a charge that ended before the window still counts when that start is inside it
        nextStart = "(select later.startAt from sessions later where later.mouseId = sessions.mouseId and later.startAt >= sessions.endAt and later.id > sessions.id order by later.startAt, later.id limit 1)"
        # a charge in the smoothing lookback gives the rows there the level it reported, so the slots after it are drawn from that level
        charges = db.execute("select startAt, coalesce(endAt, ?), " + sourceColumn + ", " + nextStart + ", readingCount from sessions where mouseId = ? and kind = 1 and (coalesce(endAt, ?) >= ? or " + nextStart + " >= ?) order by startAt, id", (now, mouseId, now, first, first)).fetchall()
    else:
        charges = db.execute("select startAt, coalesce(endAt, ?) from sessions where mouseId = ? and kind = 1 and coalesce(endAt, ?) >= ?", (now, mouseId, now, start)).fetchall()
    level = None if before is None or before[0] == ORIGIN_GAP else before[1:]
    # the last level read, even across a gap, which is where a stretch nothing watched starts from
    reading = db.execute("select percent, level, millivolts from readings where mouseId = ? and at < ? and origin in (0, 1, 5) and " + VALUE_SQL + " is not null order by at desc, seq desc limit 1", (mouseId, first)).fetchone()
    lastRead = None if reading is None else tuple(reading)
    slots = []
    seen = []
    arrived = []
    index = 0
    chargeIndex = 0
    previousAt = None
    for slot in range(count):
        slotStart = start + slot * seconds
        slotEnd = slotStart + seconds
        # the newest slot ends at the query's own second, and a reading made during that second belongs in it
        limit = slotEnd + 1 if slot == count - 1 else slotEnd
        chargedPeak = None
        arrival = None
        while (index < len(rows) and rows[index][0] < limit):
            at, origin, percent, levelName, millivolts, charging, reported = rows[index]
            if (origin == ORIGIN_GAP):
                # nothing is known after a gap until the next reading
                level = None
            elif (origin in READING_ORIGINS):
                value = rowValue(percent, levelName, millivolts)
                counted = False
                if (peaks and value is not None):
                    # the charges are in time order too, so one the readings have passed stays behind
                    while (chargeIndex < len(charges) and chargeReach(charges[chargeIndex]) < at):
                        chargeIndex += 1
                    # a charge a reading started can begin in the second the charge before it reaches, so each charge begun by then is asked
                    probe = chargeIndex
                    while (not counted and probe < len(charges) and charges[probe][0] <= at):
                        counted = countsInCharge(charges[probe], at, origin, charging, at != previousAt)
                        probe += 1
                if (value is not None):
                    # a reading in a charge keeps the level the mouse reported, as the saved charge has it, since smoothing can lift a coarse mouse's reading towards its next step, and the slots around it are drawn from it too
                    level = (reported, levelName, millivolts) if counted else (percent, levelName, millivolts)
                    lastRead = level
                    if (arrival is None and at >= slotStart):
                        arrival = level
                # a month slot's peak is its own readings inside a charge, so a lookback row and a reading from before the charge started can't be named as its result
                if (counted and at >= slotStart and (chargedPeak is None or rowValue(*level) > rowValue(*chargedPeak))):
                    chargedPeak = level
                previousAt = at
            index += 1
        seen.append(lastRead)
        arrived.append(arrival)
        if (peaks):
            charged = chargedPeak is not None
        else:
            charged = any(chargeStart < limit and chargeEnd > slotStart for chargeStart, chargeEnd in charges)
        if (peaks and charged):
            slots.append([slotEnd, chargedPeak[0], chargedPeak[1], chargedPeak[2], charged])
        elif (level is None):
            slots.append([slotEnd, None, None, None, charged])
        else:
            slots.append([slotEnd, level[0], level[1], level[2], charged])
    return slots, fillRecentGaps(slots, seen, arrived)

