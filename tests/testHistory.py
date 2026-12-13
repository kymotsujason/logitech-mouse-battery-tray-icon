import contextlib
import gc
import io
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import warnings
from unittest import mock

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

import hidpp
import history

app = QApplication.instance() or QApplication([])
KEY = "02bc524c"
OTHER = "0badc0de"
START = 1800000000
BOOT = "test-boot"
FIXTURE_SCHEMA = (
    # the schema as fac27f9 wrote it, kept here so a later change to history.SCHEMA can't change what this opens
    "create table mice (id integer primary key, key text not null unique, name text, source text not null, firstSeen integer not null, reportsItselfSince integer, wakeSupport integer not null default 0)",
    "create table readings (mouseId integer not null, at integer not null, seq integer not null, percent integer, level text, charging integer, power integer, millivolts integer, origin integer not null, primary key (mouseId, at, seq)) without rowid",
    "create table steps (mouseId integer not null, kind integer not null, at integer not null, seq integer not null, minutesPerPercent real not null, fromPercent integer not null, toPercent integer not null, power integer, unbroken integer not null, session integer not null, primary key (mouseId, kind, at, seq)) without rowid",
    "create table sessions (id integer primary key, mouseId integer not null, kind integer not null, startAt integer not null, endAt integer, startPercent integer, endPercent integer, power integer, readingCount integer not null, slowCount integer not null, errorCount integer not null, inferred integer not null)",
    "create index sessionsByMouse on sessions (mouseId, startAt)",
)


class Clock:
    # the wall clock a test sets, a monotonic one that moves forward with it but stays put when it steps back or the machine sleeps, and a boot clock that counts a sleep too
    def __init__(self, now=START):
        self.wall = now
        self.steady = 0.0
        self.boot = 0.0

    @property
    def now(self):
        return self.wall

    @now.setter
    def now(self, value):
        forward = max(0, value - self.wall)
        self.steady += forward
        self.boot += forward
        self.wall = value

    def __call__(self):
        return self.wall

    def monotonic(self):
        return self.steady

    def boottime(self):
        return self.boot

    def jump(self, seconds):
        # a correction of the wall clock alone, which the monotonic and boot clocks never see
        self.wall += seconds

    def suspend(self, seconds):
        # the wall and boot clocks run on through a suspend while the monotonic one stops
        self.wall += seconds
        self.boot += seconds


def battery(percent, charging=0, power=0, level=None, millivolts=None):
    return hidpp.BatteryReading(percent, charging, millivolts, level, power)


def waitUntil(condition, timeout=3.0):
    deadline = time.monotonic() + timeout
    while (time.monotonic() < deadline):
        if (condition()):
            return True
        QTest.qWait(20)
    return condition()


def corruption():
    error = sqlite3.DatabaseError("database disk image is malformed")
    error.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
    return error


def legacy(folder, statements):
    # a history as fac27f9 wrote it, with the given rows in it
    db = sqlite3.connect(os.path.join(folder, history.FILE_NAME))
    with db:
        for statement in FIXTURE_SCHEMA:
            db.execute(statement)
        db.execute("pragma user_version = 1")
        for sql, parameters in statements:
            db.execute(sql, parameters)
    db.close()


class RecorderCase(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.clock = Clock()
        self.errors = io.StringIO()
        self.patch = mock.patch.object(sys, "stderr", self.errors)
        self.patch.start()
        # the tests that aren't about the startup wait expect UPower's claims at once
        self.waitPatch = mock.patch.object(history, "STARTUP_WAIT_SECONDS", 0)
        self.waitPatch.start()
        self.addCleanup(self.waitPatch.stop)
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)

    def tearDown(self):
        self.recorder.stop()
        self.patch.stop()
        shutil.rmtree(self.folder)

    def at(self, seconds):
        # moves the clock and lets every reading older than the wake set wait through
        self.clock.now = START + seconds
        self.recorder.tick()

    def event(self, seconds, percent, charging=0, power=0, key=KEY, origin=history.ORIGIN_EVENT, **kwargs):
        self.clock.now = START + seconds
        self.recorder.addReading(key, battery(percent, charging, power, **kwargs), origin, name="PRO X3 SUPERSTRIKE", at=START + seconds)
        self.at(seconds + history.WAKE_SET_SECONDS)

    def upower(self, seconds, percent, charging=0, key=KEY):
        self.clock.now = START + seconds
        self.recorder.addReading(key, hidpp.BatteryReading(percent, charging), history.ORIGIN_UPOWER, name="PRO X3 SUPERSTRIKE", source=history.SOURCE_UPOWER, at=START + seconds)
        self.at(seconds + history.WAKE_SET_SECONDS)

    def marker(self, seconds, origin, key=KEY):
        self.clock.now = START + seconds
        self.recorder.addMarker(key, origin, at=START + seconds)

    def asleep(self, seconds, source=history.SOURCE_HIDPP, key=KEY):
        self.clock.now = START + seconds
        self.recorder.addMarker(key, history.ORIGIN_ASLEEP, source=source, at=START + seconds)

    @contextlib.contextmanager
    def db(self):
        db = sqlite3.connect(os.path.join(self.folder, history.FILE_NAME))
        try:
            # the connection's own with block commits, but it never closes
            with db:
                yield db
        finally:
            db.close()

    def failOnce(self, error):
        real = self.recorder.store.transaction
        calls = []

        def failingOnce():
            calls.append(1)
            if (len(calls) == 1):
                raise error
            return real()
        return mock.patch.object(self.recorder.store, "transaction", failingOnce)

    def failQuery(self, error, match=""):
        # only the first statement that matches fails, so a store that didn't stop would take the next write
        self.assertTrue(self.recorder.available())
        real = self.recorder.store.db
        failed = []
        self.failedQueries = failed

        class FailingDb:
            def execute(self, sql, *args):
                if (match in sql and not failed):
                    failed.append(sql)
                    raise error
                return real.execute(sql, *args)

            def close(self):
                real.close()
        self.recorder.store.db = FailingDb()
        return real

    @contextlib.contextmanager
    def failingStatement(self, error, match):
        # the store's own connection is made inside the open, so the wrapper goes on every connection made while it's patched
        realConnect = sqlite3.connect
        failed = []

        class FailingConnection:
            def __init__(self, real):
                self.real = real

            def execute(self, sql, *args):
                if (match in sql and not failed):
                    failed.append(sql)
                    raise error
                return self.real.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self.real, name)

        def connect(*args, **kwargs):
            return FailingConnection(realConnect(*args, **kwargs))
        with mock.patch.object(sqlite3, "connect", connect):
            yield failed

    @contextlib.contextmanager
    def locked(self):
        # another process holding a write transaction on the file, which SQLite answers with SQLITE_BUSY once its busy wait runs out
        other = sqlite3.connect(os.path.join(self.folder, history.FILE_NAME), isolation_level=None)
        try:
            other.execute("begin immediate")
            yield
        finally:
            other.close()

    def failOpening(self):
        def failing(*args, **kwargs):
            raise sqlite3.OperationalError("disk I/O error")
        self.recorder.store.closeQuietly()
        return mock.patch.object(sqlite3, "connect", failing)

    def assertStoppedForCorruption(self):
        self.assertFalse(self.recorder.available())
        self.assertTrue(os.path.exists(os.path.join(self.folder, history.INTEGRITY_FLAG)))
        saved = self.rows()
        # a reading inside the retry wait goes nowhere
        self.event(self.clock.now - START + 60, 40)
        self.assertEqual(self.rows(), saved)

    def rows(self):
        with self.db() as db:
            return db.execute("select at - ?, origin, percent, charging, power from readings order by at, seq", (START,)).fetchall()

    def seed(self, source, key=KEY):
        # the mouse's row as an earlier run saved it, with no readings
        self.assertTrue(self.recorder.available())
        with self.db() as db:
            db.execute("insert into mice (key, name, source, firstSeen, wakeSupport) values (?, ?, ?, ?, 0)", (key, "PRO X3 SUPERSTRIKE", source, START - 3600))

    def sessions(self):
        with self.db() as db:
            return db.execute("select kind, startAt - ?, endAt - ?, startPercent, endPercent, power, readingCount, slowCount, errorCount, inferred from sessions order by id", (START, START)).fetchall()

    def steps(self):
        with self.db() as db:
            return db.execute("select kind, at - ?, round(minutesPerPercent, 3), fromPercent, toPercent, power, unbroken from steps order by at, seq", (START,)).fetchall()


class StoreTests(RecorderCase):
    def columns(self, table):
        with self.db() as db:
            return [row[1] for row in db.execute("pragma table_info(" + table + ")")]

    def testAnOpenAddsTheSessionSourceAndTrackPercents(self):
        self.assertTrue(self.recorder.available())
        self.assertIn("source", self.columns("sessions"))
        self.assertIn("percents", self.columns("tracks"))
        self.assertTrue(self.recorder.store.sessionSource)
        self.assertTrue(self.recorder.store.trackPercents)

    def testASavedSessionWithNoReadingGetsItsMousesSourceWhenTheColumnIsAdded(self):
        # a history written before the change, with one UPower mouse and a session that has no starting reading to name its source
        self.recorder.stop()
        legacy(self.folder, [("insert into mice (id, key, source, firstSeen) values (1, ?, 'upower', ?)", (KEY, START)), ("insert into sessions (mouseId, kind, startAt, readingCount, slowCount, errorCount, inferred) values (1, 0, ?, 0, 0, 0, 0)", (START,))])
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        self.assertTrue(self.recorder.available())
        with self.db() as db:
            self.assertEqual(db.execute("select source from sessions").fetchall(), [("upower",)])

    def testANullSessionSourceIsFilledAtEveryOpen(self):
        self.event(0, 50)
        with self.db() as db:
            db.execute("update sessions set source = null")
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        self.assertTrue(self.recorder.available())
        with self.db() as db:
            self.assertEqual({row[0] for row in db.execute("select source from sessions")}, {"hidpp"})

    def testAFailedColumnAddLeavesTheHistorySavingAndTheNextOpenAddsIt(self):
        self.recorder.stop()
        legacy(self.folder, [])
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        with mock.patch.object(history.Store, "addColumn", side_effect=lambda *args, **kwargs: (False, False)):
            self.assertTrue(self.recorder.available())
        self.assertFalse(self.recorder.store.sessionSource)
        self.event(0, 50)
        self.assertEqual([row[2] for row in self.rows()], [50])
        self.assertEqual(self.recorder.summary(KEY)["source"], "hidpp")
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        self.assertTrue(self.recorder.available())
        self.assertIn("source", self.columns("sessions"))

    def testACatchUpRetryAddsTheColumns(self):
        with self.failingStatement(sqlite3.OperationalError("database is locked"), "drop table if exists boots") as failed:
            self.assertFalse(self.recorder.ready())
        self.assertEqual(len(failed), 1)
        self.assertFalse(self.recorder.store.canSave())
        self.clock.now = START + history.OPEN_RETRY_SECONDS
        self.assertTrue(self.recorder.ready())
        self.assertTrue(self.recorder.store.sessionSource)
        self.assertTrue(self.recorder.store.trackPercents)

    def testAFailedBackfillLeavesTheColumnOut(self):
        self.recorder.stop()
        legacy(self.folder, [("insert into mice (id, key, source, firstSeen) values (1, ?, 'hidpp', ?)", (KEY, START)), ("insert into sessions (mouseId, kind, startAt, readingCount, slowCount, errorCount, inferred) values (1, 0, ?, 0, 0, 0, 0)", (START,))])
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        with self.failingStatement(sqlite3.OperationalError("database or disk is full"), "update sessions set source") as failed:
            self.assertTrue(self.recorder.available())
        # without these the test passes on a store that never tries the backfill
        self.assertEqual(len(failed), 1)
        self.assertFalse(self.recorder.store.sessionSource)
        self.assertNotIn("source", self.columns("sessions"))
        self.assertTrue(self.recorder.store.canSave())
        self.assertIn("Couldn't update the history for this version (database or disk is full)", self.errors.getvalue())

    def testAFailedBackfillNeverSaysTheHistoryIsSavingAgain(self):
        self.recorder.stop()
        legacy(self.folder, [("insert into mice (id, key, source, firstSeen) values (1, ?, 'hidpp', ?)", (KEY, START)), ("insert into sessions (mouseId, kind, startAt, readingCount, slowCount, errorCount, inferred) values (1, 0, ?, 0, 0, 0, 0)", (START,))])
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        with self.failingStatement(sqlite3.OperationalError("database or disk is full"), "update sessions set source") as failed:
            self.assertTrue(self.recorder.available())
        self.assertEqual(len(failed), 1)
        self.event(0, 50)
        self.assertNotIn("The history is saving again", self.errors.getvalue())
        # the journal's failures last for the run, so the line that ends this one comes from a reopen in the same run
        self.recorder.store.closeQuietly()
        self.assertTrue(self.recorder.available())
        self.assertTrue(self.recorder.store.sessionSource)
        self.assertEqual(self.errors.getvalue().splitlines()[-1], "The history is updated for this version")

    def testAFailedPercentsAddNeverSaysTheHistoryIsSavingAgain(self):
        with self.failingStatement(sqlite3.OperationalError("database or disk is full"), "alter table tracks") as failed:
            self.assertTrue(self.recorder.available())
        self.assertEqual(len(failed), 1)
        self.assertFalse(self.recorder.store.trackPercents)
        self.event(0, 50)
        self.assertNotIn("The history is saving again", self.errors.getvalue())

    def testANewDatabaseGetsItsSchemaAndVersion(self):
        self.assertTrue(self.recorder.available())
        with self.db() as db:
            self.assertEqual(db.execute("pragma user_version").fetchone()[0], 1)
            tables = {name for (name,) in db.execute("select name from sqlite_master where type = 'table'")}
        self.assertEqual(tables, {"mice", "readings", "steps", "sessions", "heartbeat", "tracks", "rules"})

    @unittest.skipUnless(sys.version_info >= (3, 13), "sqlite3 warns about unclosed connections only from Python 3.13")
    def testTheHelpersCloseTheirConnections(self):
        self.event(0, 50)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            self.rows()
            self.sessions()
            self.steps()
            with self.db() as db:
                db.execute("select 1")
            gc.collect()
        self.assertEqual([str(each.message) for each in caught if issubclass(each.category, ResourceWarning)], [])

    def testTheDatabaseIsInWalMode(self):
        self.assertTrue(self.recorder.available())
        with self.db() as db:
            self.assertEqual(db.execute("pragma journal_mode").fetchone()[0], "wal")

    def testEachCommitReachesTheDiskBeforeItsDone(self):
        # synchronous is a setting of the connection, so it's read from the recorder's own
        self.assertTrue(self.recorder.available())
        self.assertEqual(self.recorder.store.db.execute("pragma synchronous").fetchone()[0], 2)

    def testADatabaseWrittenByThisCodeOpensAgain(self):
        self.event(0, 50)
        self.recorder.stop()
        again = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        self.assertTrue(again.available())
        again.stop()
        self.assertEqual([name for name in os.listdir(self.folder) if ".broken-" in name], [])
        # the first run's stop wrote no gap row, so the next start adds one where it was last seen
        self.assertEqual([row[:3] for row in self.rows()], [(0, 0, 50), (2, history.ORIGIN_GAP, None)])

    def testANewerDatabaseIsLeftAsItIs(self):
        with self.db() as db:
            db.execute("pragma user_version = 2")
        self.assertFalse(self.recorder.available())
        self.event(0, 50)
        with self.db() as db:
            self.assertEqual(db.execute("select count(*) from sqlite_master").fetchone()[0], 0)
        self.assertIn("newer version", self.errors.getvalue())

    def testACorruptFileIsMovedAsideWithItsWriteLogAndANewOneStarts(self):
        path = os.path.join(self.folder, history.FILE_NAME)
        with open(path, "wb") as f:
            f.write(b"x" * 4096)
        for extension in ("-wal", "-shm"):
            with open(path + extension, "wb") as f:
                f.write(b"log")
        self.assertTrue(self.recorder.available())
        broken = path + ".broken-" + str(START)
        self.assertEqual(sorted(name for name in os.listdir(self.folder) if ".broken-" in name), sorted(os.path.basename(broken + extension) for extension in ("", "-wal", "-shm")))
        with open(broken + "-wal", "rb") as f:
            self.assertEqual(f.read(), b"log")
        self.assertEqual(self.errors.getvalue().count("corrupt"), 1)

    def testAFailureThatIsntCorruptionRenamesNothingAndRetriesLater(self):
        real = sqlite3.connect

        def failing(*args, **kwargs):
            raise sqlite3.OperationalError("disk I/O error")
        with mock.patch.object(sqlite3, "connect", failing):
            self.assertFalse(self.recorder.available())
        self.assertEqual([name for name in os.listdir(self.folder) if ".broken-" in name], [])
        # the next try waits out the retry gap, even with the disk back
        self.assertFalse(self.recorder.available())
        self.clock.now += history.OPEN_RETRY_SECONDS
        self.assertTrue(self.recorder.available())
        self.assertIs(sqlite3.connect, real)

    def testAnOpenFailureThatComesBackAfterARecoveryIsPrintedAgain(self):
        def failing(*args, **kwargs):
            raise sqlite3.OperationalError("disk I/O error")
        with mock.patch.object(sqlite3, "connect", failing):
            self.assertFalse(self.recorder.available())
        self.clock.now += history.OPEN_RETRY_SECONDS
        self.assertTrue(self.recorder.available())
        self.recorder.store.closeQuietly()
        with mock.patch.object(sqlite3, "connect", failing):
            self.assertFalse(self.recorder.available())
        self.assertEqual(self.errors.getvalue().splitlines(), ["Couldn't open the history: disk I/O error", "The history is open again", "Couldn't open the history: disk I/O error"])

    def testAReadFailureThatComesBackAfterARecoveryIsPrintedAgain(self):
        def failing(*args):
            raise sqlite3.OperationalError("disk I/O error")
        for attempt in range(2):
            with mock.patch.object(history, "readSummary", failing):
                with self.assertRaises(history.HistoryUnavailable):
                    self.recorder.summary(KEY)
            self.recorder.summary(KEY)
        self.assertEqual(self.errors.getvalue().splitlines(), ["Couldn't read the history: disk I/O error", "The history can be read again"] * 2)

    def testASummaryReadDoesntReportTheExportRecovering(self):
        def failing(*args):
            raise sqlite3.OperationalError("disk I/O error")
        with mock.patch.object(self.recorder.store, "snapshot", failing):
            with self.assertRaises(history.HistoryUnavailable):
                self.recorder.export()
            self.recorder.summary(KEY)
            with self.assertRaises(history.HistoryUnavailable):
                self.recorder.export()
        self.assertEqual(self.errors.getvalue().splitlines(), ["Couldn't copy the history for an export: disk I/O error"])
        self.recorder.export()
        self.assertEqual(self.errors.getvalue().splitlines(), ["Couldn't copy the history for an export: disk I/O error", "The history can be copied for an export again"])

    def testCorruptionDuringARunStopsTheHistoryAndAsksForTheFullCheck(self):
        self.event(0, 50)
        self.recorder.store.markCorrupt(history.CorruptHistory("test"))
        self.assertFalse(self.recorder.available())
        self.assertTrue(os.path.exists(os.path.join(self.folder, history.INTEGRITY_FLAG)))
        self.recorder.stop()
        again = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        self.assertEqual(self.checksOpening(again), ["pragma integrity_check"])
        self.assertFalse(os.path.exists(os.path.join(self.folder, history.INTEGRITY_FLAG)))
        again.stop()
        self.assertEqual([name for name in os.listdir(self.folder) if ".broken-" in name], [])
        self.assertEqual([row[:3] for row in self.rows()], [(0, 0, 50), (2, history.ORIGIN_GAP, None)])
        # the flag is gone, so the start after that goes back to the quick check
        last = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        self.assertEqual(self.checksOpening(last), ["pragma quick_check"])
        last.stop()

    def checksOpening(self, recorder):
        statements = []
        real = sqlite3.connect

        def tracing(*args, **kwargs):
            db = real(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db
        with mock.patch.object(sqlite3, "connect", tracing):
            self.assertTrue(recorder.available())
        return [sql for sql in statements if sql in ("pragma integrity_check", "pragma quick_check")]

    def testCorruptionDuringARunOpensAgainWithTheFullCheckAfterTheRetryWait(self):
        self.event(0, 50)
        self.recorder.store.markCorrupt(history.CorruptHistory("test"))
        self.at(300)
        self.assertFalse(self.recorder.available())
        self.clock.now = START + 2 + history.OPEN_RETRY_SECONDS
        self.assertEqual(self.checksOpening(self.recorder), ["pragma integrity_check"])
        self.assertFalse(os.path.exists(os.path.join(self.folder, history.INTEGRITY_FLAG)))
        self.at(2 + history.OPEN_RETRY_SECONDS)
        # the reopen gaps the time nothing was saved, and the level memory still holds goes after it, since an unchanged reading saves nothing
        self.assertEqual([row[:3] for row in self.rows()], [(0, history.ORIGIN_EVENT, 50), (2, history.ORIGIN_GAP, None), (2, history.ORIGIN_EVENT, 50)])
        self.event(700, 49)
        self.assertEqual(self.rows()[-1][:3], (700, history.ORIGIN_EVENT, 49))
        self.assertEqual(self.errors.getvalue().splitlines(), ["The history is corrupt (test), so it's closed and checked again in 10 minutes", "The history is open again"])

    def testAHistoryFoundCorruptDuringARunIsMovedAsideAndTheLevelsGoToANewOne(self):
        self.event(0, 50)
        self.event(10, 70, key=OTHER)
        self.recorder.store.markCorrupt(corruption())
        path = os.path.join(self.folder, history.FILE_NAME)
        with open(path, "wb") as f:
            f.write(b"x" * 4096)
        self.at(12 + history.OPEN_RETRY_SECONDS)
        self.assertTrue(os.path.exists(path + ".broken-" + str(START + 12 + history.OPEN_RETRY_SECONDS)))
        self.assertEqual([row[:3] for row in self.rows() if row[1] != history.ORIGIN_GAP], [(0, history.ORIGIN_EVENT, 50), (10, history.ORIGIN_EVENT, 70)])
        with self.db() as db:
            self.assertEqual(sorted(key for (key,) in db.execute("select key from mice")), sorted([KEY, OTHER]))
        self.assertEqual(self.recorder.summary(KEY)["name"], "PRO X3 SUPERSTRIKE")

    def testAHistoryThatKeepsTurningCorruptIsLeftClosedUntilTheNextStart(self):
        self.event(0, 50)
        seconds = 2
        for index in range(history.CORRUPT_REOPENS - 1):
            self.recorder.store.markCorrupt(corruption())
            seconds += history.OPEN_RETRY_SECONDS
            self.at(seconds)
            self.assertTrue(self.recorder.store.isOpen())
        self.recorder.store.markCorrupt(corruption())
        self.at(seconds + 10 * history.OPEN_RETRY_SECONDS)
        self.assertFalse(self.recorder.available())
        self.assertTrue(self.recorder.store.neverOpens())
        self.assertTrue(os.path.exists(os.path.join(self.folder, history.INTEGRITY_FLAG)))
        self.assertEqual(self.errors.getvalue().count("so none is kept until Mouse Battery starts again"), 1)

    def testCorruptionFoundByASummaryStopsTheHistory(self):
        self.event(0, 50)
        self.failQuery(corruption(), "from steps")
        with self.assertRaises(history.HistoryUnavailable):
            self.recorder.summary(KEY)
        self.assertStoppedForCorruption()
        with self.assertRaises(history.HistoryUnavailable):
            self.recorder.summary(KEY)

    def testCorruptionFoundByALevelsReadStopsTheHistory(self):
        self.event(0, 50)
        self.failQuery(corruption(), "from readings")
        with self.assertRaises(history.HistoryUnavailable):
            self.recorder.levels(KEY, "week")
        self.assertStoppedForCorruption()
        with self.assertRaises(history.HistoryUnavailable):
            self.recorder.levels(KEY, "week")

    def testCorruptionFoundByAWriteStopsTheHistoryAndKeepsTheRowForTheReopen(self):
        self.event(0, 50)
        self.failQuery(corruption(), "insert into readings")
        self.event(1800, 49)
        self.assertEqual([row[:3] for row in self.rows()], [(0, 0, 50)])
        self.assertFalse(self.recorder.entries[KEY].loaded)
        self.assertStoppedForCorruption()
        self.at(2500)
        self.assertEqual([row[:3] for row in self.rows() if row[1] in history.READING_ORIGINS].count((1800, history.ORIGIN_EVENT, 49)), 1)

    def testCorruptionFoundLoadingAMouseStopsTheHistory(self):
        self.event(0, 50)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        self.failQuery(corruption(), "from mice")
        self.event(1800, 49)
        self.assertEqual([row[:3] for row in self.rows()], [(0, 0, 50), (2, history.ORIGIN_GAP, None)])
        self.assertStoppedForCorruption()

    def testAnErrorWithoutACodeIsntCorruption(self):
        db = sqlite3.connect(":memory:")
        db.close()
        with self.assertRaises(sqlite3.ProgrammingError) as caught:
            db.execute("select 1")
        self.assertFalse(history.isCorruption(caught.exception))

    def testAnExtendedCorruptionCodeCounts(self):
        error = sqlite3.DatabaseError("index")
        error.sqlite_errorcode = 779
        self.assertTrue(history.isCorruption(error))

    def testTenYearsOfTheWorstCaseStaysUnderTwentyFiveMegabytes(self):
        self.assertTrue(self.recorder.available())
        db = self.recorder.store.db
        rows = []
        steps = []
        at = START
        for day in range(3650):
            for i in range(120):
                at += 720
                wake = i >= 100
                rows.append((1, at, None if wake else i % 100, None, None if wake else 0, None if wake else 2, None, 2 if wake else 0))
                if (not wake):
                    steps.append((1, i % 2, at, 13.5, 50, 49, 2, 1, day))
        with self.recorder.store.transaction():
            db.execute("insert into mice (id, key, source, firstSeen) values (1, 'big', 'hidpp', 0)")
            db.executemany("insert into readings (mouseId, at, seq, percent, level, charging, power, millivolts, origin) values (?, ?, 0, ?, ?, ?, ?, ?, ?)", rows)
            db.executemany("insert into steps (mouseId, kind, at, seq, minutesPerPercent, fromPercent, toPercent, power, unbroken, session) values (?, ?, ?, 0, ?, ?, ?, ?, ?, ?)", steps)
        db.execute("pragma wal_checkpoint(truncate)")
        self.assertLess(os.path.getsize(os.path.join(self.folder, history.FILE_NAME)), 25 * 1024 * 1024)


class TraceTests(RecorderCase):
    def testThePadChargeFromTheProbe(self):
        # 21% discharging off power, then the pad: charging with power 2 in the event that raised it to 22, and a step every 20 to 26 s
        self.event(0, 21)
        self.event(70, 22, charging=1, power=2)
        self.event(89, 23, charging=1, power=2)
        self.event(115, 24, charging=1, power=2)
        self.assertEqual(self.sessions(), [(0, 0, 0, 21, 21, 0, 1, 0, 0, 0), (1, 70, None, 22, None, 2, 3, 0, 0, 0)])
        # these came in the charge's first 2 minutes, which a cable charge on 2026-10-09 showed can rise faster than the battery fills, so they aren't measured even though these two were real
        self.assertEqual(self.steps(), [(1, 89, round(19 / 60, 3), 22, 23, 2, 0), (1, 115, round(26 / 60, 3), 23, 24, 2, 0)])

    def testLiftingOffThePadEndsTheChargeAtItsLastReading(self):
        self.event(0, 21)
        self.event(70, 22, charging=1, power=2)
        self.event(89, 23, charging=1, power=2)
        self.event(300, 22, charging=0, power=0)
        sessions = self.sessions()
        self.assertEqual(sessions[1][:5], (1, 70, 89, 22, 23))
        self.assertEqual(sessions[2][:5], (0, 300, None, 22, None))

    def testTheDischargeStepAndTheTwoWakes(self):
        self.event(0, 22)
        self.marker(600, history.ORIGIN_WAKE)
        self.event(600, 22)
        self.event(706, 21)
        self.marker(1278, history.ORIGIN_WAKE)
        self.event(1278, 21)
        self.assertEqual([row[:3] for row in self.rows()], [(0, 0, 22), (600, 2, None), (600, 0, 22), (706, 0, 21), (1278, 2, None), (1278, 0, 21)])
        # the 22 to 21 drop started at the wake set's reading, which came in at a level reached during the sleep
        self.assertEqual([step[6] for step in self.steps()], [0])

    def testAWakeSetsBatteryEventSentBeforeItsWakeStillCountsAsPartOfIt(self):
        self.recorder.setWakeSupport(KEY, True)
        self.event(0, 60)
        self.event(400, 59)
        self.clock.now = START + 2000
        self.recorder.addReading(KEY, battery(57), history.ORIGIN_EVENT, at=START + 2000)
        self.marker(2001, history.ORIGIN_WAKE)
        self.event(2400, 56)
        self.assertEqual([row[:3] for row in self.rows()][-3:], [(2001, 2, None), (2001, 0, 57), (2400, 0, 56)])
        # 59 to 57 spans the sleep, so it isn't whole, and 57 came in with the wake, so 57 to 56 isn't either
        self.assertEqual([(step[3], step[4], step[6]) for step in self.steps()], [(60, 59, 0), (59, 57, 0), (57, 56, 0)])


    def testAReadingWaitsTwoWholeSecondsFromItsArrival(self):
        self.assertTrue(self.recorder.available())
        self.clock.now = START + 100.9
        self.recorder.addReading(KEY, battery(57), history.ORIGIN_EVENT)
        self.clock.now = START + 102.0
        self.recorder.tick()
        self.assertEqual(self.rows(), [])
        self.clock.now = START + 102.5
        self.recorder.addMarker(KEY, history.ORIGIN_WAKE)
        self.assertEqual([row[:3] for row in self.rows()], [(102, 2, None), (102, 0, 57)])

    def testAWakeLooksBackTwoSecondsFromItsOwnArrival(self):
        self.clock.now = START + 100.1
        self.recorder.addReading(KEY, battery(57), history.ORIGIN_EVENT)
        self.clock.now = START + 102.9
        self.recorder.addMarker(KEY, history.ORIGIN_WAKE)
        self.assertEqual([row[:3] for row in self.rows()], [(100, 0, 57), (102, 2, None)])

    def testAReadingStampedBeforeAWakeSetStaysOutOfIt(self):
        self.assertTrue(self.recorder.available())
        self.clock.now = START + 100
        self.recorder.addReading(KEY, battery(57), history.ORIGIN_EVENT, arrived=self.clock.monotonic() - 2.5)
        self.recorder.addMarker(KEY, history.ORIGIN_WAKE, arrived=self.clock.monotonic())
        self.assertEqual([row[:3] for row in self.rows()], [(100, 0, 57), (100, 2, None)])

class HoldTests(RecorderCase):
    def testAReadingInsideTenSecondsIsHeldAndWrittenWhenTheyreUp(self):
        self.event(0, 50)
        self.event(3, 49)
        self.assertEqual(len(self.rows()), 1)
        self.at(10)
        self.assertEqual([row[:3] for row in self.rows()], [(0, 0, 50), (3, 0, 49)])

    def testALaterReadingReplacesTheHeldOne(self):
        self.event(0, 50)
        self.event(3, 49)
        self.event(5, 48)
        self.at(12)
        self.assertEqual([row[2] for row in self.rows()], [50, 48])

    def testAFlickerBackToTheSavedValueLeavesNothingBehind(self):
        self.event(0, 50)
        self.event(3, 49)
        self.event(5, 50)
        self.at(12)
        self.assertEqual([row[2] for row in self.rows()], [50])

    def testACodeChangeIsNeverHeld(self):
        self.event(0, 50)
        self.event(3, 50, charging=hidpp.CHARGING_ERROR)
        self.assertEqual([row[3] for row in self.rows()], [0, 4])

    def testACodeFourInsideAHoldIsSavedAndTheHeldRowGoesFirst(self):
        self.event(0, 50)
        self.event(3, 49)
        self.event(5, 49, charging=hidpp.CHARGING_ERROR)
        self.assertEqual([(row[2], row[3]) for row in self.rows()], [(50, 0), (49, 0), (49, 4)])

    def testAHeldRowGoesInBeforeAMarker(self):
        self.event(0, 50)
        self.event(3, 49)
        self.marker(6, history.ORIGIN_ASLEEP)
        self.assertEqual([row[:3] for row in self.rows()], [(0, 0, 50), (3, 0, 49), (6, 3, None)])

    def testAWakeSetsReadingDoesntShortenTheNextHold(self):
        self.event(0, 50)
        self.clock.now = START + 100
        self.recorder.addReading(KEY, battery(49), history.ORIGIN_EVENT)
        self.clock.now = START + 101
        self.recorder.addMarker(KEY, history.ORIGIN_WAKE)
        self.clock.now = START + 104
        self.recorder.addReading(KEY, battery(48), history.ORIGIN_EVENT)
        self.at(106)
        self.assertIsNotNone(self.recorder.entries[KEY].held)
        # the hold counts from the wake row's write, not from the earlier arrival of the reading saved with it
        self.at(110.5)
        self.assertIsNotNone(self.recorder.entries[KEY].held)
        self.at(111)
        self.assertIsNone(self.recorder.entries[KEY].held)

    def testTheFirstReadingAfterAMarkerIsWrittenEvenUnchanged(self):
        self.event(0, 50)
        self.marker(600, history.ORIGIN_WAKE)
        self.event(601, 50)
        self.assertEqual([row[:3] for row in self.rows()], [(0, 0, 50), (600, 2, None), (601, 0, 50)])

    def testAnUnchangedReadingWritesNothing(self):
        self.event(0, 50)
        self.event(400, 50, origin=history.ORIGIN_READ)
        self.assertEqual(len(self.rows()), 1)

    def testAVoltageNeedsTwentyMillivoltsToCount(self):
        self.event(0, None, power=None, millivolts=3900)
        self.event(400, None, power=None, millivolts=3890)
        self.event(800, None, power=None, millivolts=3878)
        with self.db() as db:
            self.assertEqual([mv for (mv,) in db.execute("select millivolts from readings")], [3900, 3878])

    def testStopWritesWhatsHeld(self):
        self.event(0, 50)
        self.event(3, 49)
        self.recorder.stop()
        self.assertEqual([row[2] for row in self.rows()], [50, 49])


class TimerTests(RecorderCase):
    def testTheRecordersOwnTimerWritesAWaitingRowAndThenAHeldOne(self):
        self.recorder = history.Recorder(self.folder)
        self.assertTrue(self.recorder.available())
        with mock.patch.object(history, "WAKE_SET_SECONDS", 0.2), mock.patch.object(history, "HOLD_SECONDS", 2):
            self.recorder.addReading(KEY, battery(50), history.ORIGIN_EVENT)
            self.assertTrue(waitUntil(lambda: len(self.rows()) == 1))
            self.recorder.addReading(KEY, battery(49), history.ORIGIN_EVENT)
            entry = self.recorder.entries[KEY]
            self.assertTrue(waitUntil(lambda: entry.held is not None))
            self.assertEqual(len(self.rows()), 1)
            self.assertTrue(waitUntil(lambda: len(self.rows()) == 2))
        self.assertEqual([row[2] for row in self.rows()], [50, 49])

    def testTheTimerWaitsOnTheMonotonicClock(self):
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, monotonic=self.clock.monotonic)
        self.clock.now = START + 100
        self.recorder.addReading(KEY, battery(50), history.ORIGIN_EVENT)
        self.assertAlmostEqual(self.recorder.timer.interval(), history.WAKE_SET_SECONDS * 1000, delta=5)
        self.clock.now = START - 2 * 60 * 60
        self.recorder.schedule()
        self.assertAlmostEqual(self.recorder.timer.interval(), history.WAKE_SET_SECONDS * 1000, delta=5)

    def testAnOpenThatFailsAtTheStartIsRetriedOnTheTimerWithNoMouse(self):
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, monotonic=self.clock.monotonic)
        with self.failOpening():
            self.assertFalse(self.recorder.available())
        self.assertTrue(self.recorder.timer.isActive())
        self.assertAlmostEqual(self.recorder.timer.interval(), history.OPEN_RETRY_SECONDS * 1000, delta=5)
        self.clock.now += history.OPEN_RETRY_SECONDS
        self.recorder.tick()
        self.assertTrue(self.recorder.store.isOpen())

    def testCorruptionFoundByASummaryStartsTheReopenTimer(self):
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, monotonic=self.clock.monotonic)
        self.failQuery(corruption(), "from mice")
        with self.assertRaises(history.HistoryUnavailable):
            self.recorder.summary(KEY)
        self.assertTrue(self.recorder.timer.isActive())
        self.assertAlmostEqual(self.recorder.timer.interval(), history.OPEN_RETRY_SECONDS * 1000, delta=5)


class SessionTests(RecorderCase):
    def setUp(self):
        super().setUp()
        self.recorder.setWakeSupport(KEY, True)

    def testARiseOfTwoInfersACharge(self):
        self.event(0, 40)
        self.event(600, 42)
        self.assertEqual([(s[0], s[3], s[9]) for s in self.sessions()], [(0, 40, 0), (1, 42, 1)])

    def testTwoRisesOfOneInARowInferACharge(self):
        self.event(0, 40)
        self.event(600, 41)
        self.event(1200, 42)
        self.assertEqual([(s[0], s[3], s[9]) for s in self.sessions()], [(0, 40, 0), (1, 42, 1)])

    def testASingleRiseOfOneIsNoCharge(self):
        self.event(0, 40)
        self.event(600, 41)
        self.event(1200, 40)
        self.assertEqual([s[0] for s in self.sessions()], [0])

    def testARiseAcrossAWakeIsntCountedTowardACharge(self):
        self.event(0, 40)
        self.marker(600, history.ORIGIN_WAKE)
        self.event(601, 42)
        self.assertEqual([s[0] for s in self.sessions()], [0])

    def testAnOutageAcrossAReadingAndAWakeSavesNothingAcrossTheWake(self):
        self.event(0, 50)
        with self.locked():
            self.event(600, 47)
            self.marker(610, history.ORIGIN_WAKE)
        self.at(1300)
        self.event(1400, 50)
        self.assertEqual([row[:3] for row in self.rows()], [(0, history.ORIGIN_EVENT, 50), (600, history.ORIGIN_GAP, None), (600, history.ORIGIN_EVENT, 47), (610, history.ORIGIN_WAKE, None), (1400, history.ORIGIN_EVENT, 50)])
        self.assertEqual([session[0] for session in self.sessions()], [history.DISCHARGE])
        self.assertEqual(self.sessions()[0][9], 0)
        self.assertEqual(self.sessions()[0][6], 3)
        self.assertEqual(self.steps(), [])

    def testAChargeDoneWhileAsleepIsSavedByItsEnds(self):
        self.event(0, 30)
        self.marker(600, history.ORIGIN_WAKE)
        self.event(5000, 80)
        self.assertEqual([(s[0], s[1], s[2], s[3], s[4], s[9]) for s in self.sessions()], [(0, 0, 0, 30, 30, 0), (1, 0, 5000, 30, 80, 1), (0, 5000, None, 80, None, 0)])

    def testAChargeAcrossAReboot(self):
        self.event(0, 30)
        self.marker(600, history.ORIGIN_GAP)
        self.event(30000, 90)
        self.assertEqual([(s[0], s[9]) for s in self.sessions()], [(0, 0), (1, 1), (0, 0)])

    def rest(self, start, end):
        self.marker(start, history.ORIGIN_ASLEEP)
        self.marker(end, history.ORIGIN_WAKE)

    def testAReboundAfterARestIsNoCharge(self):
        # a friend's PRO X Wireless read 41, rested, woke at 47, and fell back to 41 within 17 minutes (2026-10-22)
        self.event(0, 41)
        self.rest(600, 9000)
        self.event(9001, 47)
        self.event(9100, 45)
        self.event(9400, 43)
        self.assertEqual([(s[0], s[1], s[2], s[3], s[6], s[9]) for s in self.sessions()], [(0, 0, None, 41, 4, 0)])

    def testAReboundsStepsMoveToTheDischargeItRejoins(self):
        self.event(0, 41)
        self.rest(600, 9000)
        self.event(9001, 47)
        self.event(9100, 46)
        self.event(9200, 44)
        self.event(9300, 43)
        with self.db() as db:
            sessionIds = {row[0] for row in db.execute("select id from sessions")}
            stepSessions = {row[0] for row in db.execute("select session from steps")}
        self.assertEqual(len(sessionIds), 1)
        self.assertEqual(stepSessions, sessionIds)

    def testAReboundIsntDrainedTwice(self):
        self.event(0, 41)
        self.rest(600, 9000)
        self.event(9001, 47)
        self.event(9100, 44)
        self.event(20000, 38)
        self.event(20600, 38, charging=1, power=1)
        drained = sum(month["drained"] for month in self.recorder.summary(KEY)["monthly"])
        self.assertEqual(drained, 3)

    def testDropsWhileAReboundSettlesArentMeasured(self):
        self.event(0, 41)
        self.rest(600, 9000)
        self.event(9001, 47)
        self.event(9100, 44)
        for index, percent in enumerate((43, 42, 41, 40, 39)):
            self.event(9200 + 100 * index, percent)
        self.event(11400, 38)
        self.event(13200, 37)
        self.assertEqual([(s[3], s[4]) for s in self.steps() if s[6]], [(38, 37)])

    def testDropsWhileAReboundSettlesArentMeasuredAfterAFailedWrite(self):
        self.event(0, 59)
        self.rest(600, 9000)
        self.event(9001, 65)
        self.event(9100, 62)
        self.failQuery(sqlite3.OperationalError("full"), "insert into readings")
        for index, percent in enumerate((58, 57, 56, 55, 54)):
            self.event(9200 + 100 * index, percent)
        self.assertEqual(len(self.failedQueries), 1)
        self.assertEqual([(s[3], s[4]) for s in self.steps() if s[6]], [])

    def fallBackWithAFailedWrite(self, failing):
        self.event(0, 41)
        self.rest(600, 9000)
        self.event(9001, 47)
        for index, percent in enumerate((46, 45, 44, 43, 42, 41)):
            if (percent == failing):
                self.failQuery(sqlite3.OperationalError("full"), "insert into readings")
            self.event(9100 + 100 * index, percent)
        self.assertEqual(len(self.failedQueries), 1)
        self.assertEqual([s[0] for s in self.sessions()], [history.DISCHARGE])

    def testAReboundStillRejoinsAfterAFailedWriteOfAnEarlierDrop(self):
        self.fallBackWithAFailedWrite(46)

    def testAReboundStillRejoinsAfterAFailedWriteOfTheDropThatRejoins(self):
        self.fallBackWithAFailedWrite(44)

    def testARiseThatHoldsIsStillACharge(self):
        self.event(0, 41)
        self.rest(600, 9000)
        self.event(9001, 47)
        self.event(9100, 46)
        self.event(9001 + history.REBOUND_SECONDS + 1, 44)
        self.assertEqual([(s[0], s[3], s[4], s[9]) for s in self.sessions()], [(0, 41, 41, 0), (1, 41, 47, 1), (0, 47, None, 0)])

    def testARejoinedRiseStaysOneDischargeAfterARestart(self):
        self.event(0, 41)
        self.rest(600, 9000)
        self.event(9001, 47)
        self.event(9100, 44)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)
        self.recorder.setWakeSupport(KEY, True)
        self.event(9700, 43)
        self.assertEqual([(s[0], s[3], s[6]) for s in self.sessions()], [(0, 41, 4)])

    def testALinkComingBackKeepsARiseWaitingToTurnOutARebound(self):
        # a link up writes its wake, the battery event of the same wake, and then the gap row, as a friend's MX Master 3S did after 17 rests (2026-12-08)
        self.event(0, 41)
        self.rest(600, 9000)
        self.clock.now = START + 9001
        self.recorder.addReading(KEY, battery(47, 0, 0), history.ORIGIN_EVENT, at=START + 9001)
        self.marker(9001, history.ORIGIN_GAP)
        self.assertEqual([r[1] for r in self.rows()][-3:], [history.ORIGIN_WAKE, history.ORIGIN_EVENT, history.ORIGIN_GAP])
        self.event(9100, 43)
        self.assertEqual([(s[0], s[3], s[6]) for s in self.sessions()], [(0, 41, 3)])

    def testALinkComingBackKeepsARejoinedRisesSettleWait(self):
        self.event(0, 60)
        self.event(1800, 59)
        self.rest(2000, 9000)
        self.event(9001, 65)
        self.event(9100, 62)
        self.marker(9150, history.ORIGIN_WAKE)
        self.marker(9150, history.ORIGIN_GAP)
        self.event(9200, 58)
        self.event(9300, 57)
        self.event(9400, 56)
        # the drop from 57 started within DISCHARGE_MEASURE_SECONDS of the rise, while the level could still be settling
        self.assertIn((9400, 57, 56, 0), [(s[1], s[3], s[4], s[6]) for s in self.steps()])

    def testAMouseWithFivePointStepsNeedsTwoStepsAcrossARest(self):
        # a friend's MX Master 3S reports in steps of 5, and woke a step higher after most rests (2026-10-14)
        self.event(0, 30)
        self.rest(600, 7000)
        self.event(7001, 35)
        self.assertEqual([s[0] for s in self.sessions()], [0])
        self.rest(7600, 30000)
        self.event(30001, 45)
        self.assertEqual([(s[0], s[3], s[4], s[9]) for s in self.sessions()], [(0, 30, 35, 0), (1, 35, 45, 1), (0, 45, None, 0)])

    def testAMouseWithFinerStepsNeedsFivePointsAcrossARest(self):
        self.event(0, 41)
        self.rest(600, 9000)
        self.event(9001, 46)
        self.assertEqual([(s[0], s[9]) for s in self.sessions()], [(0, 0), (1, 1), (0, 0)])

    def testFinerStepsAreFoundAfterARestart(self):
        self.event(0, 41)
        self.event(600, 40)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)
        self.recorder.setWakeSupport(KEY, True)
        self.event(9000, 45)
        self.assertEqual([(s[0], s[9]) for s in self.sessions()], [(0, 0), (1, 1), (0, 0)])

    def testAChargingCodeWinsOverTheFivePointRule(self):
        self.event(0, 40)
        self.marker(600, history.ORIGIN_GAP)
        self.event(5000, 60, charging=1, power=2)
        self.assertEqual([(s[0], s[3], s[4], s[9]) for s in self.sessions()], [(0, 40, 40, 0), (1, 60, None, 0)])

    def testFullEndsACharge(self):
        self.event(0, 98, charging=1, power=2)
        self.event(600, 100, charging=hidpp.CHARGING_FULL, power=2)
        self.assertEqual([(s[0], s[3], s[4]) for s in self.sessions()], [(1, 98, 98), (0, 100, None)])

    def testPowerGoingToZeroEndsACharge(self):
        self.event(0, 60, charging=1, power=2)
        self.event(600, 61, charging=1, power=0)
        self.assertEqual([s[0] for s in self.sessions()], [1, 0])

    def testAMissingPowerByteIsntAChangeOfPower(self):
        self.event(0, 60, charging=1, power=2)
        self.event(600, 61, charging=1, power=None)
        self.assertEqual([s[0] for s in self.sessions()], [1])

    def testAnInferredChargeEndsOnADropNotOnCodeZero(self):
        self.event(0, 40)
        self.event(600, 43)
        self.event(1200, 45)
        self.event(1800, 44)
        self.assertEqual([(s[0], s[3], s[4], s[9]) for s in self.sessions()], [(0, 40, 40, 0), (1, 43, 45, 1), (0, 44, None, 0)])

    def testAMouseWithoutWakeSupportNeedsFivePoints(self):
        self.recorder.setWakeSupport(KEY, False)
        self.event(0, 40)
        self.event(600, 42)
        self.event(1200, 41)
        self.event(1800, 46)
        self.assertEqual([(s[0], s[3]) for s in self.sessions()], [(0, 40), (1, 46)])

    def testAMouseWithoutWakeSupportNeedsThreeRisesOfOne(self):
        self.recorder.setWakeSupport(KEY, False)
        self.event(0, 40)
        self.event(600, 41)
        self.event(1200, 42)
        self.assertEqual([s[0] for s in self.sessions()], [0])
        self.event(1800, 43)
        self.assertEqual([s[0] for s in self.sessions()], [0, 1])

    def testAMouseWhoseWakesArentSeenNeedsFivePoints(self):
        # saved with wake support, but the receiver hasn't found the index this run
        self.recorder.setWakeSupport(KEY, None)
        self.event(0, 40)
        self.event(600, 42)
        self.assertEqual([s[0] for s in self.sessions()], [0])
        self.event(1200, 47)
        self.assertEqual([(s[0], s[3]) for s in self.sessions()], [(0, 40), (1, 47)])

    def testAMouseWhoseWakesArentSeenNeedsThreeRisesOfOne(self):
        self.recorder.setWakeSupport(KEY, None)
        self.event(0, 40)
        self.event(600, 41)
        self.event(1200, 42)
        self.assertEqual([s[0] for s in self.sessions()], [0])
        self.event(1800, 43)
        self.assertEqual([s[0] for s in self.sessions()], [0, 1])

    def testSessionCountsSlowAndErrorReadings(self):
        self.event(0, 30, charging=hidpp.CHARGING_SLOW, power=1)
        self.event(600, 31, charging=hidpp.CHARGING_SLOW, power=1)
        self.event(1200, 32, charging=hidpp.CHARGING_ERROR, power=1)
        self.assertEqual(self.sessions()[0][5:9], (1, 3, 2, 1))

    def testALevelOnlyMouseGetsSessionsByCodeAndNoSteps(self):
        self.recorder.addReading(KEY, hidpp.BatteryReading(None, 0, level="good"), history.ORIGIN_EVENT, at=START)
        self.recorder.addReading(KEY, hidpp.BatteryReading(None, 1, level="good"), history.ORIGIN_EVENT, at=START + 600)
        self.at(700)
        self.assertEqual([s[0] for s in self.sessions()], [0, 1])
        self.assertEqual(self.steps(), [])


class StepTests(RecorderCase):
    def setUp(self):
        super().setUp()
        self.recorder.setWakeSupport(KEY, True)

    def drops(self, *pairs):
        for seconds, percent in pairs:
            self.event(seconds, percent)

    def testWholeDropsAreUnbroken(self):
        self.drops((0, 80), (1800, 79), (3600, 78), (5400, 77))
        self.assertEqual([(s[3], s[4], s[2], s[6]) for s in self.steps()], [(80, 79, 30.0, 0), (79, 78, 30.0, 1), (78, 77, 30.0, 1)])

    def testARestInsideAStepCostsOnlyThatStep(self):
        self.drops((0, 80), (1800, 79))
        self.marker(2000, history.ORIGIN_WAKE)
        self.drops((2001, 79), (3600, 78), (5400, 77))
        self.assertEqual([(s[3], s[4], s[6]) for s in self.steps()], [(80, 79, 0), (79, 78, 0), (78, 77, 1)])

    def testAReboundIsntANewLow(self):
        self.drops((0, 80), (1800, 79), (3600, 78), (4000, 79), (4400, 78), (6200, 77))
        # the second 78 isn't below the first, so neither drop from it counts, since each would start partway through a percent already passed
        self.assertEqual([(s[3], s[4], s[6]) for s in self.steps()], [(80, 79, 0), (79, 78, 1), (79, 78, 0), (78, 77, 0)])

    def testADropOnAChargerIsntUnbroken(self):
        self.event(0, 50, power=2)
        self.event(1800, 49, power=2)
        self.event(3600, 48, power=2)
        self.assertEqual([s[6] for s in self.steps()], [0, 0])

    def testAPowerSeenWithNoPercentReachesTheStep(self):
        self.drops((0, 80), (1800, 79))
        self.event(2700, None, power=2, level="good")
        self.event(3600, 78)
        # the mouse was on a dock partway through the 79, so that drop isn't whole
        self.assertEqual([(s[3], s[4], s[5], s[6]) for s in self.steps()], [(80, 79, 0, 0), (79, 78, 2, 0)])

    def testThePowerAfterAReportWithoutItReachesTheStep(self):
        self.drops((0, 80), (1800, 79))
        self.event(2400, None, power=None, level="good")
        self.event(2700, None, power=2, level="good")
        self.event(3600, 78)
        self.assertIn((2700, history.ORIGIN_EVENT, None, 0, 2), self.rows())
        self.assertEqual([(s[3], s[4], s[5], s[6]) for s in self.steps()], [(80, 79, 0, 0), (79, 78, 2, 0)])

    def testAReportWithoutThePowerAfterOneWithItIsNoChange(self):
        self.drops((0, 80), (1800, 79))
        self.event(2400, None, power=2, level="good")
        self.event(2700, None, power=None, level="good")
        self.assertNotIn(2700, [row[0] for row in self.rows()])

    def testAMouseWithoutWakeSupportHasNoUnbrokenDrops(self):
        self.recorder.setWakeSupport(KEY, False)
        self.drops((0, 80), (1800, 79), (3600, 78))
        self.assertEqual([s[6] for s in self.steps()], [0, 0])

    def testTheFirstRiseAfterAChargingCodeWithNoChangeIsntWhole(self):
        self.event(0, 30)
        self.event(600, 30, charging=1, power=2)
        self.event(900, 31, charging=1, power=2)
        self.event(1200, 32, charging=1, power=2)
        self.assertEqual([(s[3], s[4], s[6]) for s in self.steps()], [(30, 31, 0), (31, 32, 1)])

    def testNoDropIsUnbrokenWhileTheReceiverCantSeeWakes(self):
        self.recorder.setWakeSupport(KEY, None)
        self.drops((0, 80), (1800, 79), (3600, 78))
        self.assertEqual((self.recorder.reportsItself(KEY), self.recorder.summary(KEY)["wakeSupport"]), (False, True))
        # the step in progress when the index comes back may hold a sleep nothing saw
        self.recorder.setWakeSupport(KEY, True)
        self.drops((5400, 77), (7200, 76))
        self.assertEqual([(s[3], s[4], s[6]) for s in self.steps()], [(80, 79, 0), (79, 78, 0), (78, 77, 0), (77, 76, 1)])
        with self.db() as db:
            self.assertEqual(db.execute("select wakeSupport from mice").fetchone()[0], 1)

    def testAMultiPointStepIsMinutesPerPoint(self):
        self.drops((0, 80), (1800, 79), (3600, 76))
        self.assertEqual(self.steps()[-1][2:5], (10.0, 79, 76))

    def testAClockThatSteppedBackSavesNoStepWithoutABootClock(self):
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        self.drops((5000, 80), (6800, 79), (100, 78))
        # stopping writes the held row, so the 79 to 78 step reaches the length check
        self.recorder.stop()
        self.assertIn((100, 0, 78), [row[:3] for row in self.rows()])
        self.assertEqual([(s[3], s[4]) for s in self.steps()], [(80, 79)])


class UPowerWakeTests(RecorderCase):
    def upower(self, seconds, percent, charging=0):
        self.clock.now = START + seconds
        self.recorder.addReading(OTHER, hidpp.BatteryReading(percent, charging), history.ORIGIN_UPOWER, name="G703 LS", source=history.SOURCE_UPOWER, at=START + seconds)
        self.at(seconds + history.WAKE_SET_SECONDS)

    def upowerMarker(self, seconds, origin):
        self.clock.now = START + seconds
        self.recorder.addMarker(OTHER, origin, source=history.SOURCE_UPOWER, at=START + seconds)

    def testWakeSupportIsSavedForAUPowerMouse(self):
        self.upower(0, 80)
        self.recorder.setWakeSupport(OTHER, True, source=history.SOURCE_UPOWER)
        summary = self.recorder.summary(OTHER)
        self.assertEqual((summary["source"], summary["wakeSupport"]), (history.SOURCE_UPOWER, True))
        with self.db() as db:
            self.assertEqual(db.execute("select source, wakeSupport from mice where key = ?", (OTHER,)).fetchone(), (history.SOURCE_UPOWER, 1))

    def testUPowerWakeSupportLeavesAHidppMouseAlone(self):
        self.event(0, 80)
        self.recorder.setWakeSupport(KEY, True, source=history.SOURCE_UPOWER)
        summary = self.recorder.summary(KEY)
        self.assertEqual((summary["source"], summary["wakeSupport"]), (history.SOURCE_HIDPP, False))

    def testDropsCountOnlyOnceASleepHasBeenSeen(self):
        self.upower(0, 80)
        self.upower(1800, 79)
        self.upower(3600, 78)
        self.upowerMarker(3700, history.ORIGIN_ASLEEP)
        self.upowerMarker(4000, history.ORIGIN_WAKE)
        self.recorder.setWakeSupport(OTHER, True, source=history.SOURCE_UPOWER)
        self.upower(4001, 77)
        self.upower(5800, 76)
        self.upower(7600, 75)
        # 79 to 78 is whole but came before any seen sleep, 78 to 77 spans the sleep, and 77 to 76 starts at the wake
        self.assertEqual([(s[3], s[4], s[6]) for s in self.steps()], [(80, 79, 0), (79, 78, 0), (78, 77, 0), (77, 76, 0), (76, 75, 1)])

    def seeASleep(self):
        self.upower(0, 60)
        self.upowerMarker(100, history.ORIGIN_ASLEEP)
        self.upowerMarker(400, history.ORIGIN_WAKE)
        self.recorder.setWakeSupport(OTHER, True, source=history.SOURCE_UPOWER)

    def testAUPowerRiseIsNoCharge(self):
        # the kernel's voltage table moves a percent every 3 or 4 mV in the middle of the range, so a G703 wobbles up while in use
        self.seeASleep()
        self.upower(401, 58)
        self.upower(1000, 60)
        self.upower(1600, 61)
        self.upower(2200, 62)
        self.assertEqual([s[0] for s in self.sessions()], [0])

    def testAUPowerRiseAcrossASleepIsNoCharge(self):
        self.seeASleep()
        self.upower(401, 55)
        self.upowerMarker(1000, history.ORIGIN_ASLEEP)
        self.upowerMarker(9000, history.ORIGIN_WAKE)
        self.upower(9001, 62)
        self.assertEqual([(s[0], s[9]) for s in self.sessions()], [(0, 0), (0, 0)])

    def testAUPowerChargingStateStillStartsACharge(self):
        self.seeASleep()
        self.upower(401, 60, charging=hidpp.CHARGING_CHARGING)
        self.upower(1000, 62, charging=hidpp.CHARGING_CHARGING)
        self.assertEqual([(s[0], s[3], s[9]) for s in self.sessions()], [(0, 60, 0), (1, 60, 0)])

    def testAFirstWakeWhileTheHistoryIsDownLeavesEarlierDropsUnmeasured(self):
        with self.failOpening():
            self.upower(0, 80)
            self.upower(1800, 79)
            self.upower(3600, 78)
            self.upowerMarker(3700, history.ORIGIN_ASLEEP)
            self.upowerMarker(4000, history.ORIGIN_WAKE)
            self.recorder.setWakeSupport(OTHER, True, source=history.SOURCE_UPOWER)
        self.at(4700)
        self.assertEqual(self.recorder.entries[OTHER].unsavedRows, [])
        self.assertEqual([(s[3], s[4], s[6]) for s in self.steps()], [(80, 79, 0), (79, 78, 0)])

    def testAFirstWakeLeavesEarlierDropsUnmeasuredAfterAFailedQueueSave(self):
        with self.failOpening():
            self.upower(0, 80)
            self.upower(1800, 79)
            self.upower(3600, 78)
            self.upowerMarker(3700, history.ORIGIN_ASLEEP)
            self.upowerMarker(4000, history.ORIGIN_WAKE)
            self.recorder.setWakeSupport(OTHER, True, source=history.SOURCE_UPOWER)
        self.clock.now = START + 4700
        self.failQuery(sqlite3.OperationalError("full"), "insert into readings")
        self.recorder.tick()
        self.assertEqual(len(self.failedQueries), 1)
        self.at(4700 + history.OPEN_RETRY_SECONDS)
        self.assertEqual(self.recorder.entries[OTHER].unsavedRows, [])
        self.assertEqual([(s[3], s[4], s[6]) for s in self.steps()], [(80, 79, 0), (79, 78, 0)])

    def testAFailedTrackLookupKeepsTheWakeFlagTheQueueStartedWith(self):
        self.seed("upower", OTHER)
        with self.failOpening():
            self.upower(0, 80)
            self.upower(1800, 79)
            self.upower(3600, 78)
            self.upowerMarker(3700, history.ORIGIN_ASLEEP)
            self.upowerMarker(4000, history.ORIGIN_WAKE)
            self.recorder.setWakeSupport(OTHER, True, source=history.SOURCE_UPOWER)
        self.clock.now = START + 4700
        self.failQuery(sqlite3.OperationalError("disk I/O error"), "from tracks join sessions")
        self.recorder.tick()
        self.assertEqual(len(self.failedQueries), 1)
        self.at(4700 + history.OPEN_RETRY_SECONDS)
        self.assertEqual([(s[3], s[4], s[6]) for s in self.steps()], [(80, 79, 0), (79, 78, 0)])
        # the save ended that queue, so the next one starts with the flag saved since
        entry = self.recorder.entries[OTHER]
        with self.failOpening():
            self.upower(5400, 77)
        self.clock.now = START + 5400 + history.WAKE_SET_SECONDS + history.OPEN_RETRY_SECONDS
        self.failQuery(sqlite3.OperationalError("disk I/O error"), "from tracks join sessions")
        self.recorder.tick()
        self.assertEqual((len(self.failedQueries), len(entry.unsavedRows)), (1, 1))
        self.assertEqual(entry.loadedWake, (True, history.SOURCE_UPOWER))


class SourceBoundaryTests(RecorderCase):
    def testAHidppRiseAfterAUPowerReadingInfersNoCharge(self):
        self.upower(0, 40)
        self.upower(600, 38)
        self.event(1200, 50)
        sessions = self.sessions()
        self.assertEqual([(row[0], row[9]) for row in sessions], [(history.DISCHARGE, 0), (history.DISCHARGE, 0)])
        self.assertEqual(sessions[0][2], 600)
        with self.db() as db:
            self.assertEqual([row[0] for row in db.execute("select source from sessions order by id")], ["upower", "hidpp"])

    def testTheBoundaryHoldsAfterARestart(self):
        self.upower(0, 40)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)
        self.event(1200, 50)
        self.assertEqual([row[9] for row in self.sessions()], [0, 0])
        self.assertEqual(len(self.sessions()), 2)

    def restart(self):
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)
        return self.recorder.entryFor(KEY)

    def testARestoredUPowerSessionKeepsItsSource(self):
        self.upower(0, 40)
        self.upower(600, 38)
        entry = self.restart()
        self.assertTrue(self.recorder.ensureLoaded(entry))
        self.assertTrue(self.recorder.store.sessionSource)
        self.assertEqual(entry.track.session.source, history.SOURCE_UPOWER)
        self.assertEqual(len(self.sessions()), 1)

    def testAFailedBackfillThenAHandoverKeepsEachSessionsOwnSource(self):
        with self.failingStatement(sqlite3.OperationalError("database or disk is full"), "update sessions set source") as failed:
            self.upower(0, 41)
            self.event(600, 40)
            self.restart()
            self.assertTrue(self.recorder.available())
        self.assertEqual(len(failed), 1)
        with self.db() as db:
            self.assertEqual(db.execute("select startPercent, source from sessions order by id").fetchall(), [(41, "upower"), (40, "hidpp")])

    def testAFailedBackfillOnAnAddedColumnStillSavesTheSource(self):
        self.assertTrue(self.recorder.available())
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)
        with self.failingStatement(sqlite3.OperationalError("database or disk is full"), "update sessions set source") as failed:
            self.assertTrue(self.recorder.available())
        self.assertEqual(len(failed), 1)
        self.assertTrue(self.recorder.store.sessionSource)
        self.upower(0, 41)
        with self.db() as db:
            self.assertEqual(db.execute("select source from sessions").fetchall(), [("upower",)])

    def legacyUPowerSession(self, sessionSource=True):
        # a UPower session in a history 1.2.6 wrote, whose claim by HID++ with no reading saved hidpp for the mouse
        self.upower(0, 49)
        self.recorder.stop()
        with self.db() as db:
            if (sessionSource):
                db.execute("update sessions set source = 'hidpp'")
            else:
                db.execute("alter table sessions drop column source")
                db.execute("alter table tracks drop column percents")
            db.execute("update mice set source = 'hidpp'")
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)

    def testALegacySessionGetsTheSourceOfItsOwnReadings(self):
        self.legacyUPowerSession(sessionSource=False)
        self.upower(600, 48)
        with self.db() as db:
            self.assertEqual(db.execute("select mice.source, sessions.source, readingCount from mice join sessions on mouseId = mice.id").fetchall(), [("upower", "upower", 2)])

    def testAReadingOfAnotherSourceEndsASessionLabeledWithTheOther(self):
        self.legacyUPowerSession()
        self.upower(600, 48)
        with self.db() as db:
            self.assertEqual(db.execute("select endAt - ?, source, readingCount from sessions order by id", (START,)).fetchall(), [(0, "hidpp", 1), (None, "upower", 1)])

    def testARestoredSessionWithoutTheColumnTakesItsReadingsSource(self):
        self.legacyUPowerSession(sessionSource=False)
        entry = self.recorder.entryFor(KEY)
        with mock.patch.object(history.Store, "addColumn", side_effect=lambda *args, **kwargs: (False, False)):
            self.assertTrue(self.recorder.ensureLoaded(entry))
        self.assertFalse(self.recorder.store.sessionSource)
        self.assertEqual(entry.track.session.source, history.SOURCE_UPOWER)

    def testAChargingCodeOnTheFirstRowStartsACharge(self):
        self.upower(0, 40)
        self.event(600, 41, charging=hidpp.CHARGING_CHARGING)
        with self.db() as db:
            self.assertEqual(db.execute("select kind, source from sessions order by id").fetchall(), [(history.DISCHARGE, "upower"), (history.CHARGE, "hidpp")])

    def testAWaitingReboundIsClearedAtTheBoundary(self):
        track = history.Track(True)
        writer = history.NullWriter()
        track.applyReading(history.Row(START, history.ORIGIN_EVENT, 40, power=1), writer)
        track.applyMarker(history.Row(START + 600, history.ORIGIN_GAP), writer)
        track.applyReading(history.Row(START + 1200, history.ORIGIN_EVENT, 50), writer)
        self.assertIsNotNone(track.rebound)
        self.assertEqual(track.lastPower, 1)
        track.applyReading(history.Row(START + 1300, history.ORIGIN_UPOWER, 44), writer)
        self.assertIsNone(track.rebound)
        self.assertFalse(track.step.live)
        self.assertEqual(list(track.percents), [44])
        self.assertIsNone(track.lastPower)

    def testAHidppEventRightAfterAUPowerReadingSetsNoReportsItself(self):
        track = history.Track(True)
        writer = history.NullWriter()
        track.applyReading(history.Row(START, history.ORIGIN_UPOWER, 60), writer)
        track.applyReading(history.Row(START + 600, history.ORIGIN_UPOWER, 59), writer)
        track.applyReading(history.Row(START + 1200, history.ORIGIN_EVENT, 58), writer)
        self.assertIsNone(track.reportsItselfSince)
        self.assertFalse(track.step.live)

    def testAVoltageOnlyReadingAtTheBoundaryStartsNoStep(self):
        track = history.Track(True)
        writer = history.NullWriter()
        track.applyReading(history.Row(START, history.ORIGIN_UPOWER, 60), writer)
        track.applyReading(history.Row(START + 600, history.ORIGIN_EVENT, None, millivolts=3900), writer)
        self.assertIsNone(track.step)
        self.assertEqual(track.session.kind, history.DISCHARGE)

    def testARestartAfterASwitchRestoresPercentsFromTheTrack(self):
        # a coarse HID++ mouse whose first reading after UPower is a five, then a restart, then a 5 point rise
        self.upower(0, 41)
        self.event(600, 40)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)
        self.event(1800, 45)
        # newestPercents would read 41 and 40, call the mouse fine, and infer a charge on the 5 point rise
        self.assertEqual([row[9] for row in self.sessions()], [0, 0])

    def failColumnCheck(self, table, column):
        # the first check addColumn makes of the given column fails, whatever order the open checks the columns in
        store = self.recorder.store
        realCheck = store.hasColumn
        realAdd = store.addColumn
        adding = []
        failed = []

        def addColumn(addedTable, addedColumn, *args, **kwargs):
            adding.append((addedTable, addedColumn))
            try:
                return realAdd(addedTable, addedColumn, *args, **kwargs)
            finally:
                adding.pop()

        def hasColumn(checkedTable, checkedColumn):
            if (not failed and adding and adding[-1] == (table, column) == (checkedTable, checkedColumn)):
                failed.append((checkedTable, checkedColumn))
                raise sqlite3.OperationalError("disk I/O error")
            return realCheck(checkedTable, checkedColumn)
        store.hasColumn = hasColumn
        store.addColumn = addColumn
        return failed

    def testAFailedCheckOfTheTrackPercentsColumnKeepsTheSavedPercents(self):
        self.upower(0, 41)
        self.event(600, 40)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)
        failed = self.failColumnCheck("tracks", "percents")
        self.event(1800, 45)
        self.assertEqual(failed, [("tracks", "percents")])
        self.assertIn("Couldn't update the history for this version (disk I/O error)", self.errors.getvalue())
        self.assertTrue(self.recorder.store.trackPercents)
        with self.db() as db:
            self.assertEqual(db.execute("select percents from tracks").fetchone(), ("[40, 45]",))
        self.assertEqual([row[9] for row in self.sessions()], [0, 0])

    def testAFailedCheckOfTheSessionSourceColumnKeepsSavingSources(self):
        self.event(0, 50)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)
        failed = self.failColumnCheck("sessions", "source")
        self.upower(600, 48)
        self.assertEqual(failed, [("sessions", "source")])
        self.assertIn("Couldn't update the history for this version (disk I/O error)", self.errors.getvalue())
        self.assertTrue(self.recorder.store.sessionSource)
        with self.db() as db:
            self.assertEqual([source for (source,) in db.execute("select source from sessions order by id")], ["hidpp", "upower"])


class OwnershipTests(RecorderCase):
    def source(self, key=KEY):
        with self.db() as db:
            return db.execute("select source from mice where key = ?", (key,)).fetchone()[0]

    def kept(self, source=history.SOURCE_UPOWER, key=KEY):
        state = self.recorder.sources.get(key, {}).get(source)
        return None if state is None else state.kept

    def testUPowerTakesTheKeyWhenHidppMarksASleep(self):
        self.event(0, 50)
        self.upower(600, 48)
        self.assertEqual([row[2] for row in self.rows()], [50])
        self.asleep(700)
        self.at(710)
        self.assertEqual([row[1] for row in self.rows()][-2:], [history.ORIGIN_GAP, history.ORIGIN_UPOWER])
        self.assertEqual(self.rows()[-1][0], 700)
        self.assertEqual(self.source(), "upower")

    def testUPowerTakesTheKeyAfterForgetWithOrWithoutAPendingFlag(self):
        # once with no flag pending and once with a pending reportsItselfSince, each with a kept UPower reading newer than HID++'s reading, so forget hands the key over and keeps the entry both times
        for start, key, pending in ((0, KEY, False), (2000, OTHER, True)):
            self.event(start, 50, key=key)
            self.upower(start + 600, 48, key=key)
            if (pending):
                self.recorder.entries[key].pendingFlags["reportsItselfSince"] = START + start
            self.clock.now = START + start + 700
            self.recorder.forget(key)
            self.assertEqual([row[:3] for row in self.rows()[-2:]], [(start + 700, history.ORIGIN_GAP, None), (start + 700, history.ORIGIN_UPOWER, 48)])
            self.assertEqual(self.source(key), "upower")
            self.assertEqual(self.recorder.entries[key].source, history.SOURCE_UPOWER)

    def testUPowerTakesTheKeyAfterTheCantReadCall(self):
        self.event(0, 50)
        self.upower(600, 48)
        self.clock.now = START + 700
        self.recorder.cantRead(KEY)
        self.at(710)
        self.assertEqual(self.source(), "upower")
        self.assertEqual(self.rows()[-1][:3], (700, history.ORIGIN_UPOWER, 48))

    def testAHealthyHidppOwnerKeepsItsKeyThroughHoursOfQuiet(self):
        self.event(0, 50)
        for hour in range(1, 6):
            self.upower(hour * 3600, 50 - hour)
        self.assertEqual(self.source(), "hidpp")
        self.assertEqual([row[2] for row in self.rows()], [50])
        self.assertEqual(self.kept().reading.percent, 45)

    def testAnOlderKeptReadingDoesntTakeTheKeyAtASleep(self):
        self.event(0, 50)
        # all in one wall clock second, ordered only by the monotonic arrival
        self.clock.now = START + 10
        steady = self.clock.monotonic()
        self.recorder.addReading(KEY, battery(48), history.ORIGIN_UPOWER, source=history.SOURCE_UPOWER, at=START + 10, arrived=steady)
        self.recorder.addReading(KEY, battery(49), history.ORIGIN_EVENT, at=START + 10, arrived=steady + 0.5)
        self.recorder.addMarker(KEY, history.ORIGIN_ASLEEP, at=START + 10, arrived=steady + 0.9)
        self.at(20)
        self.assertEqual(self.source(), "hidpp")
        self.assertEqual(self.kept().reading.percent, 48)

    def testAReadFinishedBeforeALinkDownDoesntWakeHidpp(self):
        self.event(0, 50)
        self.upower(100, 48)
        self.clock.now = START + 200
        finished = self.clock.monotonic() - 5
        self.recorder.addMarker(KEY, history.ORIGIN_ASLEEP, at=START + 200)
        self.recorder.addReading(KEY, battery(49), history.ORIGIN_READ, at=START + 200, arrived=finished)
        self.assertEqual(self.recorder.entries[KEY].source, history.SOURCE_UPOWER)
        self.assertFalse(self.recorder.isAwake(KEY, history.SOURCE_HIDPP))

    def testAUPowerQuietEventClearsItsKeptReading(self):
        self.event(0, 50)
        self.upower(600, 48)
        self.recorder.addMarker(KEY, history.ORIGIN_ASLEEP, source=history.SOURCE_UPOWER, at=START + 650)
        self.assertIsNone(self.kept())
        self.asleep(700)
        self.at(710)
        self.assertEqual(self.source(), "hidpp")

    def testAUPowerForgetOfAKeyItDoesntOwnClearsItsKeptReading(self):
        self.event(0, 50)
        self.upower(600, 48)
        self.recorder.forget(KEY, source=history.SOURCE_UPOWER)
        self.assertNotIn(history.SOURCE_UPOWER, self.recorder.sources[KEY])
        self.asleep(700)
        self.at(710)
        self.assertEqual(self.source(), "hidpp")

    def testAnIdentifyReadingFromBeforeALinkDownIsStale(self):
        self.event(0, 50)
        self.upower(600, 48)
        self.clock.now = START + 700
        linkDown = self.clock.monotonic()
        self.recorder.addMarker(KEY, history.ORIGIN_ASLEEP, at=START + 700, arrived=linkDown)
        self.assertEqual(self.recorder.entries[KEY].source, history.SOURCE_UPOWER)
        # the identify's readAt is before the link down, while it reaches the recorder after it
        self.clock.now = START + 710
        self.recorder.addReading(KEY, battery(49), history.ORIGIN_READ, at=START + 710, arrived=linkDown - 1)
        self.at(720)
        self.assertEqual((self.recorder.entries[KEY].source, self.source()), (history.SOURCE_UPOWER, "upower"))
        self.assertEqual(self.rows()[-1][:3], (700, history.ORIGIN_UPOWER, 48))
        self.assertFalse(self.recorder.isAwake(KEY, history.SOURCE_HIDPP))
        self.assertTrue(self.recorder.isAwake(KEY, history.SOURCE_UPOWER))

    def testARepeatedUPowerRefreshKeepsItsFirstArrival(self):
        self.upower(0, 48)
        self.event(10, 50)
        self.upower(20, 48)
        self.assertEqual(self.kept().arrived, 0)
        self.asleep(30)
        self.at(40)
        self.assertEqual(self.source(), "hidpp")

    def testAnUnchangedUPowerReadingAfterAUPowerWakeTakesTheKeyAtTheNextHidppSleep(self):
        self.event(0, 50)
        self.upower(10, 55)
        self.asleep(20, source=history.SOURCE_UPOWER)
        self.clock.now = START + 30
        self.recorder.addMarker(KEY, history.ORIGIN_WAKE, source=history.SOURCE_UPOWER, at=START + 30)
        self.upower(30, 55)
        self.assertIsNotNone(self.kept())
        self.assertEqual(self.kept().arrived, self.clock.monotonic() - history.WAKE_SET_SECONDS)
        self.asleep(40)
        self.at(50)
        self.assertEqual(self.recorder.entries[KEY].source, history.SOURCE_UPOWER)
        self.assertEqual([row[:3] for row in self.rows()[-2:]], [(40, history.ORIGIN_GAP, None), (40, history.ORIGIN_UPOWER, 55)])
        self.assertEqual(self.source(), "upower")

    def testAHidppWakeMarkerDoesntTakeTheKeyButABatteryEventDoes(self):
        self.upower(0, 50)
        self.marker(100, history.ORIGIN_WAKE)
        self.at(110)
        self.assertEqual(self.recorder.entries[KEY].source, history.SOURCE_UPOWER)
        self.assertNotIn(history.ORIGIN_WAKE, [row[1] for row in self.rows()])
        self.event(200, 49)
        self.assertEqual(self.recorder.entries[KEY].source, history.SOURCE_HIDPP)
        self.assertEqual([row[:3] for row in self.rows()[-2:]], [(200, history.ORIGIN_GAP, None), (200, history.ORIGIN_EVENT, 49)])
        self.assertEqual(self.source(), "hidpp")

    def testTheRegisterFoundGapDoesntHandTheKeyOver(self):
        self.event(0, 50)
        self.upower(600, 48)
        self.marker(700, history.ORIGIN_GAP)
        self.at(710)
        self.assertEqual((self.recorder.entries[KEY].source, self.source()), (history.SOURCE_HIDPP, "hidpp"))
        self.assertNotIn(history.ORIGIN_UPOWER, [row[1] for row in self.rows()])
        self.assertEqual(self.kept().reading.percent, 48)

    def testAMarkerRowDoesntChangeTheSavedSource(self):
        self.upower(0, 50)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)
        self.marker(600, history.ORIGIN_WAKE)
        self.assertEqual(self.rows()[-1][:2], (600, history.ORIGIN_WAKE))
        self.assertEqual(self.source(), "upower")

    def testAHandoverWritesTheOldOwnersHeldRowFirst(self):
        self.event(0, 50)
        self.event(3, 49)
        self.upower(5, 48)
        self.assertEqual([row[2] for row in self.rows()], [50])
        self.recorder.cantRead(KEY)
        self.assertEqual([row[:3] for row in self.rows()], [(0, history.ORIGIN_EVENT, 50), (3, history.ORIGIN_EVENT, 49), (7, history.ORIGIN_GAP, None), (7, history.ORIGIN_UPOWER, 48)])

    def testAHandoverSavesTheOldOwnersUnsavedRowFirst(self):
        self.event(0, 50)
        with self.locked():
            self.event(600, 47)
            self.upower(700, 45)
        self.clock.now = START + 710
        self.recorder.forget(KEY)
        self.assertEqual([row[:3] for row in self.rows()], [(0, history.ORIGIN_EVENT, 50), (600, history.ORIGIN_GAP, None), (600, history.ORIGIN_EVENT, 47), (710, history.ORIGIN_GAP, None), (710, history.ORIGIN_UPOWER, 45)])
        self.assertEqual(self.source(), "upower")

    def testAHandoverDropsTheOldOwnersRowWhenItStillCantBeSaved(self):
        self.event(0, 50)
        with self.locked():
            self.event(600, 47)
            self.upower(700, 45)
            self.clock.now = START + 710
            self.recorder.forget(KEY)
        self.at(710 + history.OPEN_RETRY_SECONDS)
        self.assertEqual([row[:3] for row in self.rows()], [(0, history.ORIGIN_EVENT, 50), (710, history.ORIGIN_GAP, None), (710, history.ORIGIN_UPOWER, 45)])
        self.assertEqual(self.source(), "upower")
        self.assertIn("Mouse " + KEY + " lost a row the history didn't take when it moved to upower", self.errors.getvalue())

    def testAHandoverThatSavesTheOldOwnersRowSaysNothingWasLost(self):
        self.event(0, 50)
        with self.locked():
            self.event(600, 47)
            self.upower(700, 45)
        self.clock.now = START + 710
        self.recorder.forget(KEY)
        self.assertIn((600, history.ORIGIN_EVENT, 47), [row[:3] for row in self.rows()])
        self.assertEqual(self.source(), "upower")
        self.assertNotIn("lost a row", self.errors.getvalue())

    def testAnAsleepMarkerSavesTheUnsavedReadingFirst(self):
        self.event(0, 50)
        self.failQuery(sqlite3.OperationalError("full"), "insert into readings")
        self.event(600, 47)
        self.upower(700, 45)
        self.asleep(710)
        self.at(1400)
        self.assertEqual([row[:3] for row in self.rows()], [(0, history.ORIGIN_EVENT, 50), (600, history.ORIGIN_GAP, None), (600, history.ORIGIN_EVENT, 47), (710, history.ORIGIN_ASLEEP, None), (710, history.ORIGIN_GAP, None), (710, history.ORIGIN_UPOWER, 45)])

    def testAGapMarkerBeforeForgetSavesTheUnsavedReadingFirst(self):
        # the order receivers.py and service.py use when a mouse goes away
        self.event(0, 50)
        with self.locked():
            self.event(600, 47)
            self.upower(605, 45)
        self.marker(610, history.ORIGIN_GAP)
        self.recorder.forget(KEY)
        self.assertEqual([row[:3] for row in self.rows()], [(0, history.ORIGIN_EVENT, 50), (600, history.ORIGIN_GAP, None), (600, history.ORIGIN_EVENT, 47), (610, history.ORIGIN_GAP, None), (610, history.ORIGIN_GAP, None), (610, history.ORIGIN_UPOWER, 45)])

    def testAFailedAsleepMarkerNeverSavesTheSavedReadingAgain(self):
        self.event(0, 50)
        self.failQuery(sqlite3.OperationalError("full"), "insert into readings")
        self.asleep(600)
        self.at(7200)
        self.assertEqual([row[:3] for row in self.rows()], [(0, history.ORIGIN_EVENT, 50), (600, history.ORIGIN_GAP, None), (600, history.ORIGIN_ASLEEP, None)])
        self.assertEqual(self.sessions()[0][6], 1)

    def testAFailedGapBeforeForgetNeverSavesTheSavedReadingAgain(self):
        self.event(0, 50)
        self.failQuery(sqlite3.OperationalError("full"), "insert into readings")
        self.marker(600, history.ORIGIN_GAP)
        self.recorder.forget(KEY)
        self.assertEqual(len(self.failedQueries), 1)
        self.assertEqual([row[:3] for row in self.rows()], [(0, history.ORIGIN_EVENT, 50)])
        self.at(7200)
        self.assertEqual([row[:3] for row in self.rows()], [(0, history.ORIGIN_EVENT, 50), (600, history.ORIGIN_GAP, None)])
        self.assertEqual(self.sessions()[0][6], 1)
        self.assertIsNone(self.recorder.levels(KEY, "day")["slots"][-1][1])

    def testAReadingStillUnsavedAtAHandoverSaysItWasLost(self):
        self.event(0, 50)
        with self.locked():
            self.event(600, 47)
            self.upower(700, 45)
            self.marker(710, history.ORIGIN_GAP)
            entry = self.recorder.entries[KEY]
            self.assertEqual([row.origin for row in entry.unsavedRows], [history.ORIGIN_EVENT, history.ORIGIN_GAP])
            self.recorder.forget(KEY)
        self.assertIn("Mouse " + KEY + " lost 2 rows the history didn't take when it moved to upower", self.errors.getvalue())

    def testAWakeStillUnsavedAtAHandoverSaysItWasLost(self):
        self.event(0, 50)
        with self.locked():
            self.marker(610, history.ORIGIN_WAKE)
            self.upower(650, 45)
            self.recorder.cantRead(KEY)
        self.at(1300)
        self.assertEqual([row[1] for row in self.rows()], [history.ORIGIN_EVENT, history.ORIGIN_GAP, history.ORIGIN_UPOWER])
        self.assertIn("Mouse " + KEY + " lost a row the history didn't take when it moved to upower", self.errors.getvalue())

    def reopenWithTheLevelCarried(self, kept=False):
        self.event(0, 50)
        if (kept):
            self.upower(70, 45)
        self.recorder.store.markCorrupt(history.CorruptHistory("test"))
        self.clock.now += history.OPEN_RETRY_SECONDS
        self.assertTrue(self.recorder.available())
        self.assertIsNotNone(self.recorder.entries[KEY].carried)

    def testAGapAfterAReopenNeverSavesTheCarriedLevel(self):
        self.reopenWithTheLevelCarried()
        self.marker(700, history.ORIGIN_GAP)
        self.at(700 + 2 * history.OPEN_RETRY_SECONDS)
        self.assertEqual([row[:3] for row in self.rows() if row[1] in history.READING_ORIGINS], [(0, history.ORIGIN_EVENT, 50)])
        self.assertEqual(self.sessions()[0][6], 1)

    def testASleepAfterAReopenNeverSavesTheCarriedLevel(self):
        self.reopenWithTheLevelCarried()
        self.asleep(700)
        self.at(700 + 2 * history.OPEN_RETRY_SECONDS)
        self.assertEqual([row[:3] for row in self.rows() if row[1] in history.READING_ORIGINS], [(0, history.ORIGIN_EVENT, 50)])
        self.assertEqual(self.rows()[-1][:2], (700, history.ORIGIN_ASLEEP))
        self.assertEqual(self.sessions()[0][6], 1)

    def testAHandoverAfterAReopenNeverSavesTheCarriedLevelOrCountsItLost(self):
        self.reopenWithTheLevelCarried(kept=True)
        self.recorder.cantRead(KEY)
        self.at(700 + 2 * history.OPEN_RETRY_SECONDS)
        self.assertEqual([row[:3] for row in self.rows() if row[1] in history.READING_ORIGINS], [(0, history.ORIGIN_EVENT, 50), (72 + history.OPEN_RETRY_SECONDS, history.ORIGIN_UPOWER, 45)])
        self.assertEqual(self.source(), "upower")
        self.assertEqual(self.sessions()[0][6], 1)
        self.assertNotIn("lost a row", self.errors.getvalue())

    def testAReopenInsideAHandoverNeverSavesTheCarriedLevel(self):
        self.event(0, 50)
        self.upower(70, 45)
        self.recorder.store.markCorrupt(history.CorruptHistory("test"))
        self.recorder.setWakeSupport(KEY, True)
        self.clock.now += history.OPEN_RETRY_SECONDS + 1
        self.recorder.cantRead(KEY)
        self.assertEqual([row[:3] for row in self.rows() if row[1] in history.READING_ORIGINS], [(0, history.ORIGIN_EVENT, 50), (673, history.ORIGIN_UPOWER, 45)])
        self.assertEqual(self.sessions()[0][6], 1)
        self.assertNotIn("lost a row", self.errors.getvalue())

    def testAGapTheHistoryCouldntTakeGoesInAfterItsReadingAtAHandover(self):
        self.event(0, 50)
        with self.locked():
            self.event(600, 47)
            self.upower(700, 45)
            self.marker(710, history.ORIGIN_GAP)
        self.recorder.forget(KEY)
        self.assertEqual([row[2] for row in self.rows()], [50, None, 47, None, None, 45])
        self.assertEqual([row[1] for row in self.rows()], [history.ORIGIN_EVENT, history.ORIGIN_GAP, history.ORIGIN_EVENT, history.ORIGIN_GAP, history.ORIGIN_GAP, history.ORIGIN_UPOWER])
        self.assertNotIn("lost a row", self.errors.getvalue())

    def testAMarkerSavesTheNewOwnersUnsavedReadingAndItsSource(self):
        self.upower(0, 50)
        self.failQuery(sqlite3.OperationalError("full"), "update mice set source")
        self.event(600, 48)
        self.assertEqual(len(self.failedQueries), 1)
        self.assertEqual(self.source(), "upower")
        self.marker(700, history.ORIGIN_GAP)
        self.recorder.forget(KEY)
        self.at(1400)
        self.assertEqual([row[:3] for row in self.rows()], [(0, history.ORIGIN_UPOWER, 50), (600, history.ORIGIN_GAP, None), (600, history.ORIGIN_EVENT, 48), (700, history.ORIGIN_GAP, None)])
        self.assertEqual(self.source(), "hidpp")

    def testTheFirstRowAfterAHandoverIsWrittenEvenAtTheSameLevel(self):
        self.upower(0, 50)
        self.event(600, 50)
        self.assertEqual([row[:3] for row in self.rows()], [(0, history.ORIGIN_UPOWER, 50), (600, history.ORIGIN_GAP, None), (600, history.ORIGIN_EVENT, 50)])

    def testAHandoverInsideForgetKeepsTheEntry(self):
        self.event(0, 50)
        self.upower(600, 48)
        self.clock.now = START + 700
        self.recorder.forget(KEY)
        self.assertIn(KEY, self.recorder.entries)
        self.assertEqual(self.recorder.entries[KEY].source, history.SOURCE_UPOWER)
        self.upower(1300, 47)
        self.assertEqual([row[2] for row in self.rows() if row[1] == history.ORIGIN_UPOWER], [48, 47])

    def testAHandoverInsideForgetDropsTheForgettingSourcesPart(self):
        self.event(0, 50)
        self.upower(600, 48)
        self.clock.now = START + 700
        self.recorder.forget(KEY)
        self.assertEqual(list(self.recorder.sources[KEY]), [history.SOURCE_UPOWER])
        self.assertEqual(self.recorder.entries[KEY].source, history.SOURCE_UPOWER)

    def testRuleFiveComparesWithTheOwnersTimesFromBeforeForget(self):
        # a kept reading older than HID++'s newest reading, so a forget that dropped HID++'s times first would hand it over
        self.event(0, 50)
        self.upower(10, 48)
        self.event(20, 49)
        self.recorder.forget(KEY)
        self.at(20)
        self.assertEqual([row[2] for row in self.rows() if row[1] == history.ORIGIN_UPOWER], [])
        self.assertNotIn(KEY, self.recorder.entries)
        self.assertEqual(list(self.recorder.sources[KEY]), [history.SOURCE_UPOWER])

    def testASecondMouseIsUntouchedByAHandover(self):
        self.event(0, 50, key=OTHER)
        self.event(0, 60)
        self.upower(600, 58)
        self.asleep(700)
        self.at(710)
        self.assertEqual((self.source(), self.source(OTHER)), ("upower", "hidpp"))
        self.assertEqual(self.recorder.entries[OTHER].source, history.SOURCE_HIDPP)

    def testTheCantReadCallForAKeyNobodyHasLeavesNoState(self):
        self.assertTrue(self.recorder.available())
        self.recorder.cantRead(KEY)
        self.assertEqual((self.recorder.sources, self.recorder.entries), ({}, {}))

    def testAPathKeyNeverEntersTheMap(self):
        self.assertTrue(self.recorder.available())
        self.recorder.addReading("/org/freedesktop/UPower/devices/mouse_0", battery(70), history.ORIGIN_UPOWER, source=history.SOURCE_UPOWER, pathKey=True, at=START)
        self.at(10)
        self.recorder.cantRead("/dev/hidraw4#1", pathKey=True)
        self.recorder.forget("/org/freedesktop/UPower/devices/mouse_0", source=history.SOURCE_UPOWER)
        self.assertEqual(self.recorder.sources, {})
        with self.db() as db:
            self.assertEqual(db.execute("select count(*) from mice").fetchone()[0], 0)


class OwnerFlagTests(RecorderCase):
    def flags(self, key=KEY):
        with self.db() as db:
            return db.execute("select source, wakeSupport from mice where key = ?", (key,)).fetchone()

    def testUPowerClaimingAHidppKeySavesItsOwnFlag(self):
        self.recorder.setWakeSupport(KEY, True)
        self.event(0, 50)
        self.recorder.forget(KEY)
        self.upower(600, 48)
        self.upower(1200, 47)
        self.assertEqual(self.flags(), ("upower", 0))
        self.assertFalse(self.recorder.entries[KEY].track.wakeSupport)

    def testHidppClaimingAUPowerKeyWithAnUnansweredLookupSavesNoUPowerFlag(self):
        self.recorder.setWakeSupport(KEY, True, source=history.SOURCE_UPOWER)
        self.upower(0, 50)
        self.recorder.forget(KEY, source=history.SOURCE_UPOWER)
        self.recorder.setWakeSupport(KEY, None)
        self.event(600, 49)
        self.assertEqual(self.flags(), ("hidpp", 0))
        self.assertTrue(self.recorder.entries[KEY].track.wakesUnseen)

    def testAnUnansweredLookupAfterAHidppFlagOnAUPowerKeySavesNoFlag(self):
        # the newest call didn't answer and HID++ has no saved flag to keep, so the earlier true isn't saved
        self.upower(0, 50)
        self.recorder.forget(KEY, source=history.SOURCE_UPOWER)
        self.recorder.setWakeSupport(KEY, True)
        self.recorder.setWakeSupport(KEY, None)
        self.event(600, 49)
        self.assertEqual(self.flags(), ("hidpp", 0))
        self.assertTrue(self.recorder.entries[KEY].track.wakesUnseen)

    def testAHidppOwnerThatRegainsItsSavedKeySavesTheFlagItLearnedMeanwhile(self):
        self.seed("hidpp")
        self.asleep(0, history.SOURCE_UPOWER)
        self.recorder.setWakeSupport(KEY, True)
        self.event(10, 48)
        self.assertEqual(self.flags(), ("hidpp", 1))

    def testAHandoverSavesTheOldOwnersPendingFlagFirst(self):
        self.upower(0, 50)
        with self.locked():
            self.recorder.setWakeSupport(KEY, True, source=history.SOURCE_UPOWER)
        self.failQuery(sqlite3.OperationalError("full"), "update mice set source")
        self.event(600, 48)
        self.assertEqual(self.flags(), ("upower", 1))

    def testAHidppFlagOnAUPowerKeyWaitsForAHidppReading(self):
        self.upower(0, 50)
        self.recorder.setWakeSupport(KEY, True)
        self.assertEqual(self.flags(), ("upower", 0))
        self.marker(100, history.ORIGIN_WAKE)
        self.assertEqual(self.flags(), ("upower", 0))
        self.event(200, 49)
        self.assertEqual(self.flags(), ("hidpp", 1))

    def testAHidppOwnersFlagOnAUPowerKeyIsntSavedByALoadSaveFlagsOrAMarker(self):
        self.upower(0, 50)
        self.recorder.forget(KEY, source=history.SOURCE_UPOWER)
        # the claim loads the entry, so load's own flag write runs first
        self.recorder.setWakeSupport(KEY, True)
        self.assertEqual(self.flags(), ("upower", 0))
        entry = self.recorder.entries[KEY]
        self.assertTrue(entry.loaded)
        self.recorder.setWakeSupport(KEY, True)
        self.assertEqual(self.flags(), ("upower", 0))
        with self.locked():
            self.recorder.setWakeSupport(KEY, True)
        self.assertEqual(entry.pendingFlags, {"wakeSupport": True})
        self.marker(100, history.ORIGIN_WAKE)
        self.assertEqual(self.rows()[-1][:2], (100, history.ORIGIN_WAKE))
        self.assertEqual(self.flags(), ("upower", 0))
        self.assertEqual(entry.pendingFlags, {})
        self.assertFalse(self.recorder.waitsToSave(entry))
        self.event(200, 49)
        self.assertEqual(self.flags(), ("hidpp", 1))

    def testAUPowerForgetKeepsHidppsFlagCall(self):
        self.recorder.setWakeSupport(KEY, True)
        self.upower(0, 50)
        # UPower's own flag is saved under it, so HID++'s true can only come from the call it made
        self.recorder.setWakeSupport(KEY, False, source=history.SOURCE_UPOWER)
        self.assertEqual(self.flags(), ("upower", 0))
        self.recorder.forget(KEY, source=history.SOURCE_UPOWER)
        self.event(600, 49)
        self.assertEqual(self.flags(), ("hidpp", 1))

    def testAReloadBeforeTheFirstSavedRowKeepsTheOwnersFlag(self):
        self.event(0, 50)
        self.recorder.forget(KEY)
        self.recorder.setWakeSupport(KEY, True, source=history.SOURCE_UPOWER)
        self.assertEqual(self.flags(), ("hidpp", 0))
        entry = self.recorder.entries[KEY]
        self.recorder.unload(entry)
        self.assertTrue(self.recorder.ensureLoaded(entry))
        self.assertTrue(entry.track.wakeSupport)
        self.assertEqual(self.flags(), ("hidpp", 0))
        self.upower(600, 48)
        self.assertEqual(self.flags(), ("upower", 1))

    def testTheOldOwnersPendingFlagsAreSortedAtAHandover(self):
        self.recorder.setWakeSupport(KEY, True)
        self.event(0, 50)
        self.upower(600, 48)
        entry = self.recorder.entries[KEY]
        with self.locked():
            entry.pendingFlags = {"reportsItselfSince": START + 300, "wakeSupport": True}
            self.asleep(700)
            self.assertEqual(entry.source, history.SOURCE_UPOWER)
            self.assertEqual(entry.pendingFlags, {"reportsItselfSince": START + 300})
        self.at(700 + history.OPEN_RETRY_SECONDS)
        self.assertEqual(self.flags(), ("upower", 0))
        self.assertEqual(self.rows()[-1][1:3], (history.ORIGIN_UPOWER, 48))
        with self.db() as db:
            self.assertEqual(db.execute("select reportsItselfSince from mice where key = ?", (KEY,)).fetchone()[0], START + 300)

    def testASpentBudgetAtAHandoverLeavesTheSavedSource(self):
        self.event(0, 50)
        self.upower(600, 48)
        entry = self.recorder.entries[KEY]
        self.clock.now = START + 700
        entry.budget = 0
        entry.budgetAt = self.clock.monotonic()
        self.recorder.cantRead(KEY)
        self.assertEqual(entry.source, history.SOURCE_UPOWER)
        self.assertEqual(self.flags()[0], "hidpp")
        self.assertNotIn(history.ORIGIN_UPOWER, [row[1] for row in self.rows()])
        self.upower(1300, 47)
        self.assertEqual(self.flags()[0], "upower")
        self.assertEqual(self.rows()[-2:], [(1300, history.ORIGIN_GAP, None, None, None), (1300, history.ORIGIN_UPOWER, 47, 0, None)])

    def testALockedDatabaseDuringAHandoverLeavesTheSavedSource(self):
        self.event(0, 50)
        self.upower(600, 48)
        with self.locked():
            self.asleep(700)
            self.at(710)
        self.assertEqual(self.flags()[0], "hidpp")
        self.upower(1300, 47)
        self.at(1400)
        self.assertEqual(self.flags()[0], "upower")

    def testTheSummaryShowsTheOwnersFlagOnlyWhileItsTheSavedSource(self):
        self.recorder.setWakeSupport(KEY, True)
        self.event(0, 50)
        self.recorder.forget(KEY)
        self.recorder.setWakeSupport(KEY, False, source=history.SOURCE_UPOWER)
        self.recorder.entries[KEY].track.reportsItselfSince = START
        summary = self.recorder.summary(KEY)
        self.assertEqual((summary["source"], summary["wakeSupport"], summary["reportsItself"]), ("hidpp", True, False))
        self.upower(600, 48)
        summary = self.recorder.summary(KEY)
        self.assertEqual((summary["source"], summary["wakeSupport"], summary["reportsItself"]), ("upower", False, True))
        # the other way, a lookup HID++ hasn't answered doesn't hide wakes on a row that still names UPower
        self.upower(0, 50, key=OTHER)
        self.recorder.forget(OTHER, source=history.SOURCE_UPOWER)
        self.recorder.setWakeSupport(OTHER, None)
        summary = self.recorder.summary(OTHER)
        self.assertEqual((summary["source"], summary["wakesVisible"]), ("upower", True))
        self.event(1200, 49, key=OTHER)
        summary = self.recorder.summary(OTHER)
        self.assertEqual((summary["source"], summary["wakesVisible"]), ("hidpp", False))

    def testTheSourceChangeLineShowsAKeysControlCharactersAsEscapes(self):
        key = "dev\nforged\x1b[2j\u2028x\\n"
        self.event(0, 50, key=key)
        self.upower(600, 48, key=key)
        self.assertEqual(self.errors.getvalue(), "")
        self.asleep(700, key=key)
        self.at(710)
        shown = "dev\\nforged\\x1b[2j\\u2028x\\\\n"
        self.assertEqual(self.errors.getvalue(), "Mouse " + shown + "'s history now comes from upower instead of hidpp\n")
        self.event(800, 49, key=key)
        self.assertEqual(self.errors.getvalue().splitlines()[1:], ["Mouse " + shown + "'s history now comes from hidpp instead of upower"])
        # a switch the same way as an earlier one in this run still gets its own line
        self.upower(900, 47, key=key)
        self.asleep(1000, key=key)
        self.at(1010)
        self.assertEqual(self.errors.getvalue().splitlines(), ["Mouse " + shown + "'s history now comes from " + new + " instead of " + old for new, old in (("upower", "hidpp"), ("hidpp", "upower"), ("upower", "hidpp"))])


class StartupWaitTests(RecorderCase):
    def setUp(self):
        super().setUp()
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime, startupWait=60)

    def uPowerRows(self, key=KEY):
        with self.db() as db:
            return db.execute("select readings.at - ?, readings.percent from readings join mice on mice.id = readings.mouseId where mice.key = ? and readings.origin = ? order by readings.at, readings.seq", (START, key, history.ORIGIN_UPOWER)).fetchall()

    def source(self, key=KEY):
        with self.db() as db:
            return db.execute("select source from mice where key = ?", (key,)).fetchone()[0]

    def kept(self, key=KEY):
        state = self.recorder.sources.get(key, {}).get(history.SOURCE_UPOWER)
        return None if state is None else state.kept

    def testAUPowerReadingForASavedHidppKeyWaitsAndThenIsWritten(self):
        self.seed("hidpp")
        self.upower(0, 48)
        self.at(30)
        self.assertEqual(self.uPowerRows(), [])
        self.at(61)
        self.assertEqual(self.uPowerRows(), [(61, 48)])

    def testAKeyWithNoRowWaitsToo(self):
        self.assertTrue(self.recorder.available())
        self.upower(0, 48)
        self.at(30)
        with self.db() as db:
            self.assertEqual(db.execute("select count(*) from mice").fetchone()[0], 0)
        self.assertIsNone(self.recorder.entries[KEY].source)
        self.at(61)
        self.assertEqual((self.uPowerRows(), self.source()), ([(61, 48)], "upower"))

    def testAUPowerOwnerThatRegainsItsKeyAtTheWaitsEndSavesTheFlagItLearnedMeanwhile(self):
        self.seed("upower")
        self.recorder.setWakeSupport(KEY, False)
        self.recorder.setWakeSupport(KEY, True, source=history.SOURCE_UPOWER)
        self.upower(10, 48)
        self.at(61)
        with self.db() as db:
            self.assertEqual(db.execute("select source, wakeSupport from mice").fetchone(), ("upower", 1))

    def testAHidppReadingInTheWaitDropsTheKeptReading(self):
        self.seed("hidpp")
        self.upower(0, 48)
        self.event(5, 50)
        self.assertIsNone(self.kept())
        self.at(61)
        self.assertEqual(self.uPowerRows(), [])
        self.assertEqual((self.recorder.entries[KEY].source, self.source()), (history.SOURCE_HIDPP, "hidpp"))

    def testAHidppFlagCallOrGapLeavesTheKeptReading(self):
        # the flag call and the gap each claim the key for HID++ with no reading, so HID++ is idle at the end of the wait
        for key in (KEY, OTHER):
            self.seed("hidpp", key)
            self.upower(0, 48, key=key)
        self.clock.now = START + 10
        self.recorder.setWakeSupport(KEY, True)
        self.recorder.addMarker(OTHER, history.ORIGIN_GAP, at=START + 10)
        self.at(30)
        for key in (KEY, OTHER):
            self.assertEqual(self.recorder.entries[key].source, history.SOURCE_HIDPP)
            self.assertEqual(self.kept(key).reading.percent, 48)
            self.assertEqual(self.uPowerRows(key), [])
        self.at(61)
        for key in (KEY, OTHER):
            self.assertEqual((self.uPowerRows(key), self.source(key)), ([(61, 48)], "upower"))

    def testAnIdleHidppKeyIsntHandedOverBeforeTheEnd(self):
        self.seed("hidpp")
        self.event(0, 50)
        self.asleep(10)
        self.upower(20, 48)
        self.at(40)
        self.assertEqual(self.uPowerRows(), [])
        self.assertEqual(self.recorder.entries[KEY].source, history.SOURCE_HIDPP)
        self.at(61)
        self.assertEqual([row[:3] for row in self.rows()[-2:]], [(61, history.ORIGIN_GAP, None), (61, history.ORIGIN_UPOWER, 48)])
        self.assertEqual(self.source(), "upower")

    def testAKeptReadingOlderThanAnIdleOwnersReadingStaysKeptAtTheEnd(self):
        self.seed("hidpp")
        self.clock.now = START
        self.recorder.setWakeSupport(KEY, True)
        self.upower(5, 48)
        self.event(10, 50)
        self.asleep(20)
        self.at(61)
        self.assertEqual(self.uPowerRows(), [])
        self.assertEqual((self.recorder.entries[KEY].source, self.kept().reading.percent), (history.SOURCE_HIDPP, 48))

    def testTheWaitSettlesThroughAnEventThatLandsFirst(self):
        self.seed("hidpp")
        self.upower(0, 48)
        self.at(30)
        # no timer run after the end, so the next reading has to settle the kept one before it's handled
        self.clock.now = START + 61
        self.recorder.addReading(KEY, battery(47), history.ORIGIN_UPOWER, source=history.SOURCE_UPOWER, at=START + 61)
        self.assertEqual(self.uPowerRows(), [(61, 48)])
        self.at(80)
        self.assertEqual(self.uPowerRows(), [(61, 48), (61, 47)])

    def testAKeptReadingInTheWaitSetsTheTimerForItsEnd(self):
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, monotonic=self.clock.monotonic, boottime=self.clock.boottime, startupWait=60)
        self.clock.now = START + 20
        self.recorder.addReading(KEY, battery(48), history.ORIGIN_UPOWER, source=history.SOURCE_UPOWER, at=START + 20)
        self.assertTrue(self.recorder.timer.isActive())
        self.assertAlmostEqual(self.recorder.timer.interval(), 40 * 1000, delta=5)

    def testAUPowerAsleepMarkerInTheWaitClearsTheReading(self):
        self.seed("hidpp")
        self.upower(0, 48)
        self.asleep(10, source=history.SOURCE_UPOWER)
        self.assertIsNone(self.kept())
        self.at(61)
        self.assertEqual(self.uPowerRows(), [])
        self.assertIsNone(self.recorder.entries[KEY].source)

    def wakeUPower(self, seconds):
        self.clock.now = START + seconds
        self.recorder.addMarker(KEY, history.ORIGIN_WAKE, source=history.SOURCE_UPOWER, at=START + seconds)
        self.recorder.setWakeSupport(KEY, True, source=history.SOURCE_UPOWER)

    def testAnUnchangedUPowerReadingAfterAWakeIsWrittenAtTheWaitsEnd(self):
        self.seed("hidpp")
        self.upower(0, 48)
        self.asleep(10, source=history.SOURCE_UPOWER)
        self.wakeUPower(29)
        self.upower(30, 48)
        self.at(61)
        self.assertEqual((self.uPowerRows(), self.source()), ([(61, 48)], "upower"))

    def testAnUnchangedUPowerReadingAfterAWakeClaimsAKeyWithNoRow(self):
        self.upower(0, 60)
        self.asleep(10, source=history.SOURCE_UPOWER)
        self.wakeUPower(20)
        self.upower(21, 60)
        self.at(61)
        self.assertEqual(self.recorder.entries[KEY].source, history.SOURCE_UPOWER)
        self.assertEqual((self.uPowerRows(), self.source()), ([(61, 60)], "upower"))

    def testAKeySavedAsUPowerIsWrittenStraightAway(self):
        self.seed("upower")
        self.upower(0, 48)
        self.at(10)
        self.assertEqual(self.uPowerRows(), [(0, 48)])

    def testOnceSettledTheTimerGetsNoDueTimeForTheWait(self):
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, monotonic=self.clock.monotonic, boottime=self.clock.boottime, startupWait=60)
        self.upower(0, 48)
        # an awake HID++ owner keeps the other key's reading kept after the wait settles
        self.event(0, 60, key=OTHER)
        self.upower(5, 58, key=OTHER)
        self.at(61)
        self.assertEqual(self.kept(OTHER).reading.percent, 58)
        self.recorder.schedule()
        self.assertGreater(self.recorder.timer.remainingTime(), 1000)

    def testALookupThatCantAnswerCountsAsHidpp(self):
        # the key is saved as UPower's, so a lookup that answered would let UPower claim it at once
        self.seed("upower")
        self.seed("upower", OTHER)
        self.failQuery(sqlite3.OperationalError("disk I/O error"), "select source from mice")
        self.upower(0, 48)
        self.assertEqual((self.recorder.entries[KEY].source, self.kept().reading.percent), (None, 48))
        with self.failOpening():
            self.upower(10, 58, key=OTHER)
        self.assertEqual((self.recorder.entries[OTHER].source, self.kept(OTHER).reading.percent), (None, 58))
        self.assertEqual((self.uPowerRows(), self.uPowerRows(OTHER)), ([], []))

    def testAHidppForgetInTheWaitKeepsUPowersReadingForTheEnd(self):
        self.seed("hidpp")
        self.event(0, 50)
        self.upower(10, 48)
        self.clock.now = START + 20
        self.recorder.forget(KEY)
        self.assertNotIn(KEY, self.recorder.entries)
        self.assertEqual(self.kept().reading.percent, 48)
        self.at(40)
        self.assertEqual(self.uPowerRows(), [])
        self.at(61)
        self.assertEqual([row[:3] for row in self.rows()[-2:]], [(61, history.ORIGIN_GAP, None), (61, history.ORIGIN_UPOWER, 48)])
        self.assertEqual((self.recorder.entries[KEY].source, self.source()), (history.SOURCE_UPOWER, "upower"))

    def testAStaleIdentifyReadingInTheWaitLeavesUPowersNewerReading(self):
        self.seed("hidpp")
        self.upower(0, 48)
        self.clock.now = START + 20
        linkDown = self.clock.monotonic()
        self.recorder.cantRead(KEY, arrived=linkDown)
        # the identify's readAt is after UPower's reading and before the can't read call, while it reaches the recorder after both
        self.clock.now = START + 30
        self.recorder.addReading(KEY, battery(50), history.ORIGIN_READ, at=START + 30, arrived=linkDown - 5)
        self.assertIsNone(self.recorder.entries[KEY].source)
        self.assertEqual(self.kept().reading.percent, 48)
        self.at(61)
        self.assertEqual((self.uPowerRows(), self.source()), ([(61, 48)], "upower"))
        self.assertNotIn(history.ORIGIN_READ, [row[1] for row in self.rows()])

    def testAHidppClaimInTheWaitThenUPowerAtTheEndUsesUPowersFlag(self):
        self.seed("upower")
        self.recorder.setWakeSupport(KEY, True)
        self.upower(10, 48)
        self.at(61)
        self.upower(700, 47)
        self.upower(1300, 46)
        with self.db() as db:
            self.assertEqual(db.execute("select source, wakeSupport from mice").fetchone(), ("upower", 0))
        self.assertEqual(self.uPowerRows(), [(61, 48), (700, 47), (1300, 46)])
        self.assertFalse(self.recorder.entries[KEY].track.wakeSupport)

    def testAStopInTheWaitWritesNothingKept(self):
        self.seed("hidpp")
        self.upower(0, 48)
        self.recorder.clearUPower()
        self.recorder.forget(KEY)
        # a kept reading still there would be settled here
        self.at(61)
        self.recorder.stop()
        self.assertEqual(self.uPowerRows(), [])

    def testAStopAfterTheWaitWritesNothingKept(self):
        self.seed("hidpp")
        self.event(0, 50)
        self.at(61)
        self.assertTrue(self.recorder.waitSettled)
        self.upower(100, 48)
        self.assertEqual(self.kept().reading.percent, 48)
        self.recorder.clearUPower()
        self.recorder.forget(KEY)
        self.recorder.stop()
        self.assertEqual(self.uPowerRows(), [])
        self.assertEqual(self.source(), "hidpp")

    def testAWallClockStepDoesntReorderAKeptReading(self):
        self.seed("hidpp")
        self.event(0, 50)
        self.upower(10, 48)
        self.asleep(20)
        # the step moves HID++'s rows from this run, while the kept reading is ordered on the monotonic clock and dated when it's settled
        self.clock.jump(1000)
        self.clock.now = START + 1061
        self.recorder.tick()
        self.assertEqual(self.clock.monotonic(), 61)
        self.assertEqual([row[:3] for row in self.rows()], [(1000, history.ORIGIN_GAP, None), (1000, history.ORIGIN_EVENT, 50), (1020, history.ORIGIN_ASLEEP, None), (1061, history.ORIGIN_GAP, None), (1061, history.ORIGIN_UPOWER, 48)])


class ClockStepTests(RecorderCase):
    def testAHeldRowIsWrittenOnTimeAfterTheWallClockStepsBack(self):
        self.event(0, 50)
        self.clock.now = START + 3
        self.recorder.addReading(KEY, battery(49), history.ORIGIN_EVENT)
        self.at(5)
        self.assertIsNotNone(self.recorder.entries[KEY].held)
        self.clock.now = START - 2 * 60 * 60
        self.clock.now += history.HOLD_SECONDS
        self.recorder.tick()
        self.assertEqual([row[2] for row in self.rows()], [50, 49])

    def testAReadingWaitingWhenTheWallClockStepsBackIsWrittenOnTime(self):
        self.assertTrue(self.recorder.available())
        self.clock.now = START + 2 * 60 * 60
        self.recorder.addReading(KEY, battery(60), history.ORIGIN_EVENT)
        self.clock.now = START
        self.recorder.addReading(KEY, battery(59), history.ORIGIN_EVENT)
        self.clock.now += history.WAKE_SET_SECONDS + 1
        self.recorder.tick()
        self.assertEqual((len(self.rows()), self.recorder.entries[KEY].pending), (1, []))

    def testAnOpenRetryWaitsOnlyItsGapAfterTheWallClockStepsBack(self):
        def failing(*args, **kwargs):
            raise sqlite3.OperationalError("disk I/O error")
        self.clock.now = START + 2 * 60 * 60
        with mock.patch.object(sqlite3, "connect", failing):
            self.assertFalse(self.recorder.available())
        self.clock.now = START
        self.assertFalse(self.recorder.available())
        self.clock.now += history.OPEN_RETRY_SECONDS
        self.assertTrue(self.recorder.available())

    def testAWallClockJumpForwardDoesntLengthenADrop(self):
        self.recorder.setWakeSupport(KEY, True)
        self.event(0, 80)
        self.event(1800, 79)
        self.clock.jump(60 * 60)
        self.event(7200, 78)
        self.event(9000, 77)
        self.assertEqual([(s[2], s[3], s[4], s[6]) for s in self.steps()], [(30.0, 80, 79, 0), (30.0, 79, 78, 1), (30.0, 78, 77, 1)])

    def testAWallClockJumpForwardKeepsAChargesFirstTwoMinutesOut(self):
        self.recorder.setWakeSupport(KEY, True)
        self.event(0, 68)
        self.event(600, 68, charging=1, power=1)
        self.event(612, 69, charging=1, power=1)
        self.clock.jump(60 * 60)
        for seconds, percent in ((4224, 70), (4236, 71), (4360, 72), (4400, 73)):
            self.event(seconds, percent, charging=1, power=1)
        rises = [(row[3], row[6]) for row in self.steps() if row[0] == history.CHARGE]
        self.assertEqual(rises, [(68, 0), (69, 0), (70, 0), (71, 0), (72, 1)])

    def testAWallClockJumpBackDoesntMoveADischargesStart(self):
        self.event(0, 80)
        self.event(1800, 79)
        # the wall clock lands 30 s after the discharge started, while half an hour has really gone by
        self.clock.jump(-1800)
        self.event(30, 78)
        self.assertEqual(self.sessions()[0][3], 80)

    def testAWallClockJumpBackBeforeADischargesStartDoesntMoveItWithoutABootClock(self):
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        self.event(0, 80)
        self.event(1800, 79)
        self.clock.jump(-2 * 60 * 60)
        self.event(-3600, 78)
        self.assertEqual(self.sessions()[0][3], 80)

    def testASuspendInsideAStepCountsTowardItsLength(self):
        self.recorder.setWakeSupport(KEY, True)
        self.event(0, 80)
        self.event(1800, 79)
        # the monotonic clock stops for the hour the laptop sleeps, while the boot clock counts it
        self.clock.suspend(60 * 60)
        self.event(7200, 78)
        self.assertEqual(self.steps()[-1][2:5], (90.0, 79, 78))


class ClockFrameTests(RecorderCase):
    def restart(self):
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)

    def kill(self):
        # a power loss or a SIGKILL ends the run with no stop, while every commit that returned is on the disk
        self.recorder.store.closeQuietly()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)

    def testARestartAfterTheClockStepsBackKeepsTheChargesNewerReadings(self):
        # the charge's first reading was saved while the clock was two hours ahead
        self.event(7200, 50, charging=1, power=1)
        self.clock.jump(-7200)
        self.event(600, 51, charging=1, power=2)
        self.event(1200, 52, charging=1, power=2)
        self.restart()
        self.event(1800, 52, charging=0, power=None)
        self.assertEqual(self.sessions()[0][:6], (history.CHARGE, 0, 1200, 50, 52, 2))

    def testTheLastChargeAfterTheClockStepsBackIsTheNewestOne(self):
        self.event(7200, 50, charging=1, power=1)
        self.event(7800, 50, charging=0, power=0)
        self.clock.jump(-7800)
        self.event(600, 50, charging=1, power=2)
        self.assertEqual(self.recorder.summary(KEY)["lastCharge"]["power"], 2)

    def testARestartAfterTheClockStepsBackComparesWithTheNewestReading(self):
        self.event(7200, 50)
        self.clock.jump(-7200)
        self.event(600, 41)
        self.restart()
        # five points up from the newest reading, across the restart's gap, is a charge done while nothing watched
        self.event(1200, 46)
        self.assertIn((history.CHARGE, 600, 1200, 41, 46), [s[:5] for s in self.sessions()])

    def testTheOpenSummaryAfterTheClockStepsBackKeepsItsSteps(self):
        self.recorder.setWakeSupport(KEY, True)
        self.event(0, 80)
        self.event(1800, 79)
        self.clock.jump(-6 * 60 * 60)
        for index in range(5):
            self.event(3600 + 1800 * index - 6 * 60 * 60, 78 - index)
        opened = self.recorder.summary(KEY)["open"]
        self.assertEqual((opened["kind"], opened["startAt"], opened["count"], opened["median"]), (history.DISCHARGE, START - 6 * 60 * 60, 5, 30.0))

    def testARestartAfterARebootWithTheClockBehindKeepsTheChargesNewerReadings(self):
        # the charge's first reading was saved on a boot whose clock stayed two hours ahead until it ended, and the next boot's clock was right
        self.clock.jump(7200)
        self.event(7200, 50, charging=1, power=1)
        self.restart()
        self.clock.jump(-7200)
        self.event(600, 51, charging=1, power=2)
        self.event(1200, 52, charging=1, power=2)
        self.restart()
        self.event(1800, 52, charging=0, power=None)
        self.assertEqual(self.sessions()[0][:7], (history.CHARGE, 7200, 1200, 50, 52, 2, 3))

    def testTheOpenSummaryAfterARebootWithTheClockBehindKeepsItsSteps(self):
        self.recorder.setWakeSupport(KEY, True)
        ahead = 6 * 60 * 60
        self.clock.jump(ahead)
        self.event(ahead, 80)
        self.event(ahead + 1800, 79)
        self.restart()
        self.clock.jump(-ahead)
        for index in range(5):
            self.event(3600 + 1800 * index, 78 - index)
        opened = self.recorder.summary(KEY)["open"]
        self.assertEqual((opened["startAt"], opened["count"], opened["median"]), (START + ahead, 3, 30.0))

    def testARestartAfterARebootWithTheClockBehindComparesWithTheNewestReading(self):
        self.clock.jump(7200)
        self.event(7200, 50)
        self.restart()
        self.clock.jump(-7200)
        self.event(600, 41)
        self.restart()
        # five points up from the newest reading, across the restart's gap, is a charge done while nothing watched
        self.event(1200, 46)
        self.assertIn((history.CHARGE, 600, 1200, 41, 46), [s[:5] for s in self.sessions()])

    def testTheLastChargeAfterARebootWithTheClockBehindIsTheNewestOne(self):
        self.clock.jump(7200)
        self.event(7200, 50, charging=1, power=1)
        self.event(7800, 50, charging=0, power=0)
        self.restart()
        self.clock.jump(-7800)
        self.event(600, 50, charging=1, power=2)
        self.assertEqual(self.recorder.summary(KEY)["lastCharge"]["power"], 2)

    def testAKillAfterARebootWithTheClockBehindGapsWhereTheRunWasLastSeen(self):
        self.clock.jump(7200)
        self.event(7200, 80)
        self.restart()
        self.clock.jump(-7200)
        self.event(600, 79)
        self.at(610 + history.HEARTBEAT_SECONDS)
        with self.db() as db:
            beat = db.execute("select at - ? from heartbeat", (START,)).fetchone()[0]
        self.assertEqual(beat, 610 + history.HEARTBEAT_SECONDS)
        self.kill()
        self.clock.now = START + 5000
        self.assertTrue(self.recorder.available())
        gaps = [row[0] for row in self.rows() if row[1] == history.ORIGIN_GAP]
        self.assertIn(beat, gaps)
        self.assertNotIn(5000, gaps)

    def testARetriedRowAfterARebootWithTheClockBehindKeepsItsDate(self):
        self.clock.jump(7200)
        self.event(7200, 80)
        self.restart()
        self.clock.jump(-7200)
        self.assertTrue(self.recorder.available())
        with self.failOnce(sqlite3.OperationalError("database or disk is full")):
            self.event(600, 79)
        self.at(602 + history.OPEN_RETRY_SECONDS)
        self.assertIn((600, history.ORIGIN_EVENT, 79), [row[:3] for row in self.rows()])

    def testASavedStateAnOlderReleaseLeftBehindIsntUsed(self):
        self.event(0, 50, charging=1, power=1)
        self.recorder.stop()
        # an older release added two readings to the open charge without knowing the saved state
        with self.db() as db:
            for seconds, percent in ((600, 53), (1200, 54)):
                db.execute("insert into readings (mouseId, at, seq, percent, charging, power, origin) values (1, ?, 0, ?, 1, 2, 0)", (START + seconds, percent))
            db.execute("update sessions set readingCount = 3, power = 1 where id = 1")
        self.restart()
        self.event(1800, 54, charging=0, power=None)
        self.assertEqual(self.sessions()[0][:7], (history.CHARGE, 0, 1200, 50, 54, 2, 3))

    def chargeAcrossAReboot(self):
        # a charge saved while the clock was three hours ahead, and the machine rebooted before the clock was set, so no boot clock spans the two
        self.recorder.setWakeSupport(KEY, True)
        ahead = 3 * 60 * 60
        self.clock.jump(ahead)
        for index in range(4):
            self.event(ahead + 60 * index, 50 + index, charging=1, power=1)
        self.restart()
        self.clock.jump(-ahead)
        for seconds, percent in ((240, 54), (300, 55), (360, 56)):
            self.event(seconds, percent, charging=1, power=1)

    def testARestoredChargeMeasuresItsFirstMinutesOnTheBootClock(self):
        self.chargeAcrossAReboot()
        # the step from 55 began four minutes into the charge, which the wall clock put three hours before its start
        self.assertEqual([(s[3], s[6]) for s in self.steps() if s[0] == history.CHARGE], [(54, 0), (55, 1), (50, 0), (51, 0), (52, 1)])

    def testAReadingSavedWhileTheClockWasAheadDoesntComeBackInTheChart(self):
        self.event(0, 80)
        self.clock.jump(2 * 60 * 60)
        self.event(7300, 79)
        self.clock.jump(-2 * 60 * 60)
        self.event(300, 78)
        self.at(8000)
        self.assertEqual(self.recorder.summary(KEY)["recent"][-1][1], 78)

    def testAReadingSavedWhileTheClockWasAheadKeepsItsDateAfterAKill(self):
        self.event(0, 80)
        self.clock.jump(2 * 60 * 60)
        self.event(7300, 79)
        self.kill()
        # the clock was set right before the next start, which no run saw, so the killed run's rows keep the dates it gave them, its first one moved forward with the step it saw
        self.clock.jump(-2 * 60 * 60)
        self.event(300, 78)
        self.assertEqual([row[:3] for row in self.rows() if row[1] == history.ORIGIN_EVENT], [(300, history.ORIGIN_EVENT, 78), (7200, history.ORIGIN_EVENT, 80), (7300, history.ORIGIN_EVENT, 79)])

    def testAMonthSlotDoesntCarryAReadingSavedWhileTheClockWasAhead(self):
        ahead = 13 * 60 * 60
        self.clock.jump(ahead)
        self.event(ahead + 10, 80)
        self.clock.jump(-ahead)
        self.event(300, 78)
        self.clock.now = START + 3 * 24 * 60 * 60
        slots = self.recorder.levels(KEY, "month")["slots"]
        # the month's slots are twelve hours long and the 54th starts at START, so a reading still dated ahead would end the 55th
        self.assertEqual([slot[1] for slot in slots[54:57]], [78, 78, 78])

    def testAClockStepThatMovesSavedRowsMovesTheRevisionAndSaysWhichMouse(self):
        self.event(0, 80)
        before = self.recorder.revision(KEY)
        changed = []
        self.recorder.changed.connect(changed.append)
        self.clock.jump(-5 * 60 * 60)
        self.recorder.tick()
        self.assertEqual([row[0] for row in self.rows()], [-5 * 60 * 60])
        self.assertGreater(self.recorder.revision(KEY), before)
        self.assertEqual(changed, [KEY])

    def testASlowlySlewedClockMovesNothing(self):
        self.event(0, 80)
        self.clock.jump(-history.CLOCK_STEP_SECONDS)
        self.event(1800, 79)
        self.assertEqual([row[0] for row in self.rows()], [0, 1800])

    def testAClockStepMovesNoRowAnEarlierBootSaved(self):
        self.event(0, 80)
        self.restart()
        ahead = 5 * 60 * 60
        self.clock.jump(ahead)
        self.event(ahead + 100, 79)
        self.clock.jump(-ahead)
        self.event(300, 78)
        self.assertEqual([row[:3] for row in self.rows() if row[1] != history.ORIGIN_GAP], [(0, history.ORIGIN_EVENT, 80), (100, history.ORIGIN_EVENT, 79), (300, history.ORIGIN_EVENT, 78)])

    def testAClockBehindTheHistoryMovesNoRowSavedBefore(self):
        # west of UTC, a quick reboot from Windows starts the clock hours behind the last run's rows, and time sync then sets it forward
        for seconds, percent in ((0, 80), (3600, 79), (7200, 78)):
            self.event(seconds, percent)
        saved = self.rows()
        self.restart()
        behind = 5 * 60 * 60
        self.clock.jump(-behind)
        self.event(7300 - behind, 77)
        self.clock.jump(behind)
        self.event(7400, 76)
        self.assertEqual([row for row in self.rows() if 0 <= row[0] <= 7200], saved)
        self.assertEqual(self.rows()[-1][:3], (7400, history.ORIGIN_EVENT, 76))

    def testAPendingAndAHeldReadingFollowTheClock(self):
        self.event(0, 80)
        self.clock.now = START + 5
        self.recorder.addReading(KEY, battery(79), history.ORIGIN_EVENT)
        self.at(7)
        self.assertIsNotNone(self.recorder.entries[KEY].held)
        self.clock.jump(-3600)
        self.at(12 - 3600)
        self.clock.now = START + 100 - 3600
        self.recorder.addReading(KEY, battery(78), history.ORIGIN_EVENT)
        self.clock.jump(-3600)
        self.at(102 - 7200)
        self.assertEqual([row[:3] for row in self.rows()], [(-7200, 0, 80), (5 - 7200, 0, 79), (100 - 7200, 0, 78)])

    def testAClockSetWhileTheServiceIsStoppedLeavesTheSavedDates(self):
        self.event(0, 80)
        self.recorder.stop()
        # the clock was set back while the service was stopped, which no run saw
        self.clock.jump(-60 * 60)
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)
        self.event(600 - 60 * 60, 79)
        self.assertEqual([row[:3] for row in self.rows() if row[1] != history.ORIGIN_GAP], [(600 - 3600, 0, 79), (0, 0, 80)])

    def testAClockSetWhileTheServiceIsStoppedAndALockHeldTheOpenLeavesTheSavedDates(self):
        self.event(0, 80)
        self.recorder.stop()
        # the clock was set back while the service was stopped, and another process held the file as it started again
        self.clock.jump(-60 * 60)
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)
        with self.locked():
            self.assertTrue(self.recorder.available())
        self.event(600 - 60 * 60, 79)
        self.at(2 + history.OPEN_RETRY_SECONDS - 60 * 60)
        self.assertEqual([row[:3] for row in self.rows() if row[1] != history.ORIGIN_GAP], [(600 - 3600, 0, 79), (0, 0, 80)])

    def testAStepTheHistoryCouldntSaveLeavesTheRowsWhereTheyWere(self):
        self.event(0, 80)
        self.clock.jump(-60 * 60)
        with self.failOnce(sqlite3.OperationalError("database or disk is full")):
            self.recorder.tick()
        self.event(600 - 60 * 60, 79)
        self.assertEqual([row[:3] for row in self.rows() if row[1] != history.ORIGIN_GAP], [(600 - 3600, 0, 79), (0, 0, 80)])

    def failedStep(self, seconds):
        self.clock.jump(seconds)
        self.failQuery(sqlite3.OperationalError("full"), "update readings set at")
        self.recorder.tick()
        self.assertEqual(len(self.failedQueries), 1)

    def readingRows(self):
        return [row[:3] for row in self.rows() if row[1] in history.READING_ORIGINS]

    def testAFailedStepStillSavesTheNextReadingAtTheSameLevel(self):
        self.event(0, 50)
        self.failedStep(-3600)
        self.event(-3000, 50)
        self.at(-600)
        self.assertIn((-3000, history.ORIGIN_EVENT, 50), self.readingRows())
        self.assertTrue(self.recorder.watching())

    def testRowsTheHistoryCouldntTakeFollowTheClock(self):
        self.event(0, 50)
        with self.locked():
            self.event(600, 47, 1, 2)
            self.asleep(610)
            self.clock.jump(120)
            self.recorder.tick()
            self.assertEqual([row.at - START for row in self.recorder.entries[KEY].unsavedRows], [720, 730])
        self.at(730 + history.OPEN_RETRY_SECONDS)
        self.assertEqual([row for row in self.rows() if row[0] >= 600], [(720, history.ORIGIN_GAP, None, None, None), (720, history.ORIGIN_EVENT, 47, 1, 2), (730, history.ORIGIN_ASLEEP, None, None, None)])

    def testAFailedStepNeverSavesTheSavedReadingAgainAheadOfAGap(self):
        self.event(0, 50)
        self.failedStep(3600)
        self.marker(3650, history.ORIGIN_GAP)
        self.at(7200)
        self.assertEqual(self.readingRows(), [(0, history.ORIGIN_EVENT, 50)])
        self.assertEqual(self.sessions()[0][6], 1)

    def testAFailedStepSavesAHeldReadingAheadOfTheNextCharge(self):
        self.event(0, 60)
        self.event(3, 59)
        self.assertIsNotNone(self.recorder.entries[KEY].held)
        self.failedStep(3600)
        self.event(3606, 60, 1, 1)
        self.at(3620)
        self.assertEqual(self.readingRows(), [(0, history.ORIGIN_EVENT, 60), (3603, history.ORIGIN_EVENT, 59), (3606, history.ORIGIN_EVENT, 60)])
        self.assertEqual(self.sessions()[-1][:3], (history.CHARGE, 3606, None))

    def testAFailedStepNeverSavesTheSavedReadingAgainAheadOfASleep(self):
        self.event(0, 50)
        self.failedStep(3600)
        self.asleep(3650)
        self.at(7200)
        self.assertEqual(self.readingRows(), [(0, history.ORIGIN_EVENT, 50)])
        self.assertEqual(self.sessions()[0][6], 1)

    def testAFailedStepNeverSavesTheSavedReadingAgainOnTheTimer(self):
        for i in range(4):
            self.event(i * 60, 40 + i, hidpp.CHARGING_SLOW, 1)
        self.failedStep(30)
        self.at(7200)
        self.assertEqual(len(self.readingRows()), 4)
        self.assertEqual(self.sessions()[0][6:8], (4, 4))

    def testAFailedStepBeforeAHandoverLosesNothing(self):
        self.event(0, 50)
        self.upower(70, 45)
        self.clock.jump(5)
        with self.locked():
            self.recorder.cantRead(KEY)
        self.at(700)
        self.assertNotIn("lost a row", self.errors.getvalue())
        self.assertEqual(self.readingRows(), [(0, history.ORIGIN_EVENT, 50), (77, history.ORIGIN_UPOWER, 45)])
        self.assertEqual(self.sessions()[0][6], 1)

    def testAFailedStepBeforeASleepThatHandsOverNeverSavesTheChargeAgain(self):
        self.event(0, 80, 1, 2)
        self.upower(10, 60)
        self.clock.jump(3600)
        with self.locked():
            self.recorder.tick()
        self.asleep(3700)
        self.assertEqual(self.readingRows(), [(0, history.ORIGIN_EVENT, 80), (3700, history.ORIGIN_UPOWER, 60)])
        self.assertEqual(self.sessions()[0][6], 1)
        # the month's half day peaks at the charge's own reading, so the day's newest slot is the one that shows where it ended
        self.assertEqual(self.recorder.levels(KEY, "day")["slots"][-1][1:], [60, None, None, False])

    def reboundAfterARest(self):
        self.recorder.setWakeSupport(KEY, True)
        self.event(0, 59)
        self.asleep(600)
        self.marker(9000, history.ORIGIN_WAKE)
        self.event(9001, 65)
        self.event(9100, 62)

    def testAFailedStepKeepsTheDropsAfterAReboundUnmeasured(self):
        self.reboundAfterARest()
        self.failedStep(5)
        for index in range(5):
            self.event(9200 + index * 100, 58 - index)
        self.assertEqual([step[3:5] for step in self.steps() if step[6]], [])

    def testAStepWhileTheHistoryIsClosedKeepsTheDropsAfterAReboundUnmeasured(self):
        self.reboundAfterARest()
        self.recorder.store.closeQuietly()
        self.clock.jump(5)
        self.recorder.tick()
        self.assertFalse(self.recorder.entries[KEY].loaded)
        for index in range(5):
            self.event(9200 + index * 100, 58 - index)
        self.assertEqual([step[3:5] for step in self.steps() if step[6]], [])

    def testAStepBeforeAMouseLoadsLeavesTheRowsAnEarlierRunSaved(self):
        self.event(0, 80)
        self.restart()
        self.assertTrue(self.recorder.available())
        self.clock.jump(-60 * 60)
        self.event(600 - 60 * 60, 79)
        self.assertEqual([row[:3] for row in self.rows() if row[1] != history.ORIGIN_GAP], [(600 - 3600, 0, 79), (0, 0, 80)])

    def testNoQueryThatFollowsAStepScansATable(self):
        self.recorder.setWakeSupport(KEY, True)
        for seconds, percent in ((0, 80), (1800, 79), (3600, 78)):
            self.event(seconds, percent)
        self.event(3700, 78, charging=1, power=1)
        # a reboot, so loading looks up the newest date saved before this boot
        self.restart()
        self.assertTrue(self.recorder.available())
        db = self.recorder.store.db
        statements = []
        db.set_trace_callback(statements.append)
        self.event(3800, 79, charging=1, power=1)
        self.event(3900, 80, charging=1, power=1)
        self.clock.jump(-2 * 60 * 60)
        self.event(4400 - 2 * 60 * 60, 81, charging=1, power=1)
        db.set_trace_callback(None)
        statements = [sql for sql in dict.fromkeys(statements) if sql.split()[0] in ("select", "insert", "update", "delete")]
        for fragment in ("update readings set at", "update steps set at", "update sessions set endAt", "update mice set firstSeen", "select max(at)"):
            self.assertTrue(any(fragment in sql for sql in statements), fragment)
        scans = [sql for sql in statements if any(row[3].startswith("SCAN") for row in db.execute("explain query plan " + sql))]
        self.assertEqual(scans, [])

    def dualBoot(self, ahead):
        # Windows keeps local time in the clock chip, so east of UTC Linux boots ahead until time sync sets it back a minute later
        self.clock.jump(ahead)
        self.recorder.setWakeSupport(KEY, True)
        self.event(ahead + 10, 50, charging=1, power=2)
        self.event(ahead + 40, 51, charging=1, power=2)
        self.clock.jump(-ahead)
        for index in range(5):
            self.event(100 + 60 * index, 52 + index, charging=1, power=2)
        self.restart()
        for index in range(8):
            self.event(600 + 60 * index, 57 + index, charging=1, power=2)
        self.at(1200)
        summary = self.recorder.summary(KEY)
        found = [self.rows(), self.steps(), summary["firstSeen"], summary["open"], summary["recent"], self.recorder.levels(KEY, "day")["slots"], self.recorder.levels(KEY, "month")["slots"]]
        self.event(1300, 64, charging=0, power=0)
        found += [self.sessions(), self.recorder.summary(KEY)["lastCharge"]]
        return found

    def testADualBootLeavesTheSameHistoryAsAClockThatWasRight(self):
        expected = self.dualBoot(0)
        self.recorder.stop()
        shutil.rmtree(self.folder)
        self.folder = tempfile.mkdtemp()
        self.clock = Clock()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)
        self.assertEqual(self.dualBoot(5 * 60 * 60), expected)
        self.assertEqual(expected[-2][0][:6], (history.CHARGE, 10, 1020, 50, 64, 2))

    def testRowsAnOlderReleaseSavedAfterTheClockWasSetKeepTheirDates(self):
        self.event(0, 80)
        self.recorder.stop()
        # an older release ran on the same boot after the clock was set an hour forward, and saved its reading on the right clock
        self.clock.jump(60 * 60)
        with self.db() as db:
            db.execute("insert into readings (mouseId, at, seq, percent, charging, power, origin) values (1, ?, 0, 79, 0, 0, 0)", (START + 3700,))
        self.restart()
        self.event(3800, 78)
        self.assertEqual([row[0] for row in self.rows() if row[1] == history.ORIGIN_EVENT], [0, 3700, 3800])

    def testClockOffsetsAnEarlierBuildSavedAreDropped(self):
        self.event(0, 80)
        self.recorder.stop()
        with self.db() as db:
            db.execute("create table if not exists boots (mouseId integer primary key, boot text not null, offset real not null, since integer not null, after integer)")
            db.execute("insert or replace into boots (mouseId, boot, offset, since, after) values (1, ?, 0, ?, null)", (BOOT, START))
        self.restart()
        self.assertTrue(self.recorder.available())
        with self.db() as db:
            self.assertEqual(db.execute("select count(*) from sqlite_master where name = 'boots'").fetchone()[0], 0)
        self.assertEqual([row[0] for row in self.rows() if row[1] == history.ORIGIN_EVENT], [0])

    def testAHistoryWrittenAtTheLoopsStartOpensAndKeepsEveryRow(self):
        self.recorder.stop()
        statements = [("insert into mice (id, key, name, source, firstSeen, wakeSupport) values (1, ?, 'PRO X3 SUPERSTRIKE', 'hidpp', ?, 1)", (KEY, START))]
        for index in range(3):
            statements.append(("insert into readings (mouseId, at, seq, percent, charging, power, origin) values (1, ?, 0, ?, 0, 0, 0)", (START + 1800 * index, 80 - index)))
        statements.append(("insert into sessions (mouseId, kind, startAt, startPercent, readingCount, slowCount, errorCount, inferred) values (1, 0, ?, 80, 3, 0, 0, 0)", (START,)))
        statements.append(("insert into steps (mouseId, kind, at, seq, minutesPerPercent, fromPercent, toPercent, power, unbroken, session) values (1, 0, ?, 0, 30.0, 79, 78, 0, 1, 1)", (START + 3600,)))
        legacy(self.folder, statements)
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)
        saved = self.rows()
        self.clock.jump(4 * 60 * 60)
        for index in range(3):
            self.event(4 * 60 * 60 + 5400 + 1800 * index, 77 - index)
        self.clock.jump(-4 * 60 * 60)
        self.event(5400 + 1800 * 3, 74)
        self.assertEqual([name for name in os.listdir(self.folder) if ".broken-" in name], [])
        self.assertEqual(self.rows()[:len(saved)], saved)
        self.assertEqual([row[0] for row in self.rows() if row[1] == history.ORIGIN_EVENT], [0, 1800, 3600, 5400, 7200, 9000, 10800])
        self.assertEqual(self.sessions(), [(history.DISCHARGE, 0, None, 80, None, 0, 7, 0, 0, 0)])
        with self.db() as db:
            self.assertEqual(db.execute("pragma user_version").fetchone()[0], 1)
            tables = {name: sql.lower() for name, sql in db.execute("select name, sql from sqlite_master where name not like 'sqlite_%'")}
        # every table and index fac27f9 made is left as it was apart from the added session source, so that release still reads the file
        expected = [statement.lower() for statement in FIXTURE_SCHEMA]
        expected[3] = expected[3][:-1] + ", source text)"
        self.assertEqual([tables[name] for name in ("mice", "readings", "steps", "sessions", "sessionsByMouse")], expected)
        self.assertTrue(tables["tracks"].endswith(", percents text)"))
        # the saved step, and the two whole drops after the gap the restart left
        self.assertEqual(self.recorder.summary(KEY)["open"]["count"], 3)


class ReportsItselfTests(RecorderCase):
    def setUp(self):
        super().setUp()
        self.recorder.setWakeSupport(KEY, True)

    def testADropAwayFromAWakeSetsTheFlag(self):
        self.marker(0, history.ORIGIN_WAKE)
        self.event(0, 60)
        self.event(1000, 59)
        self.assertTrue(self.recorder.reportsItself(KEY))
        with self.db() as db:
            self.assertEqual(db.execute("select reportsItselfSince - ? from mice", (START,)).fetchone()[0], 1000)

    def testADropRightAfterAWakeDoesnt(self):
        self.event(0, 60)
        self.marker(1000, history.ORIGIN_WAKE)
        self.event(1010, 59)
        self.assertFalse(self.recorder.reportsItself(KEY))

    def testADropRightAfterAWakeDoesntWhenTheWallClockJumpsBetween(self):
        self.event(0, 60)
        self.marker(1000, history.ORIGIN_WAKE)
        self.clock.jump(60 * 60)
        self.event(4610, 59)
        self.assertFalse(self.recorder.reportsItself(KEY))

    def testARiseDoesnt(self):
        self.event(0, 60, charging=1, power=2)
        self.event(1000, 61, charging=1, power=2)
        self.assertFalse(self.recorder.reportsItself(KEY))

    def testAReadDoesnt(self):
        self.event(0, 60)
        self.event(1000, 59, origin=history.ORIGIN_READ)
        self.assertFalse(self.recorder.reportsItself(KEY))

    def testAMouseWithoutWakeSupportNeverQualifies(self):
        self.recorder.setWakeSupport(KEY, False)
        self.event(0, 60)
        self.event(1000, 59)
        self.assertFalse(self.recorder.reportsItself(KEY))

    def testAReadThatFindsTwoPointsMissedClearsIt(self):
        self.event(0, 60)
        self.event(1000, 59)
        self.event(5000, 57, origin=history.ORIGIN_READ)
        self.assertFalse(self.recorder.reportsItself(KEY))
        with self.db() as db:
            self.assertIsNone(db.execute("select reportsItselfSince from mice").fetchone()[0])

    def savedFlags(self):
        with self.db() as db:
            return db.execute("select reportsItselfSince, wakeSupport from mice").fetchone()

    def testAFailedRetryKeepsTheWakeItHoldsAheadOfTheNextDrop(self):
        self.event(0, 60, origin=history.ORIGIN_READ)
        with self.locked():
            self.event(600, 59, origin=history.ORIGIN_READ)
            self.marker(610, history.ORIGIN_WAKE)
        self.failQuery(sqlite3.OperationalError("full"), "insert into readings")
        self.event(611, 58)
        self.assertEqual(len(self.failedQueries), 1)
        self.at(611 + history.OPEN_RETRY_SECONDS + 2)
        self.assertFalse(self.recorder.reportsItself(KEY))
        self.assertIsNone(self.savedFlags()[0])
        self.assertEqual([row[:3] for row in self.rows()][-2:], [(610, history.ORIGIN_WAKE, None), (611, history.ORIGIN_EVENT, 58)])

    def testASecondFailedRetryKeepsTheGapAheadOfADropAfterAWake(self):
        self.event(0, 60, origin=history.ORIGIN_READ)
        self.marker(600, history.ORIGIN_WAKE)
        self.failQuery(sqlite3.OperationalError("full"), "insert into readings")
        self.event(610, 59)
        self.failQuery(sqlite3.OperationalError("full"), "insert into readings")
        self.at(1212)
        self.assertEqual(len(self.failedQueries), 1)
        self.at(1812)
        self.assertFalse(self.recorder.reportsItself(KEY))
        self.assertIsNone(self.savedFlags()[0])
        self.assertEqual(self.rows()[-1][:3], (610, history.ORIGIN_EVENT, 59))

    def testAClearAfterAQueuedDropStaysWhenTheQueueSaves(self):
        self.event(0, 60)
        with self.failOpening():
            self.event(100, 59)
            self.event(200, 58)
            self.event(300, 56, origin=history.ORIGIN_READ)
        self.at(1000)
        self.assertFalse(self.recorder.reportsItself(KEY))
        self.assertIsNone(self.savedFlags()[0])
        self.assertEqual(self.rows()[-1][:3], (300, history.ORIGIN_READ, 56))

    def testAClockStepWhileTheHistoryIsDownMovesTheQueuedFlagDate(self):
        self.event(0, 60)
        with self.failOpening():
            self.event(600, 59)
            self.event(720, 58)
            self.clock.jump(120)
        self.at(1500)
        self.assertEqual([row[0] for row in self.rows() if row[1] == history.ORIGIN_EVENT], [0, 720, 840])
        self.assertEqual(self.savedFlags()[0], START + 720)

    def testAClearThatFailsToSaveIsSavedByTheNextWrite(self):
        self.event(0, 60)
        self.event(1000, 59)
        self.clock.now = START + 5000
        with self.failOnce(sqlite3.OperationalError("database or disk is full")):
            self.recorder.addReading(KEY, battery(57), history.ORIGIN_READ, at=START + 5000)
        self.assertFalse(self.recorder.reportsItself(KEY))
        self.at(5000 + history.WAKE_SET_SECONDS)
        self.assertEqual(self.savedFlags(), (None, 1))

    def testAWakeSupportThatFailsToSaveIsSavedByTheNextWrite(self):
        self.event(0, 60)
        with self.failOnce(sqlite3.OperationalError("database or disk is full")):
            self.recorder.setWakeSupport(KEY, False)
        self.assertFalse(self.recorder.entries[KEY].track.wakeSupport)
        self.event(1000, 59)
        self.assertEqual(self.savedFlags(), (None, 0))

    def testAWakeSupportSetWhileTheHistoryIsntOpenIsSavedWhenItOpens(self):
        self.event(0, 60)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        self.clock.now = START + 100
        with self.failOpening():
            self.recorder.setWakeSupport(KEY, False)
        self.clock.now = START + 100 + history.OPEN_RETRY_SECONDS
        self.event(800, 59)
        self.assertEqual((self.recorder.entries[KEY].track.wakeSupport, self.savedFlags()[1]), (False, 0))

    def testAClearWhileTheHistoryIsntOpenIsSavedWhenItOpens(self):
        self.event(0, 60)
        self.event(1000, 59)
        self.clock.now = START + 5000
        with self.failOpening():
            self.recorder.addReading(KEY, battery(57), history.ORIGIN_READ, at=START + 5000)
            self.at(5000 + history.WAKE_SET_SECONDS)
        self.assertFalse(self.recorder.reportsItself(KEY))
        # the retry saves the read that cleared it, and no drop after it sets it again
        self.at(5000 + history.OPEN_RETRY_SECONDS + history.WAKE_SET_SECONDS)
        self.assertEqual((self.recorder.reportsItself(KEY), self.savedFlags()[0]), (False, None))
        self.assertEqual(self.rows()[-1][:3], (5000, history.ORIGIN_READ, 57))

    def testAClearAtAStartupOutageClearsTheSavedFlag(self):
        self.event(0, 60)
        self.event(900, 59)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        with self.failOpening():
            self.recorder.setWakeSupport(KEY, True)
            self.marker(1000, history.ORIGIN_GAP)
            self.event(1000, 59, origin=history.ORIGIN_READ)
            self.event(1200, 55, origin=history.ORIGIN_READ)
        self.at(1800)
        self.assertEqual((self.recorder.reportsItself(KEY), self.savedFlags()[0]), (False, None))

    def testAClearAfterAPartialLoadClearsTheSavedFlag(self):
        self.event(0, 60)
        self.event(900, 59)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        self.assertTrue(self.recorder.ready())
        # the mouse lookup works and the load's own transaction fails, so the track memory holds is never replaced
        with mock.patch.object(self.recorder.store, "transaction", side_effect=sqlite3.OperationalError("database is locked")):
            self.recorder.setWakeSupport(KEY, True)
            self.marker(1000, history.ORIGIN_GAP)
            self.event(1000, 59, origin=history.ORIGIN_READ)
            self.event(1200, 55, origin=history.ORIGIN_READ)
        entry = self.recorder.entries[KEY]
        self.assertEqual((entry.mouseId, entry.loaded), (1, False))
        self.at(2000)
        self.assertEqual((self.recorder.reportsItself(KEY), self.savedFlags()[0]), (False, None))

    def testAClearAfterAFailedQueueSaveClearsTheSavedFlag(self):
        self.event(0, 60)
        self.event(900, 59)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        with self.failOpening():
            self.recorder.setWakeSupport(KEY, True)
            self.marker(1000, history.ORIGIN_GAP)
            self.event(1000, 59, origin=history.ORIGIN_READ)
        # the load learns the saved flag, while the failed save puts back the track memory had before it
        self.clock.now = START + 1600
        self.failQuery(sqlite3.OperationalError("full"), "insert into readings")
        self.recorder.tick()
        self.assertEqual(len(self.failedQueries), 1)
        self.assertTrue(self.recorder.entries[KEY].queueFailed)
        self.event(1700, 55, origin=history.ORIGIN_READ)
        self.at(2400)
        self.assertEqual((self.recorder.reportsItself(KEY), self.savedFlags()[0]), (False, None))

    def testAFlagSetWhileTheHistoryIsDownIsSavedForAMouseAlreadySaved(self):
        self.event(0, 60)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        self.clock.now = START + 100
        with self.failOpening():
            self.recorder.setWakeSupport(KEY, True)
            self.event(100, 60)
            self.event(1100, 59)
        self.assertTrue(self.recorder.reportsItself(KEY))
        self.event(2000, 58, origin=history.ORIGIN_READ)
        self.assertEqual((self.recorder.reportsItself(KEY), self.savedFlags()[0]), (True, START + 1100))

    def testAFlagSetBeforeTheMouseIsSavedIsSavedWithIt(self):
        key = "aabbccdd"
        self.clock.now = START
        with self.failOpening():
            self.recorder.setWakeSupport(key, True)
            self.event(0, 60, key=key)
            self.event(1000, 59, key=key)
        self.assertTrue(self.recorder.reportsItself(key))
        self.event(1700, 58, key=key, origin=history.ORIGIN_READ)
        with self.db() as db:
            self.assertEqual(db.execute("select reportsItselfSince, wakeSupport from mice where key = ?", (key,)).fetchone(), (START + 1000, 1))

    def testAReadAfterAMarkerIsntCompared(self):
        self.event(0, 60)
        self.event(1000, 59)
        self.marker(2000, history.ORIGIN_GAP)
        self.event(9000, 40, origin=history.ORIGIN_READ)
        self.assertTrue(self.recorder.reportsItself(KEY))

    def testTheFlagSurvivesARestart(self):
        self.event(0, 60)
        self.event(1000, 59)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        self.recorder.setWakeSupport(KEY, True)
        self.assertTrue(self.recorder.reportsItself(KEY))

    def testAPathKeyMouseKeepsItsFlagInMemoryOnly(self):
        key = "/dev/hidraw4#1"
        self.recorder.setWakeSupport(key, True, pathKey=True)
        self.recorder.addReading(key, battery(60), history.ORIGIN_EVENT, pathKey=True, at=START)
        self.recorder.addReading(key, battery(59), history.ORIGIN_EVENT, pathKey=True, at=START + 1000)
        self.at(1100)
        self.assertTrue(self.recorder.reportsItself(key))
        with self.db() as db:
            self.assertEqual(db.execute("select count(*) from mice").fetchone()[0], 1)


    def testAMouseWithoutAHistorySaysWhenItsFlagChanges(self):
        key = "/dev/hidraw4#1"
        changed = []
        self.recorder.changed.connect(changed.append)
        self.recorder.setWakeSupport(key, True, pathKey=True)
        self.recorder.addReading(key, battery(60), history.ORIGIN_EVENT, pathKey=True, at=START)
        self.at(500)
        self.assertEqual(changed, [])
        self.recorder.addReading(key, battery(59), history.ORIGIN_EVENT, pathKey=True, at=START + 1000)
        self.at(1100)
        self.assertEqual(changed, [key])

class RecorderTests(RecorderCase):
    def testUPowerRowsForAHidppMouseAreLeftOut(self):
        self.event(0, 50)
        self.recorder.addReading(KEY, battery(49), history.ORIGIN_UPOWER, source=history.SOURCE_UPOWER, at=START + 600)
        self.at(700)
        self.assertEqual([row[2] for row in self.rows()], [50])

    def testUPowerRowsAreLeftOutWhenHidppReadsTheSavedHidppKeyInTheWait(self):
        self.event(0, 50)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, startupWait=60)
        # the saved history calls the key HID++'s, so through the startup wait UPower's reading is kept and not written, and HID++'s reading before the wait ends keeps the key from UPower
        self.recorder.addReading(KEY, battery(49), history.ORIGIN_UPOWER, source=history.SOURCE_UPOWER, at=START + 10)
        self.at(40)
        self.assertEqual(([row[2] for row in self.rows()], self.recorder.entries[KEY].source), ([50, None], None))
        self.event(50, 50)
        self.at(700)
        self.assertEqual(([row[2] for row in self.rows()], self.recorder.entries[KEY].source), ([50, None, None, 50], history.SOURCE_HIDPP))
        self.assertNotIn(history.ORIGIN_UPOWER, [row[1] for row in self.rows()])

    def testAUPowerRowQueuedBeforeTheHidppSearchIsLeftOut(self):
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime, startupWait=60)
        self.recorder.addReading(KEY, battery(49), history.ORIGIN_UPOWER, source=history.SOURCE_UPOWER, at=START)
        self.clock.now = START + 1
        self.recorder.setWakeSupport(KEY, True)
        self.recorder.addMarker(KEY, history.ORIGIN_GAP, at=START + 1)
        self.event(1, 50)
        self.at(600)
        self.assertEqual([row[1] for row in self.rows()], [history.ORIGIN_GAP, history.ORIGIN_EVENT])

    def testAHidppFlagCallAfterSavedUPowerRowsLeavesTheSourceAsUPower(self):
        self.recorder.addReading(KEY, battery(49), history.ORIGIN_UPOWER, source=history.SOURCE_UPOWER, at=START)
        self.at(10)
        self.recorder.setWakeSupport(KEY, True)
        # a flag call from the source that doesn't own the key isn't applied, and only a reading saves a new source
        with self.db() as db:
            self.assertEqual(db.execute("select source from mice").fetchone()[0], history.SOURCE_UPOWER)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        self.recorder.addReading(KEY, battery(48), history.ORIGIN_UPOWER, source=history.SOURCE_UPOWER, at=START + 600)
        self.at(700)
        self.assertEqual([row[2] for row in self.rows()], [49, None, None, 48])

    def testASourceThatFailedToSaveIsSavedWhenTheMouseLoadsAgain(self):
        self.recorder.addReading(KEY, battery(49), history.ORIGIN_UPOWER, source=history.SOURCE_UPOWER, at=START)
        self.at(10)
        # the source is saved with HID++'s first saved reading now, not by the claim, so the failed save is HID++'s reading
        with self.failOnce(sqlite3.OperationalError("database or disk is full")):
            self.event(600, 50)
        with self.db() as db:
            self.assertEqual(db.execute("select source from mice").fetchone()[0], history.SOURCE_UPOWER)
        self.event(1200, 48)
        with self.db() as db:
            self.assertEqual(db.execute("select source from mice").fetchone()[0], history.SOURCE_HIDPP)

    def testAUPowerOnlyMouseGetsAHistory(self):
        self.recorder.addReading("9a1b2c3d", battery(70), history.ORIGIN_UPOWER, source=history.SOURCE_UPOWER, at=START)
        self.at(10)
        with self.db() as db:
            self.assertEqual(db.execute("select key, source from mice").fetchall(), [("9a1b2c3d", "upower")])

    def testAPathKeyMouseGetsNoHistory(self):
        self.assertTrue(self.recorder.available())
        self.recorder.addReading("/dev/hidraw4#1", battery(70), history.ORIGIN_EVENT, pathKey=True, at=START)
        self.at(10)
        with self.db() as db:
            self.assertEqual(db.execute("select count(*) from mice").fetchone()[0], 0)

    def testANameThatComesAfterTheRowIsMadeIsSaved(self):
        self.recorder.setWakeSupport(KEY, True)
        self.event(0, 50)
        with self.db() as db:
            self.assertEqual(db.execute("select name from mice").fetchone()[0], "PRO X3 SUPERSTRIKE")

    def testEachSavedRowMovesTheRevisionAndSaysWhichMouse(self):
        changed = []
        self.recorder.changed.connect(changed.append)
        self.event(0, 50)
        self.marker(600, history.ORIGIN_WAKE)
        self.assertEqual((self.recorder.revision(KEY), changed), (2, [KEY, KEY]))

    def testAFailedWriteIsRolledBackAndTheNextRowFollowsAGap(self):
        self.event(0, 50)
        real = self.recorder.store.transaction
        calls = []

        def failingOnce():
            calls.append(1)
            if (len(calls) == 1):
                raise sqlite3.OperationalError("database or disk is full")
            return real()
        with mock.patch.object(self.recorder.store, "transaction", failingOnce):
            self.event(1800, 49)
        # memory holds the row the database didn't take, and the mouse loads its saved state again before the next write
        self.assertEqual((self.recorder.entries[KEY].track.last.percent, self.recorder.entries[KEY].loaded), (49, False))
        # the next write saves the row memory held first, after a gap, and then its own
        self.event(3600, 48)
        self.assertEqual([row[:3] for row in self.rows()], [(0, 0, 50), (1800, 4, None), (1800, 0, 49), (3600, 0, 48)])
        self.assertIn("database or disk is full", self.errors.getvalue())

    def testAWriteThatFailsPartwayLeavesNothingOfItBehind(self):
        self.event(0, 50)
        # the reading is inserted first, so failing the session update after it shows the rollback took the reading back out
        self.failQuery(sqlite3.OperationalError("database or disk is full"), "update sessions")
        self.event(1800, 49)
        self.assertEqual([row[:3] for row in self.rows()], [(0, 0, 50)])
        self.event(3600, 48)
        self.assertEqual([row[:3] for row in self.rows()], [(0, 0, 50), (1800, 4, None), (1800, 0, 49), (3600, 0, 48)])
        self.assertEqual([session[6] for session in self.sessions()], [3])

    def testASaveFailureThatComesBackAfterARecoveryIsPrintedAgain(self):
        self.event(0, 50)
        for seconds, percent in ((1800, 49), (5400, 47)):
            with self.failOnce(sqlite3.OperationalError("database or disk is full")):
                self.event(seconds, percent)
            self.event(seconds + 1800, percent - 1)
        self.assertEqual(self.errors.getvalue().splitlines(), ["Couldn't save to the history: database or disk is full", "The history is saving again"] * 2)

    def testForgettingAMouseSavesWhatItHeldAndDropsItsEntry(self):
        self.event(0, 50)
        self.event(5, 49)
        self.recorder.forget(KEY)
        self.assertEqual([row[2] for row in self.rows()], [50, 49])
        self.assertNotIn(KEY, self.recorder.entries)

    def testAForgottenMouseComesBackWithItsSavedFlags(self):
        self.recorder.setWakeSupport(KEY, True)
        self.recorder.forget(KEY)
        self.event(600, 50)
        self.assertTrue(self.recorder.entries[KEY].track.wakeSupport)

    def testAForgottenPathKeyStartsOverWithoutReportsItself(self):
        key = "/dev/hidraw4#1"
        self.recorder.entryFor(key, pathKey=True).track.reportsItselfSince = START
        self.recorder.forget(key)
        self.assertFalse(self.recorder.reportsItself(key))

    def testAForgottenPathKeyWithItsWakeSupportIsDroppedToo(self):
        # a path key's flags never reach the database, so they can't hold its entry back
        key = "/dev/hidraw4#1"
        self.recorder.setWakeSupport(key, True, pathKey=True)
        self.recorder.forget(key)
        self.assertNotIn(key, self.recorder.entries)

    def testAForgottenKeyIsDroppedWhenTheHistoryNeverOpens(self):
        recorder = history.Recorder(None, self.clock, timers=False, monotonic=self.clock.monotonic)
        recorder.setWakeSupport(KEY, True)
        recorder.forget(KEY)
        self.assertNotIn(KEY, recorder.entries)

    def testARevisionNeverComesBackAfterAForget(self):
        self.event(0, 50)
        self.marker(600, history.ORIGIN_WAKE)
        before = self.recorder.revision(KEY)
        self.recorder.forget(KEY)
        self.event(1200, 49)
        self.assertGreater(self.recorder.revision(KEY), before)

    def testUPowerCantForgetAMouseReadOverHidpp(self):
        self.event(0, 50)
        self.recorder.forget(KEY, source=history.SOURCE_UPOWER)
        self.assertIn(KEY, self.recorder.entries)

    def miceRows(self):
        with self.db() as db:
            return [key for (key,) in db.execute("select key from mice order by id")]

    def testOnlyTheBudgetOfNewMiceGetRowsAtOnce(self):
        for index in range(history.NEW_MICE_BURST + 5):
            self.recorder.setWakeSupport("%08x" % index, True)
        self.assertEqual(len(self.miceRows()), history.NEW_MICE_BURST)

    def testAMouseLeftOutIsSavedOnceTheBudgetRefills(self):
        for index in range(history.NEW_MICE_BURST):
            self.recorder.setWakeSupport("%08x" % index, True)
        self.event(0, 50, key="ffffffff")
        self.assertNotIn("ffffffff", self.miceRows())
        self.event(history.NEW_MICE_REFILL_SECONDS + 10, 49, key="ffffffff")
        self.assertIn("ffffffff", self.miceRows())
        with self.db() as db:
            rows = db.execute("select r.origin, r.percent from readings r join mice m on m.id = r.mouseId where m.key = 'ffffffff' order by r.at, r.seq").fetchall()
        self.assertEqual(rows, [(history.ORIGIN_GAP, None), (history.ORIGIN_EVENT, 50), (history.ORIGIN_EVENT, 49)])

    def testAMouseWithARowAlreadyCostsNothing(self):
        for index in range(history.NEW_MICE_BURST):
            self.recorder.setWakeSupport("%08x" % index, True)
        self.recorder.forget("%08x" % 0)
        self.event(0, 50, key="%08x" % 0)
        with self.db() as db:
            self.assertEqual(db.execute("select count(*) from readings where origin = 0").fetchone()[0], 1)

    def testNewMiceLeftOutSayItOnceAndAgainWhenTheyreSaved(self):
        for index in range(history.NEW_MICE_BURST + 3):
            self.recorder.setWakeSupport("%08x" % index, True)
        self.event(history.NEW_MICE_REFILL_SECONDS + 10, 49, key="%08x" % (history.NEW_MICE_BURST + 2))
        self.assertEqual(self.errors.getvalue().splitlines(), ["More new mice showed up than the history adds at once, so some aren't saved yet", "New mice are saved to the history again"])

    def testAMouseLeftOutIsForgottenWithItsFlags(self):
        for index in range(history.NEW_MICE_BURST + 1):
            self.recorder.setWakeSupport("%08x" % index, True)
        key = "%08x" % history.NEW_MICE_BURST
        self.recorder.forget(key)
        self.assertNotIn(key, self.recorder.entries)

    def testAChargesFirstTwoMinutesGiveNoWholeSteps(self):
        # the X3's first cable charge on 2026-10-09 rose a point every few seconds for about a minute before it settled
        self.recorder.setWakeSupport(KEY, True)
        self.event(0, 68)
        for seconds, percent in ((600, 68), (612, 69), (624, 70), (636, 71), (648, 72), (760, 73), (800, 74), (840, 75)):
            self.event(seconds, percent, charging=1, power=1)
        rises = [(row[3], row[6]) for row in self.steps() if row[0] == history.CHARGE]
        self.assertEqual(rises, [(68, 0), (69, 0), (70, 0), (71, 0), (72, 0), (73, 1), (74, 1)])

    def testADischargesStartFollowsAFallInItsFirstMinute(self):
        # on 2026-10-09 the X3 read 100% full as it went from the cable onto the pad, then counted down to its real level
        self.event(0, 85, charging=1, power=1)
        self.event(600, 100, charging=3, power=2)
        for seconds, percent in ((601, 99), (612, 90), (625, 84), (700, 83)):
            self.event(seconds, percent)
        self.event(4000, 60, charging=1, power=2)
        discharges = [row for row in self.sessions() if row[0] == history.DISCHARGE]
        self.assertEqual(discharges[0][3], 84)

    def testADischargesFirstHalfHourGivesNoWholeSteps(self):
        self.recorder.setWakeSupport(KEY, True)
        self.event(0, 85, charging=1, power=1)
        self.event(600, 100, charging=3, power=2)
        for seconds, percent in ((601, 99), (612, 90), (625, 84), (700, 83), (2500, 82), (4500, 81)):
            self.event(seconds, percent)
        drops = [(row[3], row[4], row[6]) for row in self.steps() if row[0] == history.DISCHARGE]
        self.assertEqual(drops, [(100, 99, 0), (99, 90, 0), (90, 84, 0), (84, 83, 0), (83, 82, 0), (82, 81, 1)])
        self.assertEqual(self.recorder.summary(KEY)["open"]["count"], 1)
        self.assertAlmostEqual(self.recorder.summary(KEY)["open"]["median"], 2000 / 60)

    def testTheFallAfterAChargeIsntMeasured(self):
        # the X3 on 2026-10-09 20:42 kept falling fast for five minutes after a charge, at 0.35, 1.1, then 3.37 min per point, and then took over half an hour for each
        self.recorder.setWakeSupport(KEY, True)
        self.event(0, 80, charging=1, power=1)
        self.event(60, 86, charging=1, power=1)
        for seconds, percent in ((73, 86), (99, 85), (157, 84), (178, 83), (244, 82), (446, 81), (3000, 80), (6000, 79)):
            self.event(seconds, percent)
        drops = [(row[3], row[4], row[6]) for row in self.steps() if row[0] == history.DISCHARGE]
        self.assertEqual(drops, [(86, 85, 0), (85, 84, 0), (84, 83, 0), (83, 82, 0), (82, 81, 0), (81, 80, 0), (80, 79, 1)])

    def testARealFullStartsItsDischargeAtFull(self):
        self.event(0, 95, charging=1, power=1)
        self.event(600, 100, charging=3, power=1)
        self.event(700, 100)
        self.event(2000, 99)
        self.event(5000, 60, charging=1, power=1)
        discharges = [row for row in self.sessions() if row[0] == history.DISCHARGE]
        self.assertEqual(discharges[0][3], 100)

    def flapCharging(self, seconds, count, key=KEY):
        # every reading comes in at the same moment, as a device flooding the node would send them
        self.clock.now = START + seconds
        for i in range(count):
            self.recorder.addReading(key, battery(50, (i + 1) % 2), history.ORIGIN_EVENT, at=START + seconds)
        self.at(seconds + history.WAKE_SET_SECONDS)

    def testAFlappingChargingCodeSavesNoMoreThanTheBudget(self):
        self.flapCharging(0, 100)
        self.assertEqual(len(self.rows()), history.WRITE_BURST)

    def testAFloodOfWakesSavesNoMoreThanTheBudget(self):
        self.event(0, 50)
        for i in range(100):
            self.marker(10, history.ORIGIN_WAKE)
        self.assertEqual(len(self.rows()), history.WRITE_BURST)

    def testASlowFloodSavesOneRowAndItsGapPerRefill(self):
        self.flapCharging(0, 100)
        for i in range(1, 11):
            self.flapCharging(i * history.WRITE_REFILL_SECONDS, 10)
        rows = self.rows()[history.WRITE_BURST:]
        self.assertEqual([row[1] for row in rows], [history.ORIGIN_GAP, history.ORIGIN_EVENT] * 10)

    def testRowsLeftOutByTheBudgetAreFollowedByAGapOnceItRefills(self):
        self.flapCharging(0, 100)
        self.event(3600, 49)
        self.assertEqual(self.rows()[-2:], [(3600, history.ORIGIN_GAP, None, None, None), (3600, history.ORIGIN_EVENT, 49, 0, 0)])

    def testTheBudgetSaysOnceWhenItLeavesRowsOutAndAgainOnceItsFull(self):
        self.flapCharging(0, 100)
        for i in range(1, 11):
            self.flapCharging(i * history.WRITE_REFILL_SECONDS, 10)
        self.event(3600, 49)
        lines = self.errors.getvalue().splitlines()
        self.assertEqual(lines, ["Mouse " + KEY + " sent more changes than the history saves, so some were left out", "Mouse " + KEY + "'s changes are saved again"])

    def testTheBudgetsLinesShowAKeysControlCharactersAsEscapes(self):
        # a UPower serial is the device's own text, so a newline or an escape in it can't start a line of its own or move the terminal, while the saved key stays as it came
        key = "dev\nforged\x1b[2j\u2028x\\n"
        self.flapCharging(0, 100, key=key)
        self.event(3600, 49, key=key)
        shown = "dev\\nforged\\x1b[2j\\u2028x\\\\n"
        self.assertEqual(self.errors.getvalue(), "Mouse " + shown + " sent more changes than the history saves, so some were left out\nMouse " + shown + "'s changes are saved again\n")
        with self.db() as db:
            self.assertEqual(db.execute("select key from mice").fetchall(), [(key,)])

    def testAFullChargeAtOneStepEveryTwentySecondsKeepsEveryRow(self):
        self.recorder.setWakeSupport(KEY, True)
        for i in range(81):
            self.event(i * 20, 20 + i, charging=1)
        self.event(81 * 20, 100, charging=3)
        rows = self.rows()
        self.assertEqual(len(rows), 82)
        self.assertNotIn(history.ORIGIN_GAP, [row[1] for row in rows])

    def testARestartReloadsTheOpenSession(self):
        self.recorder.setWakeSupport(KEY, True)
        self.event(0, 60, charging=1, power=2)
        self.event(600, 61, charging=1, power=2)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        # a report without the power byte, so only the reloaded charge's charging code can end it
        self.event(1200, 61, charging=0, power=None)
        self.assertEqual([(s[0], s[1], s[2]) for s in self.sessions()], [(1, 0, 600), (0, 1200, None)])
        self.assertEqual([row[1] for row in self.rows()][-2:], [4, 0])

    def testARestartReloadsTheLastPower(self):
        self.recorder.setWakeSupport(KEY, True)
        self.event(0, 60, charging=1, power=2)
        self.event(600, 61, charging=1, power=2)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        # the code still says charging, so only the reloaded power going to 0 can end the charge
        self.event(1200, 61, charging=1, power=0)
        self.assertEqual([(s[0], s[1], s[2]) for s in self.sessions()], [(1, 0, 600), (0, 1200, None)])

    def chargeWithPowers(self, powers, restartAfter=None):
        self.recorder.setWakeSupport(KEY, True)
        for index, power in enumerate(powers):
            self.event(index * 600, 50 + index, charging=1, power=power)
            if (index == restartAfter):
                self.recorder.stop()
                self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        return self.sessions()[0][5]

    def testARestartKeepsEachPowersOwnCount(self):
        # 1, 1, 2 was saved as 1 and reloaded as three readings of it, which outvoted the two of 2 that followed
        self.assertEqual(self.chargeWithPowers((1, 1, 2, 2, 2), restartAfter=2), 2)

    def testARestartKeepsATieWithTheFirstPowerSeen(self):
        # the restart comes before the power was saved twice, so the tie has to come back in the order it was seen
        self.assertEqual(self.chargeWithPowers((2, 1, 1, 2), restartAfter=1), 2)

    def testARestartKeepsTheLowestOfTheSessionsOwnReadings(self):
        self.recorder.setWakeSupport(KEY, True)
        self.event(0, 40, charging=1, power=2)
        # the charge's last reading and the full that ends it come in the same second
        self.clock.now = START + 600
        self.recorder.addReading(KEY, battery(41, charging=1, power=2), history.ORIGIN_EVENT, at=START + 600)
        self.recorder.addReading(KEY, battery(100, charging=3, power=0), history.ORIGIN_EVENT, at=START + 600)
        self.at(602)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        for seconds, percent in ((2400, 99), (4200, 98), (6000, 97)):
            self.event(seconds, percent)
        self.assertEqual([(s[3], s[4], s[6]) for s in self.steps() if s[0] == history.DISCHARGE], [(99, 98, 0), (98, 97, 1)])

    def testASummaryAfterARestartKeepsTheSavedFlagsOfAMouseNotLoadedYet(self):
        self.recorder.setWakeSupport(KEY, True)
        self.event(0, 60)
        self.event(1000, 59)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        # UPower names the key before the HID++ search does, which makes an entry without loading it
        self.recorder.addReading(KEY, battery(58), history.ORIGIN_UPOWER, source=history.SOURCE_UPOWER, at=START + 1200)
        summary = self.recorder.summary(KEY)
        self.assertEqual((summary["wakeSupport"], summary["reportsItself"]), (True, True))

    def testASummaryShowsAFlagChangeTheHistoryHasntSavedYet(self):
        self.recorder.setWakeSupport(KEY, True)
        self.event(0, 60)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        self.clock.now = START + 100
        with self.failOpening():
            self.recorder.setWakeSupport(KEY, False)
        self.clock.now = START + 100 + history.OPEN_RETRY_SECONDS
        self.assertFalse(self.recorder.entries[KEY].loaded)
        self.assertFalse(self.recorder.summary(KEY)["wakeSupport"])

    def testAFailedHidppLookupForAUPowerReadingKeepsItUnsavedAndAsksAgain(self):
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime, startupWait=60)
        # the key is saved as UPower's, so only the failed lookup keeps UPower from claiming it in the startup wait
        self.seed("upower", "9a1b2c3d")
        real = self.failQuery(sqlite3.OperationalError("disk I/O error"))
        self.recorder.addReading("9a1b2c3d", battery(70), history.ORIGIN_UPOWER, source=history.SOURCE_UPOWER, at=START)
        entry = self.recorder.entries["9a1b2c3d"]
        self.assertEqual((entry.source, entry.pending), (None, []))
        kept = self.recorder.sources["9a1b2c3d"][history.SOURCE_UPOWER].kept
        self.assertEqual((kept.reading.percent, kept.origin), (70, history.ORIGIN_UPOWER))
        self.assertIn("Couldn't read the history: disk I/O error", self.errors.getvalue())
        self.recorder.store.db = real
        self.clock.now = START + 30
        self.recorder.addReading("9a1b2c3d", battery(70), history.ORIGIN_UPOWER, source=history.SOURCE_UPOWER, at=START + 30)
        self.assertEqual((entry.source, len(entry.pending)), (history.SOURCE_UPOWER, 1))

    def testAMouseWhoseReadingsDontChangeIsSavedOnceAFailedOpenIsRetried(self):
        self.assertTrue(self.recorder.available())
        with self.failOpening():
            self.event(0, 80)
        for seconds in range(300, 3601, 300):
            self.event(seconds, 80)
        self.assertEqual([row[:3] for row in self.rows()], [(0, history.ORIGIN_EVENT, 80)])

    def testASavedMouseWhoseReadingsDontChangeIsSavedAfterItsGapOnceAFailedOpenIsRetried(self):
        self.event(0, 70)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        with self.failOpening():
            self.event(1000, 80)
        for seconds in range(1300, 4601, 300):
            self.event(seconds, 80)
        self.assertEqual([row[:3] for row in self.rows()], [(0, history.ORIGIN_EVENT, 70), (2, history.ORIGIN_GAP, None), (1000, history.ORIGIN_GAP, None), (1000, history.ORIGIN_EVENT, 80)])

    def testAWriteThatFailedIsSavedOnTheRetryWaitWhenNoOtherReadingComes(self):
        self.event(0, 80)
        with self.failOnce(sqlite3.OperationalError("database or disk is full")):
            self.event(1800, 79)
        self.at(1802 + history.OPEN_RETRY_SECONDS)
        self.assertEqual([row[:3] for row in self.rows()], [(0, history.ORIGIN_EVENT, 80), (1800, history.ORIGIN_GAP, None), (1800, history.ORIGIN_EVENT, 79)])

    def testANewerUnchangedReadingGoesInAfterAWriteThatFailed(self):
        self.event(0, 80)
        with self.failOnce(sqlite3.OperationalError("database or disk is full")):
            self.event(1800, 80, charging=1, power=1)
        # the mouse came off the charger before the retry, back to the level and code the history already holds
        self.event(1900, 80)
        self.at(1902 + history.OPEN_RETRY_SECONDS)
        self.assertEqual([row[:4] for row in self.rows()], [(0, history.ORIGIN_EVENT, 80, 0), (1800, history.ORIGIN_GAP, None, None), (1800, history.ORIGIN_EVENT, 80, 1), (1900, history.ORIGIN_EVENT, 80, 0)])
        self.assertEqual(self.recorder.summary(KEY)["open"]["kind"], history.DISCHARGE)

    def testASleepThatFailedToSaveGoesInAheadOfTheNextReading(self):
        self.recorder.setWakeSupport(KEY, True)
        self.event(0, 80)
        with self.failOnce(sqlite3.OperationalError("database or disk is full")):
            self.marker(1800, history.ORIGIN_ASLEEP)
        self.event(1900, 80)
        self.at(1902 + history.OPEN_RETRY_SECONDS)
        self.assertEqual([row[:3] for row in self.rows()], [(0, history.ORIGIN_EVENT, 80), (1800, history.ORIGIN_GAP, None), (1800, history.ORIGIN_ASLEEP, None), (1900, history.ORIGIN_EVENT, 80)])

    def testASleepStillUnsavedAtTheNextReadingGoesInAheadOfIt(self):
        self.recorder.setWakeSupport(KEY, True)
        self.event(0, 80)
        with self.locked():
            self.marker(1800, history.ORIGIN_ASLEEP)
            self.event(1900, 80)
            self.assertEqual([row.origin for row in self.recorder.entries[KEY].unsavedRows], [history.ORIGIN_ASLEEP, history.ORIGIN_EVENT])
        self.at(1902 + history.OPEN_RETRY_SECONDS)
        self.assertEqual([row[:3] for row in self.rows()], [(0, history.ORIGIN_EVENT, 80), (1800, history.ORIGIN_GAP, None), (1800, history.ORIGIN_ASLEEP, None), (1900, history.ORIGIN_EVENT, 80)])

    def testAFailedRetryKeepsTheGapItHoldsForTheNextUnchangedReading(self):
        self.event(0, 80)
        with self.locked():
            self.event(600, 79)
            self.marker(610, history.ORIGIN_GAP)
        self.failQuery(sqlite3.OperationalError("full"), "insert into readings")
        self.at(1250)
        self.assertEqual(len(self.failedQueries), 1)
        self.event(1300, 79)
        self.at(2000)
        self.assertEqual([row[:3] for row in self.rows()], [(0, history.ORIGIN_EVENT, 80), (600, history.ORIGIN_GAP, None), (600, history.ORIGIN_EVENT, 79), (610, history.ORIGIN_GAP, None), (1300, history.ORIGIN_EVENT, 79)])
        self.assertEqual(self.recorder.levels(KEY, "day")["slots"][-1][1], 79)

    def testAChargeBehindAWaitingReadingAndGapIsSaved(self):
        self.event(0, 80)
        with self.locked():
            self.event(600, 70)
            self.marker(610, history.ORIGIN_GAP)
            self.event(620, 70, 1, 1)
        self.event(800, 70, 1, 1)
        self.event(900, 70)
        self.at(1600)
        self.assertIn((620, history.ORIGIN_EVENT, 70, 1), [row[:4] for row in self.rows()])
        self.assertEqual([session[0] for session in self.sessions()], [history.DISCHARGE, history.CHARGE, history.DISCHARGE])

    def testAChargingErrorBehindAWaitingReadingAndWakeIsSaved(self):
        self.event(0, 50)
        with self.locked():
            self.event(600, 47)
            self.marker(610, history.ORIGIN_WAKE)
            self.event(620, 47, hidpp.CHARGING_ERROR, 1)
        self.at(1300)
        self.event(1400, 46)
        self.assertEqual(self.recorder.summary(KEY)["lastError"], START + 620)

    def testASleepAndALaterGapTheHistoryCouldntTakeAreBothSaved(self):
        self.event(0, 80)
        with self.locked():
            self.event(600, 79)
            self.asleep(610)
            self.clock.suspend(28800)
            self.marker(29410, history.ORIGIN_GAP)
        self.at(30100)
        self.assertEqual([row[:2] for row in self.rows() if row[0] >= 600], [(600, history.ORIGIN_GAP), (600, history.ORIGIN_EVENT), (610, history.ORIGIN_ASLEEP), (29410, history.ORIGIN_GAP)])

    def testASleepAloneAndALaterGapTheHistoryCouldntTakeAreBothSaved(self):
        self.event(0, 80)
        with self.locked():
            self.asleep(610)
            self.clock.suspend(28800)
            self.marker(29410, history.ORIGIN_GAP)
        self.at(30100)
        self.assertEqual([row[:2] for row in self.rows() if row[0] >= 600], [(610, history.ORIGIN_GAP), (610, history.ORIGIN_ASLEEP), (29410, history.ORIGIN_GAP)])

    def testAWholeQueueThatFailsPartWayIsSavedOnceOnTheRetry(self):
        self.event(0, 50)
        with self.locked():
            self.event(600, 47)
            self.marker(610, history.ORIGIN_WAKE)
        real = history.DbWriter.insertReading
        failed = []

        def failingWake(writer, row):
            if (row.origin == history.ORIGIN_WAKE and not failed):
                failed.append(row)
                raise sqlite3.OperationalError("full")
            return real(writer, row)
        with mock.patch.object(history.DbWriter, "insertReading", failingWake):
            self.at(1300)
        self.assertEqual(len(failed), 1)
        # the reading went in ahead of the wake in the same transaction, so the rollback took it out too
        self.assertEqual([row[:3] for row in self.rows()], [(0, history.ORIGIN_EVENT, 50)])
        self.at(1300 + history.OPEN_RETRY_SECONDS)
        self.assertEqual([row[:3] for row in self.rows()], [(0, history.ORIGIN_EVENT, 50), (600, history.ORIGIN_GAP, None), (600, history.ORIGIN_EVENT, 47), (610, history.ORIGIN_WAKE, None)])
        self.assertEqual(self.sessions()[0][6], 2)

    def testAReadingBehindAFailedMarkerIsSavedOnceTheHistoryOpens(self):
        p = self.failOpening()
        p.start()
        self.recorder.available()
        p.stop()
        self.marker(590, history.ORIGIN_GAP)
        self.event(590, 70, 1, origin=history.ORIGIN_READ)
        self.at(600)
        self.assertEqual(self.rows(), [(590, history.ORIGIN_GAP, None, None, None), (590, history.ORIGIN_READ, 70, 1, 0)])
        self.assertEqual([session[:2] + session[6:7] for session in self.sessions()], [(history.CHARGE, 590, 1)])

    def queueChanges(self, count):
        # each reading differs from the one before, so none of them repeats
        with self.failOpening():
            for i in range(count):
                self.event(i * 20, 50 - i % 2)
        return self.recorder.entries[KEY]

    def testAFullQueueEndsInAGapOnceItsRowsAllChangeSomething(self):
        entry = self.queueChanges(history.UNSAVED_ROWS + 5)
        self.assertEqual(len(entry.unsavedRows), history.UNSAVED_ROWS)
        self.assertEqual(entry.unsavedRows[-1].origin, history.ORIGIN_GAP)
        self.assertEqual(entry.unsavedRows[-1].at, START + (history.UNSAVED_ROWS - 1) * 20)
        self.assertIn("sent more changes than memory keeps", self.errors.getvalue())

    def testAFullQueueKeepsARepeatBetweenMarkersAndEndsInAGap(self):
        with self.failOpening():
            self.event(0, 50)
            self.marker(10, history.ORIGIN_ASLEEP)
            self.marker(20, history.ORIGIN_WAKE)
            self.event(20, 50)
            self.marker(30, history.ORIGIN_ASLEEP)
            for i in range(history.UNSAVED_ROWS - 5):
                self.event(40 + i * 20, 49 - i % 2)
            entry = self.recorder.entries[KEY]
            self.assertEqual(len(entry.unsavedRows), history.UNSAVED_ROWS)
            self.event(40 + (history.UNSAVED_ROWS - 5) * 20, 49 - (history.UNSAVED_ROWS - 5) % 2)
        self.assertEqual(len(entry.unsavedRows), history.UNSAVED_ROWS)
        self.assertEqual([(row.at - START, row.origin) for row in entry.unsavedRows[:5]], [(0, history.ORIGIN_EVENT), (10, history.ORIGIN_ASLEEP), (20, history.ORIGIN_WAKE), (20, history.ORIGIN_EVENT), (30, history.ORIGIN_ASLEEP)])
        self.assertEqual(entry.unsavedRows[-1].origin, history.ORIGIN_GAP)
        self.assertIn("sent more changes than memory keeps", self.errors.getvalue())

    def testAFullQueueKeepsARepeatedChargingErrorAfterAWake(self):
        with self.failOpening():
            self.event(0, 50, hidpp.CHARGING_ERROR, 1)
            self.marker(86400, history.ORIGIN_WAKE)
            self.event(86400, 50, hidpp.CHARGING_ERROR, 1)
            self.asleep(86500)
            for i in range(history.UNSAVED_ROWS - 3):
                self.event(86600 + i * 20, 49 - i % 2)
        self.at(650000)
        self.assertEqual(self.recorder.summary(KEY)["lastError"], START + 86400)

    def testAFullQueueKeepsARepeatAfterASleep(self):
        with self.failOpening():
            self.event(0, 50)
            self.asleep(10)
            self.event(20, 50)
            self.asleep(30)
            for i in range(history.UNSAVED_ROWS - 3):
                self.event(40 + i * 20, 49 - i % 2)
        entry = self.recorder.entries[KEY]
        self.assertEqual(len(entry.unsavedRows), history.UNSAVED_ROWS)
        # the repeat starts the time awake after the sleep, so the rest of the outage goes in as a gap instead
        self.assertEqual([(row.at - START, row.origin) for row in entry.unsavedRows[:4]], [(0, history.ORIGIN_EVENT), (10, history.ORIGIN_ASLEEP), (20, history.ORIGIN_EVENT), (30, history.ORIGIN_ASLEEP)])
        self.assertEqual(entry.unsavedRows[-1].origin, history.ORIGIN_GAP)

    def testAFullQueueKeepsAChargingRepeatAfterAWake(self):
        with self.failOpening():
            self.event(0, 50, 1, 1)
            self.marker(10, history.ORIGIN_WAKE)
            self.event(10, 50, 1, 1)
            self.asleep(30)
            for i in range(history.UNSAVED_ROWS - 3):
                self.event(40 + i * 20, 49 - i % 2)
        entry = self.recorder.entries[KEY]
        self.assertEqual(len(entry.unsavedRows), history.UNSAVED_ROWS)
        # the charging repeat counts towards its charge's share of slow reports
        self.assertEqual([(row.at - START, row.origin) for row in entry.unsavedRows[:4]], [(0, history.ORIGIN_EVENT), (10, history.ORIGIN_WAKE), (10, history.ORIGIN_EVENT), (30, history.ORIGIN_ASLEEP)])
        self.assertEqual(entry.unsavedRows[-1].origin, history.ORIGIN_GAP)

    def testARecorderWithNoHistoryQueuesNothing(self):
        self.recorder.stop()
        self.recorder = history.Recorder(None, self.clock, timers=False, monotonic=self.clock.monotonic)
        for i in range(5):
            self.event(i * 20, 50 - i % 2)
        self.assertEqual(self.recorder.entries[KEY].unsavedRows, [])

    def testAFullQueueSavesInOneLoadAndFailsQuickly(self):
        entry = self.queueChanges(history.UNSAVED_ROWS)
        self.assertEqual(len(entry.unsavedRows), history.UNSAVED_ROWS)
        track = entry.track
        self.clock.now = START + history.UNSAVED_ROWS * 20 + history.OPEN_RETRY_SECONDS
        self.failQuery(sqlite3.OperationalError("full"), "insert or replace into tracks")
        started = time.perf_counter()
        self.recorder.tick()
        failed = time.perf_counter() - started
        self.assertEqual(len(self.failedQueries), 1)
        self.assertEqual((len(entry.unsavedRows), entry.loaded), (history.UNSAVED_ROWS, False))
        # memory already took every row, so the failed save leaves its track as it was
        self.assertIs(entry.track, track)
        self.assertLess(failed, 1.0)
        self.clock.now += history.OPEN_RETRY_SECONDS
        started = time.perf_counter()
        self.recorder.tick()
        saved = time.perf_counter() - started
        self.assertEqual((entry.unsavedRows, entry.loaded), ([], True))
        self.assertEqual(len([row for row in self.rows() if row[1] in history.READING_ORIGINS]), history.UNSAVED_ROWS)
        self.assertLess(saved, 1.0)

    def testANewMouseSavedAfterAnOutageIsFirstSeenAtItsFirstQueuedRow(self):
        with self.failOpening():
            self.event(0, 40)
            self.event(600, 38)
        self.at(1300)
        self.assertEqual(self.recorder.entries[KEY].unsavedRows, [])
        self.assertEqual(self.recorder.summary(KEY)["firstSeen"], START)

    def testAQueuePastTheCapSavesTheReadingThatLoadsIt(self):
        entry = self.queueChanges(history.UNSAVED_ROWS + 1)
        self.event(22000, 40, 1, 1)
        self.assertEqual(entry.unsavedRows, [])
        self.assertEqual([row[:3] for row in self.rows()][-2:], [((history.UNSAVED_ROWS - 1) * 20, history.ORIGIN_GAP, None), (22000, history.ORIGIN_EVENT, 40)])

    def testAQueuePastTheCapSavesOnTheTimerAndTheTickGoesOn(self):
        entry = self.queueChanges(history.UNSAVED_ROWS + 1)
        self.clock.now = START + 22000
        self.recorder.addReading(OTHER, battery(70), history.ORIGIN_EVENT, at=START + 22000)
        self.at(22000 + history.WAKE_SET_SECONDS)
        self.assertEqual(entry.unsavedRows, [])
        self.assertEqual(self.recorder.entries[OTHER].pending, [])
        self.assertEqual(self.rows()[-1][:3], (22000, history.ORIGIN_EVENT, 70))
        self.assertEqual(len([row for row in self.rows() if row[1] in history.READING_ORIGINS]), history.UNSAVED_ROWS)

    def testAFailedQueueSaveLeavesMemoryAsItWas(self):
        entry = self.queueChanges(3)
        track = entry.track
        self.clock.now = START + 40 + history.OPEN_RETRY_SECONDS + history.WAKE_SET_SECONDS
        self.failQuery(sqlite3.OperationalError("full"), "insert into readings")
        self.recorder.tick()
        self.assertEqual(len(self.failedQueries), 1)
        self.assertIs(entry.track, track)
        self.assertEqual((entry.track.last.at, entry.track.last.percent, entry.loaded, entry.queueFailed), (START + 40, 50, False, True))

    def testAFailedQueueSaveWaitsForTheRetryBeforeLoadingAgain(self):
        self.event(0, 51)
        with mock.patch.object(history.DbWriter, "saveTrack", side_effect=sqlite3.OperationalError("full")) as saveTrack:
            self.flapCharging(10, 100)
        self.assertEqual(saveTrack.call_count, 2)
        self.at(12 + history.OPEN_RETRY_SECONDS)
        self.assertEqual(self.recorder.entries[KEY].unsavedRows, [])
        self.assertEqual(self.rows()[-1][:4], (10, history.ORIGIN_EVENT, 50, 0))

    def testAClearAfterAPartialLoadWaitsOnAHeldLockOnce(self):
        self.seed(history.SOURCE_HIDPP)
        with self.db() as db:
            db.execute("update mice set reportsItselfSince = ?", (START - 600,))
        with self.locked():
            self.recorder.setWakeSupport(KEY, True)
            self.marker(1000, history.ORIGIN_GAP)
            self.event(1000, 59, origin=history.ORIGIN_READ)
            entry = self.recorder.entries[KEY]
            self.assertEqual((entry.mouseId, entry.loaded), (1, False))
            with mock.patch.object(self.recorder, "load", wraps=self.recorder.load) as load:
                self.event(1200, 55, origin=history.ORIGIN_READ)
            self.assertEqual(load.call_count, 1)
        self.at(1300 + history.OPEN_RETRY_SECONDS)
        self.assertFalse(self.recorder.reportsItself(KEY))
        with self.db() as db:
            self.assertEqual(db.execute("select reportsItselfSince, wakeSupport from mice").fetchone(), (None, 1))

    def testAMouseRemovedBeforeItsFirstLoadKeepsItsQueue(self):
        entry = self.queueChanges(3)
        self.assertIsNone(entry.mouseId)
        self.marker(80, history.ORIGIN_GAP)
        self.recorder.forget(KEY)
        self.at(700)
        self.assertEqual([row[:3] for row in self.rows()], [(0, history.ORIGIN_EVENT, 50), (20, history.ORIGIN_EVENT, 49), (40, history.ORIGIN_EVENT, 50), (80, history.ORIGIN_GAP, None)])
        self.assertNotIn(KEY, self.recorder.entries)
        self.assertFalse(self.recorder.watching())

    def testAMouseBackBeforeItsQueueSavesStays(self):
        self.queueChanges(3)
        # a mouse that stays gone saves in the same retry, so only the returning one is kept
        with self.failOpening():
            self.event(50, 70, key=OTHER)
            self.marker(80, history.ORIGIN_GAP)
            self.marker(80, history.ORIGIN_GAP, key=OTHER)
            self.recorder.forget(KEY)
            self.recorder.forget(OTHER)
            self.event(90, 50)
        self.at(700)
        self.assertEqual((KEY in self.recorder.entries, OTHER in self.recorder.entries), (True, False))
        self.assertEqual(self.rows()[-1][:3], (90, history.ORIGIN_EVENT, 50))
        with self.db() as db:
            gone = db.execute("select readings.at - ?, readings.origin, readings.percent from readings join mice on mice.id = readings.mouseId where mice.key = ? order by readings.at, readings.seq", (START, OTHER)).fetchall()
        self.assertEqual(gone, [(50, history.ORIGIN_EVENT, 70), (80, history.ORIGIN_GAP, None)])

    def removeFromBothSources(self, order):
        # UPower's reading is older than HID++'s, so it never takes the key, and the gap waits to save
        self.event(0, 50)
        self.upower(10, 48)
        self.event(20, 49)
        self.failQuery(sqlite3.OperationalError("full"), "insert into readings")
        self.marker(80, history.ORIGIN_GAP)
        for step in order:
            if (step == "save"):
                self.at(700)
                self.assertEqual(self.rows()[-1][:2], (80, history.ORIGIN_GAP))
            elif (step == history.SOURCE_UPOWER):
                self.recorder.addMarker(KEY, history.ORIGIN_GAP, source=history.SOURCE_UPOWER)
                self.recorder.forget(KEY, history.SOURCE_UPOWER)
            elif (step == "upowerWithNoGap"):
                # with no marker to admit, only forget's own cleanup can drop the entry
                self.recorder.forget(KEY, history.SOURCE_UPOWER)
            else:
                self.recorder.forget(KEY)
        self.at(2000)
        self.assertNotIn(KEY, self.recorder.sources)
        self.assertNotIn(KEY, self.recorder.entries)
        self.assertFalse(self.recorder.watching())

    def testAMouseRemovedFromUPowerAfterItsQueueSavesGoes(self):
        self.removeFromBothSources([history.SOURCE_HIDPP, "save", history.SOURCE_UPOWER])

    def testAMouseRemovedFromUPowerBeforeItsQueueSavesGoes(self):
        self.removeFromBothSources([history.SOURCE_HIDPP, history.SOURCE_UPOWER, "save"])

    def testAMouseRemovedFromUPowerFirstGoesOnceItsQueueSaves(self):
        self.removeFromBothSources([history.SOURCE_UPOWER, history.SOURCE_HIDPP, "save"])

    def testAMouseRemovedFromUPowerWithNoGapAfterItsQueueSavesGoes(self):
        self.removeFromBothSources([history.SOURCE_HIDPP, "save", "upowerWithNoGap"])

    def testAStopSavesTheQueueOnceTheHistoryTakesSavesAgain(self):
        self.upower(0, 50)
        with self.locked():
            self.upower(60, 51, 1)
            self.upower(90, 52, 1)
            self.upower(120, 53)
            self.assertTrue(self.recorder.entries[KEY].unsavedRows)
        self.recorder.stop()
        self.assertEqual([row[1:4] for row in self.rows() if row[1] in history.READING_ORIGINS], [(history.ORIGIN_UPOWER, 50, 0), (history.ORIGIN_UPOWER, 51, 1), (history.ORIGIN_UPOWER, 52, 1), (history.ORIGIN_UPOWER, 53, 0)])
        self.assertNotIn("before the service stopped", self.errors.getvalue())

    def testAStopThatCantSaveTheQueueSaysWhatItLost(self):
        self.event(0, 50)
        with self.failOpening():
            self.event(60, 49)
            self.event(120, 48)
            self.recorder.stop()
        self.assertIn("Mouse " + KEY + " lost 2 rows the history didn't take before the service stopped", self.errors.getvalue())

    def queueBehindAStartupLock(self, opens):
        # the lock is gone before the first reading, while the store still waits out its retry of the open or the catch up
        if (opens):
            self.assertTrue(self.recorder.available())
            self.recorder.stop()
            self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)
        else:
            legacy(self.folder, [])
        with self.locked():
            self.assertEqual(self.recorder.available(), opens)
        self.assertEqual(self.recorder.store.isOpen(), opens)
        self.upower(65, 50)
        self.upower(90, 51, 1)
        self.upower(120, 52)
        self.assertEqual(len(self.recorder.entries[KEY].unsavedRows), 3)

    def uPowerReadings(self):
        return [row[2] for row in self.rows() if row[1] == history.ORIGIN_UPOWER]

    def testAHandoverAfterAStartupLockSavesTheQueue(self):
        self.queueBehindAStartupLock(False)
        self.event(180, 53)
        self.assertEqual(self.uPowerReadings(), [50, 51, 52])
        self.assertNotIn(" lost ", self.errors.getvalue())

    def testAStopAfterAStartupLockSavesTheQueue(self):
        self.queueBehindAStartupLock(False)
        self.recorder.stop()
        self.assertEqual(self.uPowerReadings(), [50, 51, 52])
        self.assertNotIn(" lost ", self.errors.getvalue())

    def testAStopAfterAStartupLockOnTheCatchUpSavesTheQueue(self):
        self.queueBehindAStartupLock(True)
        self.recorder.stop()
        self.assertEqual(self.uPowerReadings(), [50, 51, 52])
        self.assertNotIn(" lost ", self.errors.getvalue())

    def testAFailedOpenAtAHandoverKeepsAnotherMousesRetry(self):
        with self.failOpening():
            self.event(0, 80, key=OTHER)
            self.upower(65, 50)
            retry = self.recorder.store.retryAt()
            self.event(590, 51)
            self.assertEqual(self.recorder.store.retryAt(), retry)
        self.at(retry)
        self.assertTrue(self.recorder.store.canSave())
        self.assertEqual(self.recorder.entries[OTHER].unsavedRows, [])

    def testAFailedCatchUpAtAHandoverKeepsAnotherMousesRetry(self):
        self.assertTrue(self.recorder.available())
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)
        with self.locked():
            self.assertTrue(self.recorder.available())
            self.assertFalse(self.recorder.store.canSave())
            self.event(0, 80, key=OTHER)
            self.upower(65, 50)
            retry = self.recorder.store.retryAt()
            self.event(590, 51)
            self.assertEqual(self.recorder.store.retryAt(), retry)
        self.at(retry)
        self.assertTrue(self.recorder.store.canSave())
        self.assertEqual(self.recorder.entries[OTHER].unsavedRows, [])

    def testAStopAfterCorruptionReopensWithTheFullCheck(self):
        self.event(0, 50)
        self.failQuery(corruption(), "insert into readings")
        self.event(60, 49)
        self.assertTrue(os.path.exists(os.path.join(self.folder, history.INTEGRITY_FLAG)))
        self.event(120, 48)
        checks = []
        realConnect = sqlite3.connect

        class Watched:
            def __init__(self, real):
                self.real = real

            def execute(self, sql, *args):
                checks.append(sql)
                return self.real.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self.real, name)
        with mock.patch.object(sqlite3, "connect", lambda *args, **kwargs: Watched(realConnect(*args, **kwargs))):
            self.recorder.stop()
        self.assertIn("pragma integrity_check", checks)
        self.assertEqual([row[2] for row in self.rows() if row[1] == history.ORIGIN_EVENT], [50, 49, 48])

    def testALaterWakeLookupLeavesAnEarlierRiseOutOfTheCharges(self):
        with self.failOpening():
            self.recorder.setWakeSupport(KEY, None)
            self.event(0, 40, origin=history.ORIGIN_READ)
            self.event(600, 42)
        self.clock.now = START + 602 + history.OPEN_RETRY_SECONDS
        self.recorder.setWakeSupport(KEY, True)
        self.assertEqual(self.recorder.entries[KEY].unsavedRows, [])
        self.assertEqual([session[0] for session in self.sessions()], [history.DISCHARGE])

    def testAWakeLookupAnsweredBetweenQueuedDropsBreaksTheStepItSpans(self):
        with self.failOpening():
            self.recorder.setWakeSupport(KEY, None)
            self.event(0, 80)
            self.event(1800, 79)
            self.event(3600, 78)
            self.recorder.setWakeSupport(KEY, True)
            self.event(5400, 77)
            self.event(7200, 76)
        self.at(7200 + history.WAKE_SET_SECONDS + history.OPEN_RETRY_SECONDS)
        self.assertEqual(self.recorder.entries[KEY].unsavedRows, [])
        # the step in progress when the lookup answered may hold a sleep nothing saw
        self.assertEqual([(s[3], s[4], s[6]) for s in self.steps()], [(80, 79, 0), (79, 78, 0), (78, 77, 0), (77, 76, 1)])

    def testAFlagThatFailedToSaveIsSavedOnTheRetryWaitAfterItsMouseLeaves(self):
        self.event(0, 80)
        with self.failOnce(sqlite3.OperationalError("database or disk is full")):
            self.recorder.setWakeSupport(KEY, True)
        self.recorder.forget(KEY)
        self.at(2 + history.OPEN_RETRY_SECONDS)
        with self.db() as db:
            self.assertEqual(db.execute("select wakeSupport from mice").fetchone()[0], 1)

    def testAHistoryThatCantOpenYetLeavesASavedHidppKeyToHidpp(self):
        self.event(0, 50)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, startupWait=60)

        def failing(*args, **kwargs):
            raise sqlite3.OperationalError("disk I/O error")
        self.clock.now = START + 10
        with mock.patch.object(sqlite3, "connect", failing):
            self.recorder.addReading(KEY, battery(49), history.ORIGIN_UPOWER, source=history.SOURCE_UPOWER, at=START + 10)
        entry = self.recorder.entries[KEY]
        # a history that isn't open may still call the key HID++'s, so the reading is kept through the startup wait, and the HID++ search finds the mouse before the end
        self.assertEqual((entry.source, entry.pending), (None, []))
        self.event(30, 50)
        self.clock.now = START + 10 + history.OPEN_RETRY_SECONDS
        self.recorder.addReading(KEY, battery(48), history.ORIGIN_UPOWER, source=history.SOURCE_UPOWER, at=START + 10 + history.OPEN_RETRY_SECONDS)
        self.at(1300)
        self.assertEqual(([row[2] for row in self.rows()], entry.source), ([50, None, None, 50], history.SOURCE_HIDPP))
        self.assertNotIn(history.ORIGIN_UPOWER, [row[1] for row in self.rows()])

    def testAHistoryThatNeverOpensLetsUPowerHaveTheKey(self):
        self.recorder.store.tooNew = True
        self.recorder.addReading("9a1b2c3d", battery(70), history.ORIGIN_UPOWER, source=history.SOURCE_UPOWER, at=START)
        self.assertEqual(self.recorder.entries["9a1b2c3d"].source, history.SOURCE_UPOWER)

    def testAUPowerRowWaitingWhenLoadFindsAHidppKeyIsWritten(self):
        self.event(0, 50)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        self.recorder.addReading(KEY, battery(49), history.ORIGIN_UPOWER, source=history.SOURCE_UPOWER, at=START + 600)
        self.at(700)
        # load no longer gives the key to its saved source, so UPower's claim stands and its reading saves the new source
        self.assertEqual(([row[2] for row in self.rows()], self.recorder.entries[KEY].source), ([50, None, None, 49], history.SOURCE_UPOWER))
        with self.db() as db:
            self.assertEqual(db.execute("select source from mice").fetchone()[0], history.SOURCE_UPOWER)

    def testACorruptHidppLookupForAUPowerReadingMarksTheHistoryCorrupt(self):
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime, startupWait=60)
        self.failQuery(corruption())
        self.recorder.addReading("9a1b2c3d", battery(70), history.ORIGIN_UPOWER, source=history.SOURCE_UPOWER, at=START)
        self.assertIsNone(self.recorder.entries["9a1b2c3d"].source)
        self.assertFalse(self.recorder.store.isOpen())
        self.assertTrue(os.path.exists(os.path.join(self.folder, history.INTEGRITY_FLAG)))
        self.assertFalse(self.recorder.available())

    def testAReloadedVoltageOnlySessionEndsAtItsLastReading(self):
        self.event(0, None, power=None, millivolts=3900)
        self.event(400, None, power=None, millivolts=3850)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic)
        self.event(1200, None, charging=1, power=None, millivolts=4000)
        self.assertEqual([(s[0], s[1], s[2]) for s in self.sessions()], [(0, 0, 400), (1, 1200, None)])

    def testWithNoFolderTheRulesStillRunInMemory(self):
        recorder = history.Recorder(None, self.clock, timers=False, monotonic=self.clock.monotonic)
        recorder.setWakeSupport(KEY, True)
        recorder.addReading(KEY, battery(60), history.ORIGIN_EVENT, at=START)
        recorder.addReading(KEY, battery(59), history.ORIGIN_EVENT, at=START + 1000)
        self.clock.now = START + 1100
        recorder.tick()
        self.assertTrue(recorder.reportsItself(KEY))
        self.assertFalse(recorder.available())
        recorder.stop()



class RecoveryTests(RecorderCase):
    def kill(self):
        # a power loss or a SIGKILL ends the run with no stop, so nothing more is written, while every commit that returned is on the disk
        self.recorder.store.closeQuietly()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)

    def dayLevels(self):
        return [slot[1] for slot in self.recorder.levels(KEY, "day")["slots"]]

    def heartbeat(self):
        with self.db() as db:
            return db.execute("select at - ? from heartbeat", (START,)).fetchone()[0]

    def gaps(self):
        return [row[0] for row in self.rows() if row[1] == history.ORIGIN_GAP]

    def testAKilledRunLeavesAGapWhereItWasLastSeen(self):
        self.event(0, 80)
        self.at(5 * 60 + 10)
        self.kill()
        self.clock.now = START + 24 * 60 * 60
        self.assertTrue(self.recorder.available())
        # the day ends now and starts at the reading, so nothing is known from the heartbeat on
        self.assertEqual(set(self.dayLevels()), {None})
        self.assertEqual(self.gaps(), [5 * 60 + 10])

    def testAKilledRunGapsAfterAReadingNewerThanItsHeartbeat(self):
        self.event(0, 80)
        self.event(100, 79)
        self.kill()
        self.clock.now = START + 5000
        self.assertTrue(self.recorder.available())
        self.assertEqual(self.gaps(), [100])

    def testAHeartbeatFromAClockThatWasAheadPutsTheGapNoLaterThanNow(self):
        self.event(0, 80)
        self.clock.jump(2 * 60 * 60)
        self.at(2 * 60 * 60 + 400)
        self.assertEqual(self.heartbeat(), 2 * 60 * 60 + 400)
        self.kill()
        # the clock was set right before the next start
        self.clock.jump(-2 * 60 * 60)
        self.at(450)
        self.assertTrue(self.recorder.available())
        self.event(500, 79)
        self.assertIn((450, history.ORIGIN_GAP, None, None, None), self.rows())
        # the run before the kill moved its reading with the clock, and no run saw the clock set back, so only the new reading comes after the gap
        self.assertEqual([row[:3] for row in self.rows() if row[0] >= 450][:3], [(450, history.ORIGIN_GAP, None), (500, history.ORIGIN_GAP, None), (500, history.ORIGIN_EVENT, 79)])

    def testAMouseWhoseLastRowIsAGapGetsNoOther(self):
        self.event(0, 80)
        self.marker(100, history.ORIGIN_GAP)
        self.at(1000)
        self.kill()
        self.clock.now = START + 5000
        self.assertTrue(self.recorder.available())
        self.assertEqual(self.gaps(), [100])

    def testTwoKillsInARowAddOneGap(self):
        self.event(0, 80)
        self.kill()
        self.clock.now = START + 5000
        self.assertTrue(self.recorder.available())
        self.kill()
        self.clock.now = START + 9000
        self.assertTrue(self.recorder.available())
        self.assertEqual(len(self.gaps()), 1)

    def testAHistoryFromBeforeTheHeartbeatOpensWithTodaysGap(self):
        self.event(0, 80)
        self.recorder.stop()
        with self.db() as db:
            db.execute("drop table heartbeat")
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)
        self.clock.now = START + 5000
        self.assertTrue(self.recorder.available())
        self.assertEqual(self.gaps(), [])
        with self.db() as db:
            self.assertEqual(db.execute("pragma user_version").fetchone()[0], 1)
        self.assertEqual(self.heartbeat(), 5000)
        self.event(6000, 79)
        self.assertEqual(self.rows()[-2:], [(6000, history.ORIGIN_GAP, None, None, None), (6000, history.ORIGIN_EVENT, 79, 0, 0)])

    def testTheHeartbeatIsSavedAtMostEveryFiveMinutes(self):
        self.event(0, 80)
        opened = self.heartbeat()
        self.at(5 * 60)
        self.assertEqual(self.heartbeat(), opened)
        self.at(opened + 5 * 60)
        self.assertEqual(self.heartbeat(), opened + 5 * 60)
        self.at(opened + 5 * 60 + 100)
        self.assertEqual(self.heartbeat(), opened + 5 * 60)

    def testNoHeartbeatIsSavedWithoutAMouse(self):
        self.assertTrue(self.recorder.available())
        self.at(60 * 60)
        self.recorder.stop()
        self.assertEqual(self.heartbeat(), 0)

    def testAHeartbeatThatCantBeSavedLeavesTheReadingsAlone(self):
        self.event(0, 80)
        self.failQuery(sqlite3.OperationalError("database or disk is full"), "into heartbeat")
        self.at(400)
        self.assertIn("Couldn't save to the history: database or disk is full", self.errors.getvalue())
        self.event(500, 79)
        self.assertEqual(self.rows()[-1], (500, history.ORIGIN_EVENT, 79, 0, 0))

    def testAHistoryThatCantSaveAsItOpensStillOpensForReading(self):
        self.event(0, 80)
        self.kill()
        real = sqlite3.connect

        class FailingDb:
            def __init__(self, db):
                self.db = db

            def execute(self, sql, *args):
                if ("heartbeat" in sql):
                    raise sqlite3.OperationalError("attempt to write a readonly database")
                return self.db.execute(sql, *args)

            def close(self):
                self.db.close()
        with mock.patch.object(sqlite3, "connect", lambda *args, **kwargs: FailingDb(real(*args, **kwargs))):
            self.assertTrue(self.recorder.available())
        self.assertIn("Couldn't save to the history: attempt to write a readonly database", self.errors.getvalue())
        self.assertEqual(self.recorder.summary(KEY)["name"], "PRO X3 SUPERSTRIKE")

    def testARecoveryALockHeldUpGoesInOnceTheLockIsGone(self):
        # another process held the file through the open a day later and then let go, while a second mouse kept the run watched
        self.event(0, 80)
        self.at(5 * 60 + 10)
        self.kill()
        day = 24 * 60 * 60
        self.clock.now = START + day
        with self.locked():
            self.assertTrue(self.recorder.available())
        self.event(day + 100, 60, key=OTHER)
        for seconds in range(day + 300, day + 3600, 300):
            self.at(seconds)
        self.assertEqual(self.gaps(), [5 * 60 + 10])
        self.assertEqual(set(self.dayLevels()), {None})
        self.assertEqual(self.heartbeat(), seconds)
        self.assertIn((day + 100, history.ORIGIN_EVENT, 60, 0, 0), self.rows())

    def testAMouseThatComesBackWhileTheRecoveryWaitsKeepsItsLevelAfterTheGap(self):
        self.event(0, 80)
        self.at(5 * 60 + 10)
        self.kill()
        self.clock.now = START + 5000
        with self.locked():
            self.assertTrue(self.recorder.available())
        self.event(5100, 70)
        self.at(5000 + history.OPEN_RETRY_SECONDS)
        # a row saved before the recovery's gap would have the gap put after it, which would hide the level the mouse came back at
        self.assertEqual([row[:3] for row in self.rows()], [(0, history.ORIGIN_EVENT, 80), (310, history.ORIGIN_GAP, None), (5100, history.ORIGIN_GAP, None), (5100, history.ORIGIN_EVENT, 70)])
        self.assertEqual(self.recorder.summary(KEY)["recent"][-1][1], 70)

    def testAHeartbeatTableALockHeldUpIsMadeOnceTheLockIsGone(self):
        self.event(0, 80)
        self.recorder.stop()
        with self.db() as db:
            db.execute("drop table heartbeat")
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)
        self.clock.now = START + 5000
        with self.locked():
            self.assertTrue(self.recorder.available())
        self.event(5100, 79)
        for seconds in range(5300, 5000 + 4 * 3600, 300):
            self.at(seconds)
        self.assertEqual(self.heartbeat(), seconds)
        self.assertEqual(self.rows()[-2:], [(5100, history.ORIGIN_GAP, None, None, None), (5100, history.ORIGIN_EVENT, 79, 0, 0)])
        self.assertEqual(self.errors.getvalue().splitlines(), ["Couldn't save to the history: SQLITE_BUSY", "The history is saving again"])

    def testCorruptionFoundRetryingTheRecoveryClosesTheHistory(self):
        self.event(0, 80)
        self.kill()
        real = sqlite3.connect
        errors = [sqlite3.OperationalError("database is locked"), corruption()]

        class FailingDb:
            def __init__(self, db):
                self.db = db

            def execute(self, sql, *args):
                if ("heartbeat" in sql and errors):
                    raise errors.pop(0)
                return self.db.execute(sql, *args)

            def close(self):
                self.db.close()
        with mock.patch.object(sqlite3, "connect", lambda *args, **kwargs: FailingDb(real(*args, **kwargs))):
            self.clock.now = START + 100
            self.assertTrue(self.recorder.available())
            self.at(100 + history.OPEN_RETRY_SECONDS)
        self.assertFalse(self.recorder.store.isOpen())
        self.assertTrue(os.path.exists(os.path.join(self.folder, history.INTEGRITY_FLAG)))
        self.assertIn("The history is corrupt", self.errors.getvalue())

    def testASigkilledRecorderKeepsItsCommitsAndGetsItsGap(self):
        # a real recorder in its own process saves three readings, starts a fourth transaction, and is killed before it commits, so SQLite never closes the file
        script = "\n".join((
            "import os, signal, sys, time",
            "sys.path.insert(0, sys.argv[2])",
            "import history, hidpp",
            "recorder = history.Recorder(sys.argv[1], timers=False)",
            "start = time.monotonic() - 100",
            "for index, percent in enumerate((80, 79, 78)):",
            "    recorder.addReading(sys.argv[3], hidpp.BatteryReading(percent, 0, None, None, 0), history.ORIGIN_EVENT, name='PRO X3 SUPERSTRIKE', at=time.time() - 100 + 20 * index, arrived=start + 20 * index)",
            "    recorder.tick()",
            "db = recorder.store.db",
            "db.execute('begin immediate')",
            "db.execute('insert into readings (mouseId, at, seq, percent, charging, power, origin) values (1, ?, 0, 11, 0, 0, 0)', (int(time.time()),))",
            "os.kill(os.getpid(), signal.SIGKILL)",
        ))
        source = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
        started = int(time.time())
        result = subprocess.run([sys.executable, "-c", script, self.folder, source, KEY], capture_output=True, timeout=60, env=dict(os.environ, QT_QPA_PLATFORM="offscreen"))
        self.assertEqual(result.returncode, -signal.SIGKILL, result.stderr)
        path = os.path.join(self.folder, history.FILE_NAME)
        self.assertGreater(os.path.getsize(path + "-wal"), 0)
        recorder = history.Recorder(self.folder, timers=False)
        try:
            self.assertTrue(recorder.available())
            rows = recorder.store.db.execute("select at, origin, percent from readings order by at, seq").fetchall()
        finally:
            recorder.stop()
        self.assertEqual([row[1:] for row in rows], [(history.ORIGIN_EVENT, 80), (history.ORIGIN_EVENT, 79), (history.ORIGIN_EVENT, 78), (history.ORIGIN_GAP, None)])
        # the gap goes where the killed run was last seen, which is its open, since that came after its readings
        self.assertGreaterEqual(rows[-1][0], started)
        self.assertLessEqual(rows[-1][0], int(time.time()))
        self.assertEqual([name for name in os.listdir(self.folder) if ".broken-" in name], [])
        self.assertNotIn("corrupt", self.errors.getvalue())

    def testACleanStopLeavesAUPowerMouseAGapAtTheStop(self):
        # the UPower history writes no gap row when the service stops, so the next start puts one where the last run stopped
        self.recorder.addReading(KEY, battery(80), history.ORIGIN_UPOWER, source=history.SOURCE_UPOWER, at=START)
        self.at(2)
        self.at(1000)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)
        self.clock.now = START + 9000
        self.assertTrue(self.recorder.available())
        self.assertEqual([row[:2] for row in self.rows()], [(0, history.ORIGIN_UPOWER), (1000, history.ORIGIN_GAP)])


class RebuildTests(RecorderCase):
    def setUp(self):
        super().setUp()
        self.recorder.setWakeSupport(KEY, True)

    def reopen(self):
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)
        self.assertTrue(self.recorder.ready())

    def record(self):
        # a discharge with steps, a rest that rebounds, a charge the mouse reported, and a discharge left open
        self.event(0, 60)
        self.event(1200, 59)
        self.event(2400, 58)
        self.marker(3000, history.ORIGIN_ASLEEP)
        self.marker(9000, history.ORIGIN_WAKE)
        self.event(9001, 63)
        self.event(9300, 60)
        self.event(9600, 57)
        self.event(12000, 57, charging=1)
        self.event(13000, 70, charging=1)
        self.event(14000, 100, charging=3)
        self.event(15000, 99)
        self.event(16200, 98)

    def tracks(self):
        # the session a row points at goes by its start, since the live and the upgraded histories are recorded apart and their ids needn't match
        with self.db() as db:
            return db.execute("select sessions.kind, sessions.startAt - ?, tracks.readingCount, at - ?, origin, percent, lastPower, lastPercent, lowest, powers from tracks join sessions on sessions.id = tracks.session", (START, START)).fetchall()

    def stepsBySession(self):
        with self.db() as db:
            return db.execute("select steps.kind, at - ?, round(minutesPerPercent, 3), fromPercent, toPercent, steps.power, unbroken, sessions.startAt - ? from steps join sessions on sessions.id = steps.session order by at, seq", (START, START)).fetchall()

    def sessionIds(self):
        with self.db() as db:
            return db.execute("select id, kind, startAt - ? from sessions order by id", (START,)).fetchall()

    def rebuiltMatches(self):
        sessions, steps, tracks, ids = self.sessions(), self.stepsBySession(), self.tracks(), self.sessionIds()
        with self.db() as db:
            db.execute("delete from rules")
        self.reopen()
        self.assertEqual(self.rulesVersion(), history.RULES_VERSION)
        self.assertEqual(self.sessionIds(), ids)
        self.assertEqual(self.sessions(), sessions)
        self.assertEqual(self.stepsBySession(), steps)
        self.assertEqual(self.tracks(), tracks)
        return sessions

    @contextlib.contextmanager
    def underOldRules(self):
        # 1.2.5 saved every rise of 5 across a rest as a charge and never took one back
        with mock.patch.object(history, "REBOUND_SECONDS", -1), mock.patch.object(history, "COARSE_CHARGE_RISE", history.CHARGE_RISE):
            yield

    def oldRules(self, version=0):
        # an older release saved a charge the current rules don't, and knew no rules version
        with self.underOldRules():
            self.record()
        with self.db() as db:
            db.execute("delete from rules")
            if (version):
                db.execute("insert into rules (id, version) values (0, ?)", (version,))

    def startOver(self):
        self.recorder.stop()
        shutil.rmtree(self.folder)
        self.folder = tempfile.mkdtemp()
        self.clock = Clock()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)
        self.recorder.setWakeSupport(KEY, True)

    def rebuiltLikeTheLiveRules(self, script):
        # the same readings saved under the current rules and under 1.2.5's, whose rebuild has to come out as the current rules saved them
        script()
        live = (self.sessions(), self.stepsBySession(), self.tracks())
        self.startOver()
        with self.underOldRules():
            script()
        old = self.sessions()
        oldIds = self.sessionIds()
        with self.db() as db:
            db.execute("delete from rules")
        self.reopen()
        self.assertEqual(self.sessions(), live[0])
        self.assertEqual(self.stepsBySession(), live[1])
        self.assertEqual(self.tracks(), live[2])
        # every session left is one the old history saved, under its own id
        self.assertLessEqual(set(self.sessionIds()), set(oldIds))
        return old, live[0]

    def rulesVersion(self):
        with self.db() as db:
            found = db.execute("select version from rules where id = 0").fetchone()
        return None if found is None else found[0]

    def testANewHistoryStartsOnTheCurrentRules(self):
        self.event(0, 60)
        self.assertEqual(self.rulesVersion(), history.RULES_VERSION)
        self.assertFalse(os.path.exists(os.path.join(self.folder, history.rebuildBackup())))

    def testRebuildingGivesBackWhatTheCurrentRulesSaved(self):
        self.record()
        self.assertTrue(self.stepsBySession())
        self.rebuiltMatches()

    def testACoarseMouseLoadedAgainIsRebuiltAsTheLiveRulesSawIt(self):
        # the load after the restart finds only steps of 5 among its newest readings, so a rise of 5 across the rest is no charge, although an older reading was off a step
        with mock.patch.object(history, "COARSE_READINGS", 3):
            self.event(0, 57)
            self.event(1200, 55)
            self.event(2400, 50)
            self.event(3600, 45)
            self.reopen()
            self.marker(4000, history.ORIGIN_ASLEEP)
            self.marker(9000, history.ORIGIN_WAKE)
            self.event(9001, 50)
            self.event(16200, 45)
            sessions = self.rebuiltMatches()
        self.assertEqual([s[0] for s in sessions], [history.DISCHARGE])

    def testARestartBeforeTheFallKeepsTheChargeLiveAndInTheRebuild(self):
        # a restart forgets a rise still waiting to turn out a rebound, which a load later in the same run takes back from the last commit, and the restart drops the drop in progress, so the saved drops can't show the fall either
        def script():
            self.event(0, 41)
            self.marker(600, history.ORIGIN_ASLEEP)
            self.marker(9000, history.ORIGIN_WAKE)
            self.event(9001, 47)
            self.reopen()
            self.event(9100, 45)
            self.event(9400, 41)

        old, live = self.rebuiltLikeTheLiveRules(script)
        self.assertEqual([s[0] for s in live], [history.DISCHARGE, history.CHARGE, history.DISCHARGE])
        self.assertEqual(old, live)

    def testALinkComingBackKeepsARiseWaitingLiveButNotInTheRebuild(self):
        # a link up writes its wake, the battery event of the same wake, and then the gap row, which the rise waits through live while the drop from it goes with the gap
        def script():
            self.event(0, 41)
            self.marker(600, history.ORIGIN_ASLEEP)
            self.marker(9000, history.ORIGIN_WAKE)
            self.clock.now = START + 9001
            self.recorder.addReading(KEY, battery(47, 0, 0), history.ORIGIN_EVENT, at=START + 9001)
            self.marker(9001, history.ORIGIN_GAP)
            self.event(9100, 43)

        script()
        self.assertEqual([(s[0], s[1], s[2]) for s in self.sessions()], [(history.DISCHARGE, 0, None)])
        self.startOver()
        with self.underOldRules():
            script()
        old = self.sessions()
        self.assertEqual([s[0] for s in old], [history.DISCHARGE, history.CHARGE, history.DISCHARGE])
        with self.db() as db:
            db.execute("delete from rules")
        self.reopen()
        self.assertEqual(self.sessions(), old)

    def testALinkGapTellsACoarseMouseTheWayARestartDoes(self):
        # the newest readings are all in fives by the time the link comes back, so a rise of 5 across it is no charge, as after a restart
        with mock.patch.object(history, "COARSE_READINGS", 3):
            # the mouse loads again under the smaller count
            self.reopen()
            self.event(0, 57)
            self.event(1200, 55)
            self.event(2400, 50)
            self.event(3600, 45)
            self.marker(4000, history.ORIGIN_GAP)
            self.event(4001, 50)
            sessions = self.rebuiltMatches()
        self.assertEqual([s[0] for s in sessions], [history.DISCHARGE])

    def testARestartAfterARejoinedRiseMeasuresTheSameDropsAsTheRebuild(self):
        self.event(0, 60)
        self.event(1800, 59)
        self.marker(2000, history.ORIGIN_ASLEEP)
        self.marker(9000, history.ORIGIN_WAKE)
        self.event(9001, 65)
        self.event(9100, 62)
        self.reopen()
        self.event(9200, 58)
        self.event(9300, 57)
        self.event(9400, 56)
        self.assertIn((history.DISCHARGE, 9400, 57, 56), [(s[0], s[1], s[3], s[4]) for s in self.steps()])
        self.rebuiltMatches()

    def testDropsTakenWhileWakesWerentSeenStayUnmeasured(self):
        self.recorder.setWakeSupport(KEY, None)
        for index in range(6):
            self.event(1800 * index, 80 - index)
        self.recorder.setWakeSupport(KEY, True)
        self.assertEqual([s[6] for s in self.steps()], [0] * 5)
        self.rebuiltMatches()

    def testAUPowerMousesDropsBeforeItsFirstWakeStayUnmeasured(self):
        # UPower's watcher turns wake support on at the mouse's first wake, so the drops before it were taken while a sleep could pass unseen
        def upower(seconds, percent):
            self.clock.now = START + seconds
            self.recorder.addReading(OTHER, hidpp.BatteryReading(percent, 0), history.ORIGIN_UPOWER, source=history.SOURCE_UPOWER, at=START + seconds)
            self.at(seconds + history.WAKE_SET_SECONDS)

        for seconds, percent in ((0, 80), (1800, 79), (3600, 78)):
            upower(seconds, percent)
        self.clock.now = START + 4000
        self.recorder.addMarker(OTHER, history.ORIGIN_WAKE, source=history.SOURCE_UPOWER, at=START + 4000)
        self.recorder.setWakeSupport(OTHER, True, source=history.SOURCE_UPOWER)
        for seconds, percent in ((4001, 77), (5800, 76), (7600, 75)):
            upower(seconds, percent)
        self.assertEqual([(s[3], s[4], s[6]) for s in self.steps()], [(80, 79, 0), (79, 78, 0), (78, 77, 0), (77, 76, 0), (76, 75, 1)])
        self.rebuiltMatches()

    def testARiseTakenWhileWakesWerentSeenStaysOutOfTheCharges(self):
        self.recorder.setWakeSupport(KEY, None)
        self.event(0, 40)
        self.event(600, 42)
        self.recorder.setWakeSupport(KEY, True)
        sessions = self.rebuiltMatches()
        self.assertEqual([s[0] for s in sessions], [history.DISCHARGE])

    def testAChargeSavedBeforeTheClockWasSetBackKeepsItsOpenCharge(self):
        self.clock.jump(7200)
        self.event(7200, 50, charging=1, power=1)
        self.event(7800, 50, charging=0, power=0)
        self.reopen()
        self.clock.jump(-7800)
        self.event(600, 50, charging=1, power=2)
        with self.db() as db:
            self.assertEqual(db.execute("select kind from sessions where endAt is null").fetchall(), [(history.CHARGE,)])
        self.rebuiltMatches()

    def testAReadingSavedBeforeTheClockWasSetBackDoesntBecomeTheLastOne(self):
        # the rows sorted by date end on the reading from the boot whose clock was ahead, while the open discharge goes on from the one that came in last
        self.clock.jump(7200)
        self.event(7200, 50)
        self.reopen()
        self.clock.jump(-7200)
        self.event(600, 41)
        self.reopen()
        self.event(1200, 46)
        self.assertEqual(self.tracks()[0][3:6], (1200, history.ORIGIN_EVENT, 46))
        self.rebuiltMatches()

    def testAFallTheClockMixedWithAnotherSessionIsJudgedByItsOwnDropsAndNamesTheMouse(self):
        # after the clock was set back, a later discharge's readings sit between the first rise and the second one's fall, while each discharge's own drops still say whether it fell
        def script():
            self.event(0, 41)
            self.event(100, 60, key=OTHER)
            self.marker(600, history.ORIGIN_ASLEEP)
            self.marker(9000, history.ORIGIN_WAKE)
            self.event(9001, 47)
            self.event(9500, 46)
            self.reopen()
            self.clock.jump(1000)
            self.event(10600, 46)
            self.reopen()
            self.clock.jump(-1500)
            self.event(9300, 52)
            self.event(9400, 43)

        old, live = self.rebuiltLikeTheLiveRules(script)
        # the other mouse's discharge is the second session
        self.assertEqual([s[0] for s in old], [history.DISCHARGE, history.DISCHARGE, history.CHARGE, history.DISCHARGE, history.CHARGE, history.DISCHARGE])
        self.assertIn((history.CHARGE, 0, 9001, 41, 47, None, 0, 0, 0, 1), live)
        self.assertEqual([s[0] for s in live], [history.DISCHARGE, history.DISCHARGE, history.CHARGE, history.DISCHARGE])
        self.assertIn("took out 1 charge saved across a rest, from mouse " + KEY + " (1 charge), and", self.errors.getvalue())
        self.assertNotIn(OTHER, self.errors.getvalue())

    def testAReadingFromBeforeTheChargeCantTakeItOut(self):
        # the discharge before the rise has a reading dated after it from a boot whose clock was ahead, which the live rules never compared with the rise
        def script():
            self.event(10000, 40)
            self.reopen()
            self.event(6000, 41)
            self.marker(6500, history.ORIGIN_ASLEEP)
            self.marker(9000, history.ORIGIN_WAKE)
            self.event(9001, 47)
            self.event(12500, 47, power=2)

        old, live = self.rebuiltLikeTheLiveRules(script)
        self.assertEqual([s[0] for s in live], [history.DISCHARGE, history.CHARGE, history.DISCHARGE])
        self.assertEqual(old, live)

    def testAFallThatStartsAnotherDischargeKeepsTheCharge(self):
        # after the clock went back, a later discharge starts in the rise's own half hour on a lower reading, which the live rules never compared with the rise
        def script():
            self.event(6000, 41)
            self.marker(6500, history.ORIGIN_ASLEEP)
            self.marker(9000, history.ORIGIN_WAKE)
            self.event(9001, 47)
            self.event(9500, 46)
            self.reopen()
            self.event(8700, 52, charging=1, power=2)
            self.event(9400, 43)

        old, live = self.rebuiltLikeTheLiveRules(script)
        self.assertEqual([s[0] for s in live], [history.DISCHARGE, history.CHARGE, history.DISCHARGE, history.CHARGE, history.DISCHARGE])
        self.assertEqual(old, live)

    def testAFallTheNextSessionSavedInTheSameSecondKeepsTheCharge(self):
        # 48 starts a charge and 43 the discharge after it, both in the second the rise's own discharge last saved
        def script():
            self.event(0, 41)
            self.marker(600, history.ORIGIN_ASLEEP)
            self.marker(9000, history.ORIGIN_WAKE)
            self.event(9001, 47)
            self.clock.now = START + 9500
            for percent, power in ((46, 0), (48, 2), (43, 0)):
                self.recorder.addReading(KEY, battery(percent, power=power), history.ORIGIN_EVENT)
            self.at(9515)

        old, live = self.rebuiltLikeTheLiveRules(script)
        self.assertEqual([s[0] for s in live], [history.DISCHARGE, history.CHARGE, history.DISCHARGE, history.CHARGE, history.DISCHARGE])
        self.assertEqual(old, live)

    def testARiseWhoseDropsBreakAtACoarseStepStaysACharge(self):
        # the step of 5 after the second wake is no charge to the live rules, which then see the first rise fall back, while the drops of its discharge break at that step
        def script():
            self.event(0, 40)
            self.marker(600, history.ORIGIN_ASLEEP)
            self.marker(9000, history.ORIGIN_WAKE)
            self.event(9001, 50)
            self.marker(9150, history.ORIGIN_ASLEEP)
            self.marker(9300, history.ORIGIN_WAKE)
            self.event(9301, 55)
            self.event(9500, 45)

        script()
        self.assertEqual([s[0] for s in self.sessions()], [history.DISCHARGE])
        self.startOver()
        with self.underOldRules():
            script()
        old = self.sessions()
        self.assertEqual([s[0] for s in old], [history.DISCHARGE, history.CHARGE, history.DISCHARGE, history.CHARGE, history.DISCHARGE])
        with self.db() as db:
            db.execute("delete from rules")
        self.reopen()
        # only the step of 5 goes, and the discharge it split joins up
        self.assertEqual(self.sessions(), [old[0], old[1], (history.DISCHARGE, 9001, None, 50, None, 0, 3, 0, 0, 0)])

    def testARestartDatedInsideTheFallKeepsTheCharge(self):
        # the gap the restart wrote is dated among the fall's rows, and the saved dates can't say whether that run's drops are among the ones proving it
        def script():
            self.event(0, 41)
            self.marker(600, history.ORIGIN_ASLEEP)
            self.marker(9000, history.ORIGIN_WAKE)
            self.event(9001, 47)
            self.event(9100, 43)
            self.event(9200, 42)
            self.reopen()
            self.clock.jump(-150)
            self.event(9050, 42, power=2)

        script()
        self.assertEqual([s[0] for s in self.sessions()], [history.DISCHARGE])
        self.startOver()
        with self.underOldRules():
            script()
        old = self.sessions()
        self.assertEqual([s[0] for s in old], [history.DISCHARGE, history.CHARGE, history.DISCHARGE])
        with self.db() as db:
            db.execute("delete from rules")
        self.reopen()
        self.assertEqual(self.sessions(), old)
        self.assertNotIn("left as they were", self.errors.getvalue())

    def testARiseReadOnTheCableKeepsTheChargeLiveAndInTheRebuild(self):
        # a mouse can report full or its power byte on the cable at the rise, which is a charge even when the level falls back once it's off the cable
        def full():
            self.event(0, 94)
            self.marker(600, history.ORIGIN_GAP)
            self.event(9001, 100, charging=3, power=1)
            self.event(9200, 97)

        def powered():
            self.event(0, 42)
            self.event(1200, 41)
            self.marker(2000, history.ORIGIN_ASLEEP)
            self.marker(9000, history.ORIGIN_WAKE)
            self.event(9001, 47, power=1)
            self.event(9100, 43)
            self.event(9200, 42)

        for script in (full, powered):
            self.startOver()
            old, live = self.rebuiltLikeTheLiveRules(script)
            self.assertEqual([s[0] for s in live], [history.DISCHARGE, history.CHARGE, history.DISCHARGE])
            self.assertEqual(old, live)
        self.assertNotIn("left as they were", self.errors.getvalue())

    def testACoarseMouseFoundFullOnItsCableKeepsTheCharge(self):
        # topped up from 95 while nothing watched, so the rise of one step is all the readings show, and the cable says it was a charge
        def script(charging, power):
            self.event(0, 95)
            self.marker(600, history.ORIGIN_GAP)
            self.event(9001, 100, charging=charging, power=power)
            self.event(9200, 95)

        old, live = self.rebuiltLikeTheLiveRules(lambda: script(hidpp.CHARGING_FULL, 1))
        self.assertEqual([s[0] for s in live], [history.DISCHARGE, history.CHARGE, history.DISCHARGE])
        self.assertEqual(old, live)
        self.startOver()
        script(hidpp.CHARGING_DISCHARGING, 0)
        self.assertEqual([s[0] for s in self.sessions()], [history.DISCHARGE])

    def testARiseInTheFirstMinuteOfADischargeKeepsTheChargeAndNamesTheMouse(self):
        # live, the fall goes into the discharge the rise ended, which is still in its first minute, so it starts from the settled level, which its saved start can't show
        def script():
            self.event(0, 50)
            self.marker(5, history.ORIGIN_ASLEEP)
            self.marker(10, history.ORIGIN_WAKE)
            self.event(11, 57)
            self.event(30, 46)

        script()
        self.assertEqual([(s[0], s[3]) for s in self.sessions()], [(history.DISCHARGE, 46)])
        self.startOver()
        with self.underOldRules():
            script()
        old = self.sessions()
        self.assertEqual([s[0] for s in old], [history.DISCHARGE, history.CHARGE, history.DISCHARGE])
        with self.db() as db:
            db.execute("delete from rules")
        self.reopen()
        self.assertEqual(self.sessions(), old)
        self.assertIn("on mouse " + KEY + " (1 charge)", self.errors.getvalue())

    def testTheRebuildReadsEachMousesReadingsOnce(self):
        # a history of years has thousands of charges, and reading the rows around each one again took 20 s on 1200 of them
        def statements(rises):
            self.startOver()
            with self.underOldRules():
                self.event(0, 60)
                for index in range(rises):
                    start = 2000 + 10000 * index
                    self.marker(start, history.ORIGIN_ASLEEP)
                    self.marker(start + 6000, history.ORIGIN_WAKE)
                    self.event(start + 6001, 66)
                    self.event(start + 6100, 60)
            self.recorder.stop()
            db = sqlite3.connect(os.path.join(self.folder, history.FILE_NAME), isolation_level=None)
            seen = []
            try:
                db.set_trace_callback(seen.append)
                db.execute("begin")
                removed = history.rebuildMouse(db, 1)
                db.execute("rollback")
            finally:
                db.close()
            return removed, len([statement for statement in seen if "from readings" in statement])

        one = statements(1)
        four = statements(4)
        self.assertEqual((one[0], four[0]), ((1, 0), (4, 0)))
        self.assertEqual(four[1], one[1])

    def testAnOldHistoryLosesTheChargeTheCurrentRulesDontSave(self):
        old, live = self.rebuiltLikeTheLiveRules(self.record)
        self.assertEqual(len(old), len(live) + 2)
        self.assertIn("took out 1 charge saved across a rest, from mouse " + KEY + " (1 charge), and", self.errors.getvalue())

    def testARiseThatFellBackInAnOpenDischargeCarriesItsSavedState(self):
        def script():
            self.event(0, 60)
            self.event(1200, 59)
            self.marker(2000, history.ORIGIN_ASLEEP)
            self.marker(9000, history.ORIGIN_WAKE)
            self.event(9001, 65)
            self.event(9100, 62)
            self.event(9200, 61)

        old, live = self.rebuiltLikeTheLiveRules(script)
        self.assertEqual([s[0] for s in old], [history.DISCHARGE, history.CHARGE, history.DISCHARGE])
        self.assertEqual([(s[0], s[2], s[5], s[6]) for s in live], [(history.DISCHARGE, None, 0, 5)])

    def testRisesThatFellBackOneAfterAnotherAllJoinTheFirstDischarge(self):
        def script():
            self.event(0, 60)
            self.event(1800, 59)
            for start, high, low in ((3000, 65, 61), (12000, 67, 63)):
                self.marker(start, history.ORIGIN_ASLEEP)
                self.marker(start + 6000, history.ORIGIN_WAKE)
                self.event(start + 6001, high)
                self.event(start + 6100, low)
            for index, percent in enumerate(range(62, 56, -1)):
                self.event(20000 + 2000 * index, percent)

        old, live = self.rebuiltLikeTheLiveRules(script)
        self.assertEqual([s[0] for s in old], [history.DISCHARGE, history.CHARGE, history.DISCHARGE, history.CHARGE, history.DISCHARGE])
        self.assertEqual([s[0] for s in live], [history.DISCHARGE])
        # only the drops from below the first discharge's lowest of 59 stay measured
        self.assertEqual([(s[3], s[4], s[6]) for s in self.stepsBySession() if s[1] >= 22000], [(62, 61, 0), (61, 60, 0), (60, 59, 0), (59, 58, 0), (58, 57, 1)])

    def testARiseThatHoldsStaysAChargeInTheRebuild(self):
        # taken before the old rules change the constant
        late = 9001 + history.REBOUND_SECONDS + 1

        def script():
            self.event(0, 41)
            self.marker(600, history.ORIGIN_ASLEEP)
            self.marker(9000, history.ORIGIN_WAKE)
            self.event(9001, 47)
            self.event(9100, 46)
            self.event(late, 44)

        old, live = self.rebuiltLikeTheLiveRules(script)
        self.assertEqual(old, live)
        self.assertIn("took out 0 charges", self.errors.getvalue())

    def testAChargingCodeBeforeTheFallKeepsTheChargeInTheRebuild(self):
        def script():
            self.event(0, 41)
            self.marker(600, history.ORIGIN_ASLEEP)
            self.marker(9000, history.ORIGIN_WAKE)
            self.event(9001, 47)
            self.event(9100, 47, charging=1)
            self.event(9200, 40, charging=0)

        old, live = self.rebuiltLikeTheLiveRules(script)
        self.assertEqual(old, live)

    def testACoarseMousesRiseOfOneStepIsTakenOut(self):
        with mock.patch.object(history, "COARSE_READINGS", 3):
            def script():
                self.event(0, 50)
                self.event(1200, 45)
                self.marker(2000, history.ORIGIN_ASLEEP)
                self.marker(9000, history.ORIGIN_WAKE)
                self.event(9001, 50)
                self.event(16000, 45)

            old, live = self.rebuiltLikeTheLiveRules(script)
        self.assertEqual([s[0] for s in old], [history.DISCHARGE, history.CHARGE, history.DISCHARGE])
        self.assertEqual([s[0] for s in live], [history.DISCHARGE])

    def chargesKeptByTheRebuild(self):
        before = [sessionId for sessionId, kind, startAt in self.sessionIds() if kind == history.CHARGE]
        self.assertTrue(before)
        with self.db() as db:
            db.execute("delete from rules")
        self.reopen()
        self.assertEqual([sessionId for sessionId, kind, startAt in self.sessionIds() if kind == history.CHARGE], before)
        self.assertEqual(self.rulesVersion(), history.RULES_VERSION)

    def testAReadingFromALaterDischargeAmongTheRowsKeepsTheCharge(self):
        # after the clock was set back, a later discharge's reading sits among the rows of the one the rise started, which never fell back while the live rules watched it
        self.event(0, 41)
        self.marker(600, history.ORIGIN_ASLEEP)
        self.marker(9000, history.ORIGIN_WAKE)
        self.event(9001, 47)
        self.event(12000, 46)
        self.event(12000, 46, power=2)
        self.event(12500, 48, charging=1, power=2)
        self.reopen()
        self.event(9400, 43)
        self.chargesKeptByTheRebuild()
        self.startOver()
        self.event(0, 100)
        self.event(13000, 54)
        self.reopen()
        self.event(6000, 50)
        self.marker(7000, history.ORIGIN_ASLEEP)
        self.marker(9000, history.ORIGIN_WAKE)
        self.event(9001, 55)
        self.event(12000, 55, power=2)
        self.event(12500, 56, charging=1, power=2)
        self.reopen()
        self.event(5000, 40)
        self.chargesKeptByTheRebuild()
        self.assertIn("took out 0 charges", self.errors.getvalue())

    def testAReadingFromALaterDischargeDatedInsideTheRiseKeepsTheCharge(self):
        self.event(0, 41)
        self.marker(600, history.ORIGIN_ASLEEP)
        self.marker(9000, history.ORIGIN_WAKE)
        self.event(9001, 47)
        self.event(13000, 46)
        self.reopen()
        self.event(11200, 46, power=2)
        self.event(11500, 48, charging=1, power=2)
        self.reopen()
        self.event(9400, 43)
        self.chargesKeptByTheRebuild()

    def testNoStepIsLeftOnADeletedSession(self):
        # the joined discharge saved a step after the clock was set back, dated past the readings the rebuild finds for it
        with self.underOldRules():
            self.event(0, 41)
            self.marker(600, history.ORIGIN_ASLEEP)
            self.marker(9000, history.ORIGIN_WAKE)
            self.event(9001, 47)
            self.event(9100, 43)
            self.event(18000, 42)
            self.reopen()
            self.event(9500, 41)
            self.event(9500, 41, charging=1, power=2)
        with self.db() as db:
            db.execute("delete from rules")
        self.reopen()
        self.assertEqual(self.rulesVersion(), history.RULES_VERSION)
        self.assertEqual([kind for sessionId, kind, startAt in self.sessionIds()], [history.DISCHARGE, history.CHARGE])
        with self.db() as db:
            self.assertEqual(db.execute("select count(*) from steps where session not in (select id from sessions)").fetchone()[0], 0)
            self.assertIn((18000, 43, 42), db.execute("select at - ?, fromPercent, toPercent from steps", (START,)).fetchall())

    def testAClockSetBackInsideOneDischargeKeepsARiseThatHeld(self):
        # the discharge the rise started held past REBOUND_SECONDS, and its later readings were dated back inside them
        self.event(0, 41)
        self.marker(600, history.ORIGIN_ASLEEP)
        self.marker(9000, history.ORIGIN_WAKE)
        self.event(9001, 47)
        self.event(12000, 46)
        self.reopen()
        self.event(9400, 43)
        self.event(13000, 42)
        self.chargesKeptByTheRebuild()
        self.startOver()
        self.event(0, 41)
        self.marker(600, history.ORIGIN_ASLEEP)
        self.marker(9000, history.ORIGIN_WAKE)
        self.event(9001, 47)
        self.event(11200, 46)
        self.reopen()
        self.event(9400, 43)
        self.event(12000, 42)
        self.chargesKeptByTheRebuild()
        self.reopen()
        self.assertEqual([kind for sessionId, kind, startAt in self.sessionIds()], [history.DISCHARGE, history.CHARGE, history.DISCHARGE])

    def testARiseProvenByDropsThatFollowOnIsTakenOut(self):
        def script():
            self.event(0, 41)
            self.marker(600, history.ORIGIN_ASLEEP)
            self.marker(9000, history.ORIGIN_WAKE)
            self.event(9001, 47)
            self.event(9050, 46)
            self.event(9100, 44)

        old, live = self.rebuiltLikeTheLiveRules(script)
        self.assertEqual([s[0] for s in old], [history.DISCHARGE, history.CHARGE, history.DISCHARGE])
        self.assertEqual([s[0] for s in live], [history.DISCHARGE])

    def testAGapBetweenTheDropsKeepsTheCharge(self):
        # the live rules rejoin the rise through the gap, while the drop in progress went with it, so the saved drops can't show the fall
        def script():
            self.event(0, 41)
            self.marker(600, history.ORIGIN_ASLEEP)
            self.marker(9000, history.ORIGIN_WAKE)
            self.event(9001, 47)
            self.event(9050, 46)
            self.marker(9060, history.ORIGIN_GAP)
            self.event(9070, 46)
            self.event(9100, 44)

        script()
        self.assertEqual([s[0] for s in self.sessions()], [history.DISCHARGE])
        self.startOver()
        with self.underOldRules():
            script()
        old = self.sessions()
        self.assertEqual([s[0] for s in old], [history.DISCHARGE, history.CHARGE, history.DISCHARGE])
        with self.db() as db:
            db.execute("delete from rules")
        self.reopen()
        self.assertEqual(self.sessions(), old)
        self.assertEqual(self.rulesVersion(), history.RULES_VERSION)

    def testADropFromALaterRunCantTakeOutAChargeThatHeld(self):
        # a failed backup put the rebuild off while the rise held, and the clock set back while the service was stopped put the next run's first reading in the second of the rise
        self.event(0, 41)
        with self.db() as db:
            db.execute("delete from rules")
        with mock.patch.object(history.Store, "writeBackup", side_effect=OSError("disk full")):
            self.reopen()
            self.marker(25000, history.ORIGIN_GAP)
            self.event(26001, 47)
            self.event(29000, 47, charging=hidpp.CHARGING_ERROR)
            self.assertIsNone(self.recorder.entryFor(KEY).track.rebound)
            self.reopen()
            self.event(26001, 47)
            self.event(26100, 43)
        before = self.sessions()
        self.assertEqual([s[0] for s in before], [history.DISCHARGE, history.CHARGE, history.DISCHARGE])
        self.reopen()
        self.assertEqual(self.rulesVersion(), history.RULES_VERSION)
        self.assertEqual(self.sessions(), before)
        self.assertIsNotNone(self.recorder.summary(KEY)["lastCharge"])

    def testAGapInTheSecondOfTheRiseKeepsTheCharge(self):
        # the drop from the reading after the gap can't say how long the level was at the top before it
        with self.underOldRules():
            self.event(0, 41)
            self.marker(600, history.ORIGIN_ASLEEP)
            self.marker(9000, history.ORIGIN_WAKE)
            self.event(9001, 47)
            self.marker(9001, history.ORIGIN_GAP)
            self.event(9001, 47)
            self.event(9100, 43)
        old = self.sessions()
        self.assertEqual([s[0] for s in old], [history.DISCHARGE, history.CHARGE, history.DISCHARGE])
        with self.db() as db:
            db.execute("delete from rules")
        self.reopen()
        self.assertEqual(self.rulesVersion(), history.RULES_VERSION)
        self.assertEqual(self.sessions(), old)

    def testALinkComingBackJustBeforeTheRiseStillLetsTheFallTakeItOut(self):
        # a link coming back writes its gap just before the reading it came back with, as the PRO X Wireless did before each rebound in its history
        def script():
            self.event(0, 41)
            self.marker(600, history.ORIGIN_ASLEEP)
            self.marker(9001, history.ORIGIN_GAP)
            self.event(9001, 47)
            self.event(9100, 43)

        old, live = self.rebuiltLikeTheLiveRules(script)
        self.assertEqual([s[0] for s in old], [history.DISCHARGE, history.CHARGE, history.DISCHARGE])
        self.assertEqual([s[0] for s in live], [history.DISCHARGE])

    def testAFallBackExactlyAtTheDeadlineIsTakenOut(self):
        # the drops' lengths come back from minutes per point, which can add up to a hair over 30 minutes for a fall that took exactly that
        deadline = 9001 + history.REBOUND_SECONDS

        def script():
            self.event(0, 41)
            self.marker(600, history.ORIGIN_ASLEEP)
            self.marker(9000, history.ORIGIN_WAKE)
            self.event(9001, 53)
            self.event(9001 + 785, 50)
            self.event(deadline, 47)

        old, live = self.rebuiltLikeTheLiveRules(script)
        self.assertEqual([s[0] for s in old], [history.DISCHARGE, history.CHARGE, history.DISCHARGE])
        self.assertEqual([s[0] for s in live], [history.DISCHARGE])

    def testAStepOfFiveOnAMouseOnceOffFivesStaysACharge(self):
        # a reading off the steps of 5 anywhere in the history means the dates would have to say whether the live rules saw the mouse as coarse at the rise
        with self.underOldRules():
            self.event(0, 50)
            self.event(1200, 45)
            self.marker(2000, history.ORIGIN_ASLEEP)
            self.marker(9000, history.ORIGIN_WAKE)
            self.event(9001, 50)
            self.event(12601, 45)
            self.event(16201, 44)
        old = self.sessions()
        self.assertEqual([s[0] for s in old], [history.DISCHARGE, history.CHARGE, history.DISCHARGE])
        with self.db() as db:
            db.execute("delete from rules")
        self.reopen()
        self.assertEqual(self.sessions(), old)

    def testDischargesThatSavedDifferentPowersKeepTheChargeAndNameTheMouse(self):
        with self.underOldRules():
            self.event(0, 41)
            self.marker(600, history.ORIGIN_ASLEEP)
            self.marker(9000, history.ORIGIN_WAKE)
            self.event(9001, 47)
            self.event(9100, 44, power=2)
            self.event(9200, 43, power=2)
        old = self.sessions()
        self.assertEqual([s[5] for s in old], [0, None, 2])
        with self.db() as db:
            db.execute("delete from rules")
        self.reopen()
        self.assertEqual(self.sessions(), old)
        self.assertIn("left as they were", self.errors.getvalue())
        self.assertIn("on mouse " + KEY + " (1 charge)", self.errors.getvalue())

    def testTheRebuildLeavesADischargeStartWhereTheClockPutIt(self):
        # the rows sorted by date start the discharge at the reading from the boot whose clock was behind, while it started at the first one that came in
        self.clock.jump(7200)
        self.event(7200, 60)
        self.event(7800, 59)
        self.reopen()
        self.clock.jump(-7800)
        self.event(600, 60)
        self.event(2400, 59)
        self.event(9000, 58)
        self.assertEqual([(s[0], s[1]) for s in self.sessions()], [(history.DISCHARGE, 7200)])
        self.assertIn((9000, 59, 58), [(s[1], s[3], s[4]) for s in self.stepsBySession()])
        self.rebuiltMatches()

    def testTheRebuildKeepsTheChargesInTheOrderTheyCameIn(self):
        # the newest charge is the one saved last, which a sort by date would turn around after the clock was set back
        self.clock.jump(7200)
        self.event(7200, 50, charging=1)
        self.event(7800, 50, charging=0)
        self.reopen()
        self.clock.jump(-7800)
        self.event(600, 40, charging=1)
        self.event(1200, 40, charging=0)
        self.event(9000, 38)
        sessions = self.rebuiltMatches()
        self.assertEqual([s[1] for s in sessions if s[0] == history.CHARGE], [7200, 600])

    def testLosingWakeSupportKeepsTheDropsItMeasured(self):
        for index in range(12):
            self.event(1800 * index, 80 - index)
        self.recorder.setWakeSupport(KEY, False)
        self.assertIn(1, [s[6] for s in self.steps()])
        self.rebuiltMatches()

    def testTheHistoryBeforeARebuildIsKept(self):
        self.oldRules()
        before = self.sessions()
        self.reopen()
        backup = sqlite3.connect(os.path.join(self.folder, history.rebuildBackup()))
        try:
            kept = backup.execute("select kind, startAt - ?, endAt - ?, startPercent, endPercent, power, readingCount, slowCount, errorCount, inferred from sessions order by id", (START, START)).fetchall()
        finally:
            backup.close()
        self.assertEqual(kept, before)

    def testALaterRulesChangeKeepsTheHistoryFromBeforeTheFirst(self):
        self.oldRules()
        before = self.sessions()
        self.reopen()
        self.assertNotEqual(self.sessions(), before)
        with mock.patch.object(history, "RULES_VERSION", history.RULES_VERSION + 1):
            self.reopen()
            self.assertEqual(self.rulesVersion(), history.RULES_VERSION)
        backup = sqlite3.connect(os.path.join(self.folder, history.FILE_NAME + ".before-rebuild-" + str(history.RULES_VERSION)))
        try:
            kept = backup.execute("select kind, startAt - ?, endAt - ?, startPercent, endPercent, power, readingCount, slowCount, errorCount, inferred from sessions order by id", (START, START)).fetchall()
        finally:
            backup.close()
        self.assertEqual(kept, before)

    def testAHistoryOnTheCurrentRulesIsLeftAlone(self):
        self.oldRules(history.RULES_VERSION)
        before = self.sessions()
        self.reopen()
        self.assertEqual(self.sessions(), before)
        self.assertFalse(os.path.exists(os.path.join(self.folder, history.rebuildBackup())))

    def testAReadingAfterTheRebuildContinuesTheOpenDischarge(self):
        self.oldRules()
        self.reopen()
        count = len(self.sessions())
        self.event(17400, 97)
        sessions = self.sessions()
        self.assertEqual(len(sessions), count)
        self.assertEqual((sessions[-1][0], sessions[-1][2], sessions[-1][3]), (history.DISCHARGE, None, 100))
        # the saved state was found, so the count carried on instead of being counted again from the readings
        self.assertEqual(self.tracks()[0][:3], (history.DISCHARGE, 14000, sessions[-1][6]))

    def testARebuildThatBreaksLeavesTheHistoryAsItWas(self):
        self.oldRules()
        before = self.sessions()
        real = history.rebuildMouse

        def breaksAfterDeleting(*args):
            real(*args)
            raise ValueError("broken rule")
        with mock.patch.object(history, "rebuildMouse", breaksAfterDeleting):
            self.reopen()
        self.assertEqual(self.sessions(), before)
        self.assertIsNone(self.rulesVersion())
        self.assertIn("broken rule", self.errors.getvalue())
        self.event(17400, 97)
        self.assertEqual(self.rows()[-1][2], 97)

    def testADatabaseErrorDuringTheRebuildPutsItOff(self):
        self.oldRules()
        before = self.sessions()
        real = history.rebuildMouse

        def fillsTheDisk(*args):
            real(*args)
            raise sqlite3.OperationalError("database or disk is full")
        with mock.patch.object(history, "rebuildMouse", fillsTheDisk):
            self.reopen()
        self.assertEqual(self.sessions(), before)
        self.assertIsNone(self.rulesVersion())
        self.assertIn("disk is full", self.errors.getvalue())
        self.event(17400, 97)
        self.assertEqual(self.rows()[-1][2], 97)

    def testASummaryFromBeforeTheRebuildIsntReusedAfterIt(self):
        self.oldRules()
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)
        self.recorder.entryFor(KEY)
        before = self.recorder.revision(KEY)
        self.assertTrue(self.recorder.ready())
        self.assertNotEqual(self.recorder.revision(KEY), before)

    def testABackupThatFailsPutsTheRebuildOff(self):
        self.oldRules()
        before = self.sessions()
        with mock.patch.object(history.Store, "writeBackup", side_effect=OSError("disk full")):
            self.reopen()
        self.assertEqual(self.sessions(), before)
        self.assertIsNone(self.rulesVersion())
        self.assertIn("disk full", self.errors.getvalue())
        self.reopen()
        self.assertEqual(self.rulesVersion(), history.RULES_VERSION)

    def testACopyThatFailsItsCheckPutsTheRebuildOff(self):
        # a read error part way through a copy can leave pages that don't hold what the history does, which the check either reports or fails on
        copyInto = history.Store.copyInto

        def brokenPage(f, pageSize):
            f.seek(pageSize)
            f.write(b"\x0d" + b"\xff" * (pageSize - 1))

        def wrongFreelist(f, pageSize):
            f.seek(36)
            f.write((7).to_bytes(4, "big"))

        # SQLite 3.40 on Debian 12 starts the freelist finding with "Main freelist", and newer ones with "Freelist"
        for damage, reported in ((brokenPage, re.escape("SQLITE_CORRUPT, database disk image is malformed")), (wrongFreelist, "(Main f|F)reelist: size is 0 but should be 7")):
            def damaged(store, path):
                copyInto(store, path)
                with open(path, "r+b") as f:
                    f.seek(16)
                    damage(f, int.from_bytes(f.read(2), "big"))
            self.startOver()
            self.oldRules()
            before = self.sessions()
            with mock.patch.object(history.Store, "copyInto", damaged):
                self.reopen()
            self.assertEqual(self.sessions(), before)
            self.assertIsNone(self.rulesVersion())
            self.assertRegex(self.errors.getvalue(), re.escape("the copy didn't pass its check: ") + reported + re.escape("), so that waits"))
            self.assertEqual(sorted(name for name in os.listdir(self.folder) if "before-rebuild" in name), [])
            self.event(17400, 97)
            self.assertEqual(self.rows()[-1][2], 97)
            self.reopen()
            self.assertEqual(self.rulesVersion(), history.RULES_VERSION)

    def reopenUncopyable(self, error):
        connect = sqlite3.connect

        class Uncopyable:
            def __init__(self, *args, **kwargs):
                self.real = connect(*args, **kwargs)

            def execute(self, *args):
                return self.real.execute(*args)

            def backup(self, target, **kwargs):
                raise error

            def close(self):
                self.real.close()
        with mock.patch.object(sqlite3, "connect", Uncopyable):
            self.reopen()

    def testACopyTheDatabaseCantMakePutsTheRebuildOffAndKeepsItOpen(self):
        # a read error stops SQLite's backup API, and the history it couldn't copy still opens and saves
        self.oldRules()
        before = self.sessions()
        self.reopenUncopyable(sqlite3.OperationalError("disk I/O error"))
        self.assertEqual(self.sessions(), before)
        self.assertIsNone(self.rulesVersion())
        self.assertIn("disk I/O error), so that waits until the history opens again", self.errors.getvalue())
        self.assertEqual(sorted(name for name in os.listdir(self.folder) if "before-rebuild" in name), [])
        self.event(17400, 97)
        self.assertEqual(self.rows()[-1][2], 97)

    def testAPythonWithoutSerializeStillKeepsTheHistoryBeforeTheRebuild(self):
        # a Python built against a SQLite without the serialize API has no Connection.serialize
        self.oldRules()
        before = self.sessions()
        connect = sqlite3.connect

        class WithoutSerialize:
            def __init__(self, *args, **kwargs):
                self.real = connect(*args, **kwargs)

            def execute(self, *args):
                return self.real.execute(*args)

            def backup(self, target, **kwargs):
                return self.real.backup(target.real, **kwargs)

            def close(self):
                self.real.close()
        with mock.patch.object(sqlite3, "connect", WithoutSerialize):
            self.reopen()
        self.assertEqual(self.rulesVersion(), history.RULES_VERSION)
        backup = connect(os.path.join(self.folder, history.rebuildBackup()))
        try:
            kept = backup.execute("select kind, startAt - ?, endAt - ?, startPercent, endPercent, power, readingCount, slowCount, errorCount, inferred from sessions order by id", (START, START)).fetchall()
        finally:
            backup.close()
        self.assertEqual(kept, before)
        self.assertEqual(sorted(name for name in os.listdir(self.folder) if "partial" in name), [])

    def testAnExportWorksWithoutSerializeAndTheBytesOpenAsADatabase(self):
        self.record()
        connect = sqlite3.connect

        class WithoutSerialize:
            def __init__(self, *args, **kwargs):
                self.real = connect(*args, **kwargs)

            def execute(self, *args):
                return self.real.execute(*args)

            def backup(self, target, **kwargs):
                return self.real.backup(target.real, **kwargs)

            def close(self):
                self.real.close()
        with mock.patch.object(sqlite3, "connect", WithoutSerialize):
            self.reopen()
            data = self.recorder.export()
        self.assertEqual(sorted(name for name in os.listdir(self.folder) if "partial" in name), [])
        path = os.path.join(self.folder, "exported-copy.db")
        with open(path, "wb") as f:
            f.write(data)
        copy = connect(path)
        try:
            exported = copy.execute("select count(*) from readings").fetchone()[0]
        finally:
            copy.close()
        self.assertGreater(exported, 0)
        self.assertEqual(exported, self.recorder.store.db.real.execute("select count(*) from readings").fetchone()[0])

    def testACopyThatRunsOutOfMemoryNamesTheError(self):
        self.oldRules()
        self.reopenUncopyable(MemoryError())
        self.assertIsNone(self.rulesVersion())
        self.assertIn("(MemoryError)", self.errors.getvalue())

    def testTheBackupsNameReachesTheDiskBeforeTheRebuild(self):
        self.oldRules()
        events = []
        fsync = os.fsync
        replace = os.replace

        def syncing(fd):
            events.append(("fsync", stat.S_ISDIR(os.fstat(fd).st_mode)))
            fsync(fd)

        def moving(source, target):
            events.append(("replace", os.path.basename(target)))
            replace(source, target)
        with mock.patch.object(os, "fsync", syncing), mock.patch.object(os, "replace", moving):
            self.reopen()
        moved = events.index(("replace", history.rebuildBackup()))
        self.assertIn(("fsync", True), events[moved:])
        self.assertEqual(self.rulesVersion(), history.RULES_VERSION)

    def testABackupThatFailsToMoveIntoPlaceLeavesNoPartialCopy(self):
        self.oldRules()
        with mock.patch.object(os, "replace", side_effect=OSError("read only")):
            self.reopen()
        self.assertEqual(sorted(name for name in os.listdir(self.folder) if "before-rebuild" in name), [])
        self.assertIsNone(self.rulesVersion())

    def testACorruptionCodeFromTheCopyKeepsTheHistoryOpenAndPutsTheRebuildOff(self):
        # the history passed its check as it opened, so a corruption code while copying it comes from the copy
        self.oldRules()
        before = self.sessions()
        rows = set(self.rows())
        connect = sqlite3.connect

        def damagedCopy(name, *args, **kwargs):
            if (str(name).endswith(".partial")):
                with open(name, "wb") as f:
                    f.write(b"x" * 4096)
            return connect(name, *args, **kwargs)
        with mock.patch.object(sqlite3, "connect", damagedCopy):
            self.reopen()
        self.assertTrue(self.recorder.available())
        self.assertEqual(self.sessions(), before)
        self.assertLessEqual(rows, set(self.rows()))
        self.assertIsNone(self.rulesVersion())
        self.assertIn("(SQLITE_NOTADB), so that waits", self.errors.getvalue())
        self.assertNotIn("corrupt", self.errors.getvalue())
        self.assertEqual(sorted(name for name in os.listdir(self.folder) if "broken" in name or "before-rebuild" in name), [])
        self.event(17400, 97)
        self.assertEqual(self.rows()[-1][2], 97)
        self.reopen()
        self.assertEqual(self.rulesVersion(), history.RULES_VERSION)

    def testAnEmptyOrMissingCopyPutsTheRebuildOff(self):
        copyInto = history.Store.copyInto

        def emptied(path):
            os.truncate(path, 0)

        for spoil, reported in ((emptied, "no such table: sessions"), (os.remove, "unable to open database file")):
            def spoiled(store, path):
                copyInto(store, path)
                spoil(path)
            self.startOver()
            self.oldRules()
            before = self.sessions()
            with mock.patch.object(history.Store, "copyInto", spoiled):
                self.reopen()
            self.assertEqual(self.sessions(), before)
            self.assertIsNone(self.rulesVersion())
            self.assertIn("the copy didn't pass its check: ", self.errors.getvalue())
            self.assertIn(reported + "), so that waits", self.errors.getvalue())
            self.assertEqual(sorted(name for name in os.listdir(self.folder) if "before-rebuild" in name), [])

    def testACopyMissingRowsPutsTheRebuildOff(self):
        copyInto = history.Store.copyInto

        def short(store, path):
            copyInto(store, path)
            copied = sqlite3.connect(path)
            try:
                with copied:
                    copied.execute("delete from sessions where id = (select max(id) from sessions)")
            finally:
                copied.close()
        self.oldRules()
        before = self.sessions()
        with mock.patch.object(history.Store, "copyInto", short):
            self.reopen()
        self.assertEqual(self.sessions(), before)
        self.assertIsNone(self.rulesVersion())
        self.assertIn("the copy didn't pass its check: it holds", self.errors.getvalue())


class CoarseEstimateTests(RecorderCase):
    def setUp(self):
        super().setUp()
        self.recorder.setWakeSupport(KEY, True)

    def estimates(self):
        return history.largeStepFigures(self.recorder.store.db, 1)[0]

    def wholeSteps(self):
        return [(percent, round(minutes, 3)) for session, percent, minutes in history.largeStepFigures(self.recorder.store.db, 1)[1]]

    def testTheSettleWaitStartsWhenTheMouseLeavesTheDock(self):
        self.marker(0, history.ORIGIN_WAKE)
        self.event(5, 95, charging=hidpp.CHARGING_CHARGING, power=2)
        self.event(100, 100, charging=hidpp.CHARGING_FULL, power=2)
        # eight hours full on the dock, then a step of 5 every 10 minutes off it
        self.event(28900, 100)
        for i in range(1, 7):
            self.event(28900 + 600 * i, 100 - 5 * i)
        # the drops in the first half hour off the dock are the level settling, however long it sat full before
        self.assertEqual(self.wholeSteps(), [(85, 2.0), (80, 2.0), (75, 2.0)])

    def testAReboundRejoinedIntoTheDischargeKeepsItsLowest(self):
        self.marker(0, history.ORIGIN_WAKE)
        for i in range(5):
            self.event(3600 * i, 60 - 5 * i)
        # the mouse woke two steps higher after a rest and fell back within the rebound wait, so the recorder rejoined the discharge
        self.marker(15000, history.ORIGIN_ASLEEP)
        self.marker(16000, history.ORIGIN_WAKE)
        for at, percent in ((16001, 50), (16300, 45), (18200, 40), (20000, 35), (21800, 30)):
            self.event(at, percent)
        self.assertEqual(len(self.sessions()), 1)
        # the fall back to 40 goes through levels the discharge had already used, so it isn't a whole step
        self.assertEqual([percent for percent, minutes in self.wholeSteps()], [55, 50, 45, 35])

    def testAChargeInTheSecondOfTheLastReadingKeepsTheDischarge(self):
        self.marker(0, history.ORIGIN_WAKE)
        for i in range(7):
            self.event(2 + 3600 * i, 100 - 5 * i)
        before = history.largeStepFigures(self.recorder.store.db, 1)
        self.assertEqual(before[0], {"2027-01": 12.0})
        # the mouse went on the cable in the same second as its last reading on battery
        self.event(21602, 70, charging=hidpp.CHARGING_CHARGING, power=2)
        self.assertEqual(self.sessions()[0][2], 21602)
        self.assertEqual(history.largeStepFigures(self.recorder.store.db, 1), before)

    def testADischargeAfterAChargeAcrossARestKeepsItsWholeSteps(self):
        self.marker(0, history.ORIGIN_WAKE)
        for i in range(7):
            self.event(3600 * i, 70 - 5 * i)
        self.marker(22000, history.ORIGIN_ASLEEP)
        self.marker(60000, history.ORIGIN_WAKE)
        for i in range(8):
            self.event(60001 + 3600 * i, 80 - 5 * i)
        # the charge saved across the rest ends in the second the next discharge starts, but it owns none of that second's readings
        self.assertEqual([(kind, start, end, count) for kind, start, end, startPercent, endPercent, power, count, *rest in self.sessions()], [(history.DISCHARGE, 0, 21600, 7), (history.CHARGE, 21600, 60001, 0), (history.DISCHARGE, 60001, None, 8)])
        self.assertEqual(sorted({session for session, percent, minutes in history.largeStepFigures(self.recorder.store.db, 1)[1]}), [1, 3])

    def testADischargeFromTheSecondTheChargeEndedKeepsItsEstimate(self):
        self.marker(0, history.ORIGIN_WAKE)
        self.event(10, 90, charging=hidpp.CHARGING_CHARGING, power=2)
        self.event(100, 95, charging=hidpp.CHARGING_CHARGING, power=2)
        # the full reading that starts the discharge came in the same second as the charge's last
        self.event(100, 100, charging=hidpp.CHARGING_FULL, power=2)
        for i in range(1, 8):
            self.event(100 + 3600 * i, 100 - 5 * i)
        self.assertEqual([(kind, start) for kind, start, *rest in self.sessions()], [(history.CHARGE, 10), (history.DISCHARGE, 100)])
        self.assertEqual(self.estimates(), {"2027-01": 12.0})

    def testTimeOnTheDockAtFullIsntBatteryUse(self):
        self.marker(0, history.ORIGIN_WAKE)
        self.event(5, 95, charging=hidpp.CHARGING_CHARGING, power=2)
        self.event(100, 100, charging=hidpp.CHARGING_FULL, power=2)
        # eight hours full on the dock, then six steps of 5 over three hours on battery
        self.event(28900, 100)
        for i in range(1, 7):
            self.event(28900 + 1800 * i, 100 - 5 * i)
        self.assertEqual(self.estimates(), {"2027-01": 6.0})

    def testAReboundAcrossTwoGapsKeepsItsWatchedPoints(self):
        self.marker(0, history.ORIGIN_WAKE)
        for i in range(5):
            self.event(i * 2000, 100 - 5 * i)
        # the mouse came back a step higher after one gap and fell back after the next, which used no battery below 80
        self.marker(8100, history.ORIGIN_GAP)
        self.event(12000, 85)
        self.marker(12100, history.ORIGIN_GAP)
        for at, percent in ((18000, 80), (20000, 75), (22000, 70)):
            self.event(at, percent)
        self.assertEqual(len(self.sessions()), 1)
        # 30 watched points over 12000 watched seconds, while the two stretches whose level changed across a gap count neither
        self.assertEqual(list(self.estimates().keys()), ["2027-01"])
        self.assertAlmostEqual(self.estimates()["2027-01"], 12000 / 60 / 30)

    def testAFallAcrossAnUnseenSleepDoesntCountTowardsAnEstimate(self):
        self.marker(0, history.ORIGIN_WAKE)
        self.event(0, 100)
        self.event(3600, 95)
        # a wake with no sleep before it, after which the level is 30 points lower
        self.marker(46800, history.ORIGIN_WAKE)
        self.event(46800, 65)
        self.event(50400, 60)
        self.assertEqual(self.estimates(), {})

    def testAGapWhileTheLevelSettlesIsntTakenOutTwice(self):
        self.marker(0, history.ORIGIN_WAKE)
        self.event(0, 100)
        self.marker(10, history.ORIGIN_GAP)
        self.event(30, 90)
        for i in range(1, 7):
            self.event(30 + 3600 * i, 90 - 5 * i)
        # the start already follows the 90 read in the first minute, so the fall to it isn't taken out again
        self.assertEqual(self.sessions()[0][3], 90)
        self.assertEqual(self.estimates(), {"2027-01": 12.0})

    def testARoughReadingAfterTheLastPercentAddsNoTime(self):
        self.marker(0, history.ORIGIN_WAKE)
        for i in range(9):
            self.event(i * 3600, 100 - 5 * i)
        self.event(36 * 3600, None, level="good")
        # the charge closes the discharge at the rough reading, a day after its last percent
        self.event(36 * 3600 + 60, 60, charging=hidpp.CHARGING_CHARGING, power=2)
        self.assertEqual(self.estimates(), {"2027-01": 12.0})

    def testAnOlderBootsReadingDatedLaterIsntTheOpenDischarges(self):
        self.event(-20000, 30)
        # the clock ran ahead during this boot, and the next one sets it back
        self.event(43200, 25)
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)
        self.marker(100, history.ORIGIN_WAKE)
        self.event(150, 95, charging=hidpp.CHARGING_CHARGING, power=2)
        self.event(200, 100, charging=hidpp.CHARGING_FULL, power=2)
        self.event(300, 100)
        for i in range(1, 7):
            self.event(300 + 3600 * i, 100 - 5 * i)
        self.assertEqual(self.estimates(), {"2027-01": 12.0})
        # without the saved state to say where the open discharge ends, its readings can't be told from the older boot's
        with self.recorder.store.transaction():
            self.recorder.store.db.execute("delete from tracks")
        self.assertEqual(self.estimates(), {})


class MonthPeakTests(RecorderCase):
    def testACoarseMousesChargePeaksAtTheReportedLevel(self):
        # a mouse in five point steps, charged across a gap, whose next step smooths the reading the charge saved
        for i in range(5):
            self.event(i * 3600, 80 - 5 * i)
        self.marker(15000, history.ORIGIN_GAP)
        self.event(30000, 90)
        self.assertEqual(self.recorder.levels(KEY, "month")["slots"][-1][1:], [90, None, None, True])
        self.event(33600, 85)
        self.assertEqual(self.sessions()[1][4], 90)
        self.assertEqual(self.recorder.levels(KEY, "month")["slots"][-1][1:], [90, None, None, True])

    def coarseChargeAcrossAGap(self, chargeAt, dropAt, now):
        for i in range(5):
            self.event(i * 3600, 80 - 5 * i)
        self.marker(15000, history.ORIGIN_GAP)
        self.event(chargeAt, 90)
        self.event(dropAt, 85)
        self.at(now)
        return [(slot[1], slot[4]) for slot in self.recorder.levels(KEY, "month")["slots"] if slot[1] is not None]

    def testTheHalfDaysAfterACoarseChargeNeverRiseAboveItsReportedLevel(self):
        slots = self.coarseChargeAcrossAGap(30000, 120000, 125000)
        self.assertIn((90, True), slots)
        self.assertLessEqual(max(value for value, charged in slots), 90)

    def testAChargeJustBeforeTheMonthLeavesItsFirstBarsAtItsReportedLevel(self):
        slots = self.coarseChargeAcrossAGap(30000, 120000, 30 * 24 * 60 * 60 + 30001)
        self.assertEqual(slots[:2], [(90, False), (90, False)])

    def testTheHalfDaysBeforeACoarseChargeNeverRiseAboveItsReportedLevel(self):
        slots = self.coarseChargeAcrossAGap(600000, 603600, 604000)
        self.assertEqual(slots[-1], (90, True))
        self.assertLessEqual(max(value for value, charged in slots), 90)

    def testAnInferredChargeOfOneReadingMarksItsHalfDay(self):
        self.event(0, 40)
        self.event(600, 65)
        self.event(4200, 64)
        # the charge started and ended at its only reading, which the next drop ended
        self.assertEqual(self.sessions()[1][:3] + self.sessions()[1][6:7], (history.CHARGE, 600, 600, 1))
        self.assertEqual(self.recorder.levels(KEY, "month")["slots"][-1][1:], [65, None, None, True])

    def testAChargeAcrossARestLeavesTheReadingBeforeItOut(self):
        # the charge saved across the rest starts at the discharge's last reading and counts none of its own
        self.event(0, 40)
        self.marker(600, history.ORIGIN_GAP)
        self.event(60000, 80)
        self.assertEqual(self.sessions()[1][:2] + self.sessions()[1][6:7], (history.CHARGE, 0, 0))
        slots = self.recorder.levels(KEY, "month")["slots"]
        self.assertEqual([slot[1:] for slot in slots if slot[4]], [[80, None, None, True]])

    def testAGapBetweenAPercentAndARoughLevelIsLeftEmpty(self):
        self.upower(0, 56)
        self.at(3600)
        self.recorder.addMarker(KEY, history.ORIGIN_GAP, source=history.SOURCE_UPOWER)
        self.recorder.forget(KEY, source=history.SOURCE_UPOWER)
        self.event(100000, None, level="good")
        levels = self.recorder.levels(KEY, "month")
        self.assertEqual(levels["estimated"], [])
        self.assertEqual(levels["slots"][-1][1:4], [None, "good", None])

    def testAGapBetweenARoughLevelAndAPercentCarriesTheLevel(self):
        self.event(0, None, level="good")
        self.marker(3600, history.ORIGIN_GAP)
        self.event(100000, 56)
        levels = self.recorder.levels(KEY, "month")
        self.assertNotEqual(levels["estimated"], [])
        self.assertEqual({tuple(levels["slots"][index][1:4]) for index in levels["estimated"]}, {(None, "good", None)})

    def testARangeWhoseReadingsEndInAGapSaysItHasReadings(self):
        self.event(0, 60)
        self.event(10800, 55)
        self.marker(14400, history.ORIGIN_GAP)
        levels = self.recorder.levels(KEY, "month")
        # the half day's level at its end is unknown, so its slot stays empty
        self.assertEqual([slot for slot in levels["slots"] if slot[1:4] != [None, None, None]], [])
        self.assertTrue(levels["readings"])
        self.assertTrue(self.recorder.levels(KEY, "day")["readings"])
        self.assertTrue(self.recorder.summary(KEY)["recentReadings"])

    def testARangeWithNoReadingsSaysSo(self):
        self.event(0, 60)
        self.marker(600, history.ORIGIN_GAP)
        self.at(31 * 24 * 60 * 60)
        self.assertFalse(self.recorder.levels(KEY, "month")["readings"])
        self.assertFalse(self.recorder.summary(KEY)["recentReadings"])

    def testAChargeEndedByAFullReportPeaksAtThatReport(self):
        self.event(0, 90, hidpp.CHARGING_CHARGING, 2)
        self.event(600, 95, hidpp.CHARGING_CHARGING, 2)
        self.event(1200, 100, hidpp.CHARGING_FULL, 2)
        self.assertEqual(self.recorder.levels(KEY, "month")["slots"][-1][1:], [100, None, None, True])
        # the full report still starts the discharge after the charge
        self.assertEqual([session[:3] for session in self.sessions()], [(history.CHARGE, 0, 600), (history.DISCHARGE, 1200, None)])

    def testAChargeOfOneReadingEndedByAFullReportStaysCharged(self):
        self.event(0, 90, hidpp.CHARGING_CHARGING, 2)
        self.event(600, 100, hidpp.CHARGING_FULL, 2)
        self.assertEqual(self.recorder.levels(KEY, "month")["slots"][-1][1:], [100, None, None, True])

    def testAChargeEndedBeforeTheMonthStillPeaksWithItsFullReportInside(self):
        self.event(0, 90, hidpp.CHARGING_CHARGING, 2)
        self.event(600, 100, hidpp.CHARGING_FULL, 2)
        self.event(3600, 93)
        self.at(30 * 24 * 60 * 60 + 1)
        self.assertEqual(self.recorder.levels(KEY, "month")["slots"][0][1:], [100, None, None, True])

    def testAChargeEndedByADischargeReportKeepsItsOwnPeak(self):
        self.event(0, 80, hidpp.CHARGING_CHARGING, 2)
        self.event(600, 85, hidpp.CHARGING_CHARGING, 2)
        self.event(1200, 90, hidpp.CHARGING_DISCHARGING, 0)
        self.assertEqual(self.recorder.levels(KEY, "month")["slots"][-1][1:], [85, None, None, True])

    def testAFullReportFromTheOtherSourceDoesntPeakAUPowerCharge(self):
        self.upower(0, 40, hidpp.CHARGING_CHARGING)
        self.upower(600, 50, hidpp.CHARGING_CHARGING)
        self.event(1200, 100, hidpp.CHARGING_FULL, 2)
        self.assertEqual(self.recorder.levels(KEY, "month")["slots"][-1][1:], [50, None, None, True])

    def testAHandoverInAChargesLastSecondDoesntPeakIt(self):
        self.upower(0, 40, hidpp.CHARGING_CHARGING)
        self.at(600)
        self.recorder.addReading(KEY, battery(50, hidpp.CHARGING_CHARGING), history.ORIGIN_UPOWER, source=history.SOURCE_UPOWER)
        self.event(600.5, 85)
        self.assertEqual([row[:3] for row in self.rows()], [(0, 5, 40), (600, 5, 50), (600, 4, None), (600, 0, 85)])
        self.assertEqual(self.recorder.levels(KEY, "month")["slots"][-1][1:], [50, None, None, True])

    def testTheMonthsEstimatesHeadForTheFirstReadingAfterTheGap(self):
        self.event(0, 30)
        self.marker(60, history.ORIGIN_GAP)
        self.event(130000, 28)
        self.event(131000, 29, hidpp.CHARGING_CHARGING, 2)
        self.event(135000, 95, hidpp.CHARGING_CHARGING, 2)
        self.at(140000)
        levels = self.recorder.levels(KEY, "month")
        self.assertEqual(levels["estimated"], [56, 57, 58])
        self.assertEqual([slot[1] for slot in levels["slots"][-4:]], [30, 29, 29, 95])

    def testTheWeeksEstimatesHeadForTheFirstReadingAfterTheGap(self):
        self.event(0, 30)
        self.marker(60, history.ORIGIN_GAP)
        self.event(28900, 28)
        self.event(29000, 29, hidpp.CHARGING_CHARGING, 2)
        self.event(31000, 60, hidpp.CHARGING_CHARGING, 2)
        self.at(31600)
        levels = self.recorder.levels(KEY, "week")
        self.assertEqual(levels["estimated"], [79, 80, 81, 82])
        self.assertEqual([slot[1] for slot in levels["slots"][-5:]], [30, 29, 29, 28, 60])


class SmoothTests(unittest.TestCase):
    def testAStepFallsEvenlyOverTheTimeTheMouseWasAwake(self):
        rows = [(0, history.ORIGIN_EVENT, 90, 0, 0), (3600, history.ORIGIN_EVENT, 85, 0, 0), (5400, history.ORIGIN_READ, 85, 0, 0), (7200, history.ORIGIN_EVENT, 80, 0, 0)]
        # the 85 step took an hour, 12 minutes a point, so the 90 before it is drawn from 5 points earlier and the open 80 from its middle
        self.assertEqual(history.smoothPercents(rows), [92.5, 87.5, 85.0, 82.5])

    def testASleepHoldsTheLevel(self):
        rows = [(0, history.ORIGIN_EVENT, 85, 0, 0), (600, history.ORIGIN_ASLEEP, None, None, None), (10000, history.ORIGIN_WAKE, None, None, None), (10000, history.ORIGIN_READ, 85, 0, 0), (10600, history.ORIGIN_EVENT, 80, 0, 0), (11000, history.ORIGIN_ASLEEP, None, None, None), (20000, history.ORIGIN_READ, 80, 0, 0), (20600, history.ORIGIN_EVENT, 75, 0, 0)]
        # the 80 step took 1000 awake seconds, so the 85 before it falls a point every 200, and nothing falls while asleep
        self.assertEqual(history.smoothPercents(rows), [87.5, None, None, 85.5, 82.5, None, 80.5, 77.5])

    def testAStepGoesOnAfterAGapAtTheSameLevelAsTwoParts(self):
        rows = [(0, history.ORIGIN_EVENT, 90, 0, 0), (3600, history.ORIGIN_EVENT, 85, 0, 0), (7200, history.ORIGIN_EVENT, 80, 0, 0), (7560, history.ORIGIN_READ, 80, 0, 0), (7600, history.ORIGIN_GAP, None, None, None), (20000, history.ORIGIN_READ, 80, 0, 0), (20360, history.ORIGIN_EVENT, 75, 0, 0), (23960, history.ORIGIN_EVENT, 70, 0, 0)]
        # only 760 seconds of the 80 were watched, so the part before the gap falls from its top and the part after it towards its bottom, each at the measured 720 seconds a point
        self.assertEqual(history.smoothPercents(rows), [92.5, 87.5, 82.5, 82.0, None, 78.0, 77.5, 72.5])

    def testAStepWatchedForAnHourAcrossAGapFallsEvenlyOverItsWatchedTime(self):
        rows = [(0, history.ORIGIN_EVENT, 90, 0, 0), (3600, history.ORIGIN_EVENT, 85, 0, 0), (7200, history.ORIGIN_EVENT, 80, 0, 0), (9900, history.ORIGIN_READ, 80, 0, 0), (9900, history.ORIGIN_GAP, None, None, None), (38700, history.ORIGIN_READ, 80, 0, 0), (40500, history.ORIGIN_EVENT, 75, 0, 0), (44100, history.ORIGIN_EVENT, 70, 0, 0)]
        # the 80 was watched for 2700 seconds before the night away and 1800 after it, so it falls a point every 900 watched seconds and holds through the gap
        self.assertEqual(history.smoothPercents(rows), [92.5, 87.5, 82.5, 79.5, None, 79.5, 77.5, 72.5])

    def testAStepLeftAcrossAMarkerFallsAtTheMeasuredPace(self):
        for marker in (history.ORIGIN_GAP, history.ORIGIN_ASLEEP, history.ORIGIN_WAKE):
            with self.subTest(marker=marker):
                rows = [(0, history.ORIGIN_EVENT, 90, 0, 0), (3600, history.ORIGIN_EVENT, 85, 0, 0), (7200, history.ORIGIN_EVENT, 80, 0, 0), (7560, history.ORIGIN_READ, 80, 0, 0), (7600, marker, None, None, None), (20000, history.ORIGIN_READ, 75, 0, 0), (23600, history.ORIGIN_EVENT, 70, 0, 0)]
                # nobody saw when the 80 step ended, so it falls at the 85 step's 720 seconds a point instead of over its own watched seconds
                self.assertEqual(history.smoothPercents(rows), [92.5, 87.5, 82.5, 82.0, None, 77.5, 72.5])

    def testTheOpenStepFallsAtTheMeasuredPaceAndStopsAtItsBottom(self):
        rows = [(0, history.ORIGIN_EVENT, 90, 0, 0), (1200, history.ORIGIN_EVENT, 85, 0, 0), (2400, history.ORIGIN_EVENT, 80, 0, 0), (3000, history.ORIGIN_READ, 80, 0, 0), (9000, history.ORIGIN_READ, 80, 0, 0)]
        self.assertEqual(history.smoothPercents(rows), [92.5, 87.5, 82.5, 80.0, 77.5])

    def testChargingAndRisesKeepTheirOwnLevels(self):
        rows = [(0, history.ORIGIN_EVENT, 20, 1, 0), (600, history.ORIGIN_EVENT, 25, 1, 0), (1200, history.ORIGIN_EVENT, 30, 0, 0)]
        self.assertEqual(history.smoothPercents(rows), [20, 25, 30])

    def testAStepWithNoPaceKeepsItsLevel(self):
        rows = [(0, history.ORIGIN_EVENT, 60, 0, 0), (600, history.ORIGIN_READ, 60, 0, 0)]
        self.assertEqual(history.smoothPercents(rows), [60, 60])

    def testAChargerWithNoPercentEndsTheStepBeforeIt(self):
        rows = [(0, history.ORIGIN_EVENT, 90, 0, 0), (3600, history.ORIGIN_EVENT, 85, 0, 0), (5400, history.ORIGIN_READ, 85, 0, 0), (5400, history.ORIGIN_GAP, None, None, None), (20000, history.ORIGIN_EVENT, None, hidpp.CHARGING_CHARGING, 1), (24000, history.ORIGIN_READ, 85, 0, 0), (26000, history.ORIGIN_EVENT, 80, 0, 0)]
        # the time on the charger isn't the 85's, so it isn't one step watched for over an hour
        awake, runs = history.stepRuns(rows)
        self.assertEqual([(run["percent"], run["single"]) for run in runs], [(90, False), (85, False), (85, False), (80, False)])

    def testACodedReadingIsOnPowerForBothReaders(self):
        rows = [(0, history.ORIGIN_EVENT, 85, 0, 0), (3600, history.ORIGIN_EVENT, 80, hidpp.CHARGING_ERROR, 0), (7200, history.ORIGIN_EVENT, 80, 0, 0), (10800, history.ORIGIN_EVENT, 75, 0, 0)]
        # a charging error doesn't say the mouse was on battery, so the estimate and the steps both leave out the time next to it
        self.assertEqual(history.dischargeUse(rows, 85), (3600, 5))
        awake, runs = history.stepRuns(rows)
        self.assertEqual([(run["percent"], run["powered"]) for run in runs], [(85, False), (80, True), (80, False), (75, False)])

    def testAStretchOnPowerKeepsItsOwnLevels(self):
        rows = [(0, history.ORIGIN_EVENT, 95, 0, 0), (3600, history.ORIGIN_EVENT, 90, 0, 0), (7200, history.ORIGIN_EVENT, 85, 0, 0), (10800, history.ORIGIN_EVENT, 80, 0, 1), (14400, history.ORIGIN_EVENT, 75, 0, 1)]
        # a power byte with no charging code is still external power, so the 80 and 75 aren't drawn falling through their steps
        self.assertEqual(history.smoothPercents(rows), [97.5, 92.5, 87.5, 80, 75])

    def testTheLineStaysBetweenEmptyAndFull(self):
        rows = [(0, history.ORIGIN_EVENT, 100, 0, 0), (3600, history.ORIGIN_EVENT, 95, 0, 0), (7200, history.ORIGIN_EVENT, 90, 0, 0)]
        self.assertEqual(history.smoothPercents(rows)[0], 100)


class SummaryTests(RecorderCase):
    def setUp(self):
        super().setUp()
        self.assertTrue(self.recorder.available())
        self.database = self.recorder.store.db
        with self.recorder.store.transaction():
            self.database.execute("insert into mice (id, key, name, source, firstSeen, wakeSupport) values (1, ?, 'PRO X3 SUPERSTRIKE', 'hidpp', ?, 1)", (KEY, START))

    def addSession(self, kind, startAt, endAt=None, startPercent=80, endPercent=20, power=0, readingCount=0, slowCount=0, errorCount=0, inferred=0, source="hidpp"):
        with self.recorder.store.transaction():
            cursor = self.database.execute("insert into sessions (mouseId, kind, startAt, endAt, startPercent, endPercent, power, readingCount, slowCount, errorCount, inferred, source) values (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (kind, START + startAt, None if endAt is None else START + endAt, startPercent, endPercent, power, readingCount, slowCount, errorCount, inferred, source))
        return cursor.lastrowid

    def addStep(self, session, kind, at, minutes, fromPercent, toPercent, unbroken=1, power=0):
        with self.recorder.store.transaction():
            self.database.execute("insert into steps (mouseId, kind, at, seq, minutesPerPercent, fromPercent, toPercent, power, unbroken, session) values (1, ?, ?, (select coalesce(max(seq) + 1, 0) from steps where mouseId = 1 and kind = ? and at = ?), ?, ?, ?, ?, ?, ?)", (kind, START + at, kind, START + at, minutes, fromPercent, toPercent, power, unbroken, session))

    def addReadingRow(self, at, origin=history.ORIGIN_EVENT, percent=50, charging=0, power=0):
        with self.recorder.store.transaction():
            self.database.execute("insert into readings (mouseId, at, seq, percent, charging, power, origin) values (1, ?, (select coalesce(max(seq) + 1, 0) from readings where mouseId = 1 and at = ?), ?, ?, ?, ?)", (START + at, START + at, None if origin in history.MARKER_ORIGINS else percent, None if origin in history.MARKER_ORIGINS else charging, None if origin in history.MARKER_ORIGINS else power, origin))
            # the recorder counts each reading into the session open when it came
            if (origin in history.READING_ORIGINS):
                self.database.execute("update sessions set readingCount = readingCount + 1 where mouseId = 1 and startAt <= ? and coalesce(endAt, ?) >= ?", (START + at, START + at, START + at))

    def discharges(self, count, minutes, fromPercent=75):
        for i in range(count):
            session = self.addSession(history.DISCHARGE, i * 1000, i * 1000 + 900)
            for j in range(3):
                self.addStep(session, history.DISCHARGE, i * 1000 + j + 1, minutes(i), fromPercent - j, fromPercent - j - 1)

    def chargeThenSleep(self, lockedThrough):
        self.discharges(12, lambda i: 30 if i < 10 else 15, 79)
        self.event(14000, 80)
        with self.locked():
            self.event(17600, 80, 1, 2)
            if (lockedThrough):
                self.asleep(17610)
        if (not lockedThrough):
            self.asleep(17610)
        self.at(18300)
        self.marker(19000, history.ORIGIN_WAKE)
        for i in range(6):
            self.event(19001 + i * 60, 81 - i)

    def testAChargingReadingAndASleepTheHistoryCouldntTakeKeepTheCharge(self):
        self.chargeThenSleep(True)
        self.assertEqual([row for row in self.rows() if 17600 <= row[0] <= 17610], [(17600, history.ORIGIN_GAP, None, None, None), (17600, history.ORIGIN_EVENT, 80, 1, 2), (17610, history.ORIGIN_ASLEEP, None, None, None)])
        self.assertIn(history.CHARGE, [session[0] for session in self.sessions()])
        self.assertEqual(self.recorder.summary(KEY)["drain"]["buckets"][0]["earlyLast"], [30.0, 30.0, 30.0])

    def testAChargingReadingTheHistoryCouldntTakeAloneKeepsTheCharge(self):
        self.chargeThenSleep(False)
        self.assertEqual([row for row in self.rows() if 17600 <= row[0] <= 17610], [(17600, history.ORIGIN_GAP, None, None, None), (17600, history.ORIGIN_EVENT, 80, 1, 2), (17610, history.ORIGIN_ASLEEP, None, None, None)])
        self.assertEqual(self.recorder.summary(KEY)["drain"]["buckets"][0]["earlyLast"], [30.0, 30.0, 30.0])

    def sleepThenGap(self, lockedThrough):
        self.marker(0, history.ORIGIN_WAKE)
        for i in range(3):
            self.event(i * 3600, 90 - i * 5)
        self.marker(8000, history.ORIGIN_GAP)
        with contextlib.ExitStack() as stack:
            if (lockedThrough):
                stack.enter_context(self.locked())
            self.event(8001, 80)
            self.asleep(8010)
            self.clock.suspend(28800)
            self.marker(36810, history.ORIGIN_GAP)
        self.event(36820, 80)
        self.event(37000, 75)
        self.largeSteps(1)
        return history.largeStepFigures(self.database, 1)[1]

    def testASleepAndAGapTheHistoryCouldntTakeCountNoTimeAsleepTowardsWear(self):
        # the same rows saved as they came give only the first step
        self.assertEqual(self.sleepThenGap(True), [(1, 85, 12.0)])
        self.assertIn((8010, history.ORIGIN_ASLEEP, None, None, None), self.rows())

    def testASleepAndAGapSavedAsTheyCameCountNoTimeAsleepTowardsWear(self):
        self.assertEqual(self.sleepThenGap(False), [(1, 85, 12.0)])

    def testTheSummarySaysWhetherWakesAreVisible(self):
        self.assertTrue(self.recorder.summary(KEY)["wakesVisible"])
        self.recorder.setWakeSupport(KEY, None)
        summary = self.recorder.summary(KEY)
        # the saved flag stands while a lookup hasn't answered, but no wake can be seen until one does
        self.assertEqual((summary["wakeSupport"], summary["wakesVisible"]), (True, False))
        self.recorder.setWakeSupport(KEY, True)
        self.assertTrue(self.recorder.summary(KEY)["wakesVisible"])

    def testAnUnknownKeyIsAnEmptyHistory(self):
        summary = self.recorder.summary("ffffffff")
        self.assertEqual((summary["key"], summary["sessions"], summary["open"], summary["charge"]), ("ffffffff", [], None, []))

    def testAKeyFromAnyAccountIsOnlyEverAValue(self):
        # any local account may send any key, so it's bound as a parameter and never read as SQL
        for key in ("x' or '1'='1", "'; drop table readings; --", "k" * 100000, ""):
            self.assertEqual(self.recorder.summary(key), history.emptyHistory(key))
            self.assertEqual(self.recorder.levels(key, "year"), {"version": history.LEVELS_VERSION, "key": key, "range": "year", "slots": [], "estimated": []})
        with self.recorder.store.transaction():
            self.assertEqual(self.database.execute("select count(*) from mice").fetchone()[0], 1)

    def testNoHistoryFolderMeansUnavailable(self):
        recorder = history.Recorder(None, self.clock, timers=False, monotonic=self.clock.monotonic)
        with self.assertRaises(history.HistoryUnavailable):
            recorder.summary(KEY)

    def testTheReplyIsPlainJson(self):
        self.discharges(3, lambda i: 30.0)
        import json
        self.assertEqual(json.loads(json.dumps(self.recorder.summary(KEY)))["key"], KEY)

    def testABucketNeedsThreeDropsFromASessionToCountIt(self):
        session = self.addSession(history.DISCHARGE, 0, 900)
        self.addStep(session, history.DISCHARGE, 1, 30.0, 75, 74)
        self.addStep(session, history.DISCHARGE, 2, 30.0, 74, 73)
        bucket = self.recorder.summary(KEY)["drain"]["buckets"][0]
        self.assertEqual((bucket["bucket"], bucket["sessions"]), (80, 0))

    def testABucketIsReadyAtFortyTwoSessions(self):
        self.discharges(41, lambda i: 30.0)
        bucket = self.recorder.summary(KEY)["drain"]["buckets"][0]
        self.assertEqual((bucket["sessions"], bucket["first"], bucket["last"]), (41, 30.0, None))
        self.discharges(1, lambda i: 30.0)
        self.assertEqual(self.recorder.summary(KEY)["drain"]["buckets"][0]["last"], [30.0, 30.0, 30.0])

    def testTheBaselineIsTheFirstTwentyAndTheWindowsEndAtTheNewestThree(self):
        self.discharges(42, lambda i: float(i))
        bucket = self.recorder.summary(KEY)["drain"]["buckets"][0]
        # medians of 0..19, 22..41, 21..40, and 20..39
        self.assertEqual((bucket["first"], bucket["last"]), (9.5, [31.5, 30.5, 29.5]))

    def testTheEarlyCheckIsntReadyAtElevenSessions(self):
        self.discharges(11, lambda i: float(i))
        bucket = self.recorder.summary(KEY)["drain"]["buckets"][0]
        # the early baseline is the median of 0..4, while its windows need 5 + 5 + 2 sessions
        self.assertEqual((bucket["sessions"], bucket["earlyFirst"], bucket["earlyLast"], bucket["first"]), (11, 2.0, None, None))

    def testTheEarlyCheckIsReadyAtTwelveSessions(self):
        self.discharges(12, lambda i: float(i))
        bucket = self.recorder.summary(KEY)["drain"]["buckets"][0]
        # medians of 0..4, 7..11, 6..10, and 5..9
        self.assertEqual((bucket["earlyFirst"], bucket["earlyLast"], bucket["last"]), (2.0, [9.0, 8.0, 7.0], None))

    def testTheEarlyWindowsKeepFollowingTheNewestSessions(self):
        self.discharges(42, lambda i: float(i))
        bucket = self.recorder.summary(KEY)["drain"]["buckets"][0]
        # medians of 0..4, 37..41, 36..40, and 35..39
        self.assertEqual((bucket["earlyFirst"], bucket["earlyLast"]), (2.0, [39.0, 38.0, 37.0]))

    def testTheEarlyCheckTakesSessionsInTheOrderTheyWereSaved(self):
        # a clock set back gives a newer session dates before an older one's, as the first and last sessions here
        def dates(i):
            return {0: 11, 11: 0}.get(i, i) * 1000

        for i in range(12):
            session = self.addSession(history.DISCHARGE, dates(i), dates(i) + 900)
            charge = self.addSession(history.CHARGE, dates(i) + 500, dates(i) + 900, 20, 80)
            for j in range(3):
                self.addStep(session, history.DISCHARGE, dates(i) + j + 1, float(i), 75 - j, 74 - j)
                self.addStep(charge, history.CHARGE, dates(i) + 500 + j, float(i), 25 + j, 26 + j)
        summary = self.recorder.summary(KEY)
        for bucket in (summary["drain"]["buckets"][0], summary["charge"][0]["buckets"][0]):
            # medians of 0..4, 7..11, 6..10, and 5..9
            self.assertEqual((bucket["earlyFirst"], bucket["earlyLast"]), (2.0, [9.0, 8.0, 7.0]))

    def testDropsGoToTheBucketTheirStartFallsIn(self):
        for fromPercent, bucket in ((80, 80), (71, 80), (70, 70), (21, 30)):
            self.assertEqual(history.drainBucket(fromPercent), bucket)
        for fromPercent, bucket in ((20, 20), (29, 20), (79, 70)):
            self.assertEqual(history.chargeBucket(fromPercent), bucket)
        self.assertEqual((history.drainBucket(81), history.drainBucket(20), history.chargeBucket(80), history.chargeBucket(19)), (None, None, None, None))

    def testADropThatEndsBelowTheBandIsLeftOut(self):
        session = self.addSession(history.DISCHARGE, 0, 900)
        for j in range(3):
            self.addStep(session, history.DISCHARGE, j + 1, 30.0, 21, 19)
        self.assertEqual(self.recorder.summary(KEY)["drain"]["buckets"][-1]["sessions"], 0)

    def testBrokenDropsAreLeftOut(self):
        session = self.addSession(history.DISCHARGE, 0, 900)
        for j in range(3):
            self.addStep(session, history.DISCHARGE, j + 1, 30.0, 75 - j, 74 - j, unbroken=0)
        self.assertEqual(self.recorder.summary(KEY)["drain"]["buckets"][0]["sessions"], 0)

    def testChargeFiguresAreKeptPerKindOfPower(self):
        for power in (2, 1):
            session = self.addSession(history.CHARGE, power * 10000, power * 10000 + 900, 20, 80, power=power)
            for j in range(3):
                self.addStep(session, history.CHARGE, power * 10000 + j + 1, 0.5 * power, 25 + j, 26 + j)
        charge = self.recorder.summary(KEY)["charge"]
        # in the order the sessions were saved, whatever their dates
        self.assertEqual([(entry["power"], entry["buckets"][0]["sessions"]) for entry in charge], [(2, 1), (1, 1)])

    def testTheWearCheckReadsOnlyTheSavedSourcesSessions(self):
        self.discharges(5, lambda i: 10.0)
        with self.recorder.store.transaction():
            self.database.execute("update sessions set source = 'upower'")
            self.database.execute("update mice set source = 'hidpp'")
        summary = self.recorder.summary(KEY)
        self.assertEqual(sum(entry.get("sessions", 0) for entry in summary["drain"]["buckets"]), 0)

    def testASwitchBackCountsThatSourcesEarlierSessionsAgain(self):
        self.discharges(5, lambda i: 10.0)
        later = self.addSession(history.DISCHARGE, 10000, 10900, source="upower")
        for j in range(3):
            self.addStep(later, history.DISCHARGE, 10001 + j, 9.0, 75 - j, 74 - j)
        summary = self.recorder.summary(KEY)
        self.assertEqual(sum(entry.get("sessions", 0) for entry in summary["drain"]["buckets"]), 5)

    def testAClockSetBackAfterASwitchLetsNoOtherSourceIn(self):
        old = self.addSession(history.DISCHARGE, 50000, 50900, source="upower")
        for j in range(3):
            self.addStep(old, history.DISCHARGE, 50001 + j, 9.0, 75 - j, 74 - j)
        self.discharges(1, lambda i: 10.0)
        summary = self.recorder.summary(KEY)
        self.assertEqual(sum(entry.get("sessions", 0) for entry in summary["drain"]["buckets"]), 1)

    def switchedAfterTwelveDischarges(self):
        # twelve HID++ discharges and then UPower's reading, so a wear check that mixed the sources would have a HID++ baseline for UPower
        self.discharges(12, lambda i: 10.0)
        self.upower(15000, 65)
        self.assertIsNone(self.recorder.summary(KEY)["drain"]["buckets"][0]["earlyFirst"])
        self.recorder.stop()
        self.recorder = history.Recorder(self.folder, self.clock, timers=False, monotonic=self.clock.monotonic, boottime=self.clock.boottime)

    def testALockedOpenKeepsTheWearCheckToTheSavedSource(self):
        self.switchedAfterTwelveDischarges()
        # twelve UPower discharges at their own pace, which the check has to find while the open can't save
        with self.db() as db:
            for i in range(12):
                at = START + 20000 + i * 1000
                session = db.execute("insert into sessions (mouseId, kind, startAt, endAt, startPercent, endPercent, power, readingCount, slowCount, errorCount, inferred, source) values (1, 0, ?, ?, 80, 20, 0, 0, 0, 0, 0, 'upower')", (at, at + 900)).lastrowid
                for j in range(3):
                    db.execute("insert into steps (mouseId, kind, at, seq, minutesPerPercent, fromPercent, toPercent, power, unbroken, session) values (1, 0, ?, 0, 20.0, ?, ?, 0, 1, ?)", (at + j + 1, 75 - j, 74 - j, session))
        with self.locked():
            summary = self.recorder.summary(KEY)
        self.assertFalse(self.recorder.store.canSave())
        self.assertTrue(self.recorder.store.sessionSource)
        self.assertEqual(summary["source"], "upower")
        bucket = summary["drain"]["buckets"][0]
        self.assertEqual((bucket["sessions"], bucket["earlyFirst"], bucket["earlyLast"]), (12, 20.0, [20.0, 20.0, 20.0]))

    def testAHistoryWithoutTheSourceColumnHoldsBackTheWearCheck(self):
        self.switchedAfterTwelveDischarges()
        with self.db() as db:
            db.execute("alter table sessions drop column source")
        with mock.patch.object(history.Store, "addColumn", side_effect=lambda *args, **kwargs: (False, False)):
            summary = self.recorder.summary(KEY)
        self.assertFalse(self.recorder.store.sessionSource)
        self.assertEqual(summary["source"], "upower")
        self.assertEqual(sum(entry["sessions"] for entry in summary["drain"]["buckets"]), 0)
        # the chart's figures are the mouse's own whichever source saw them, so they stay
        self.assertTrue(summary["monthly"])

    def testTheRisesBehindTheChargeFiguresComeFromTheSavedSource(self):
        charge = self.addSession(history.CHARGE, 0, 900, 20, 80, source="upower")
        for j in range(3):
            self.addStep(charge, history.CHARGE, j + 1, 2.0, 30 + j, 31 + j)
        self.assertEqual(self.recorder.summary(KEY)["charge"], [])

    def testLargeStepDropsWaitForTheFirstWakeOfTheirOwnRun(self):
        # UPower, then HID++ with a wake, then UPower again whose discharge began before UPower's own first wake
        self.addSession(history.DISCHARGE, 0, 900, source="upower")
        self.addSession(history.DISCHARGE, 1000, 1900, source="hidpp")
        self.addReadingRow(1500, history.ORIGIN_WAKE)
        newest = self.addSession(history.DISCHARGE, 2000, 9000, 80, 20, source="upower")
        self.addReadingRow(5000, history.ORIGIN_WAKE)
        # a whole step at 75, settled half an hour after the start and fallen into and out of, which HID++'s wake lets in
        self.addReadingRow(2001, history.ORIGIN_UPOWER, 80)
        self.addReadingRow(4000, history.ORIGIN_UPOWER, 75)
        self.addReadingRow(4600, history.ORIGIN_UPOWER, 70)
        with self.recorder.store.transaction():
            self.database.execute("update mice set source = 'upower'")
        estimates, drops = history.largeStepFigures(self.database, 1)
        self.assertNotEqual([drop for drop in drops if drop[0] == newest], [])
        estimates, drops = history.largeStepFigures(self.database, 1, "upower")
        self.assertEqual([drop for drop in drops if drop[0] == newest], [])

    def upowerStepDischarge(self, startAt):
        # a whole UPower step at 75, settled half an hour after the start and fallen into and out of
        session = self.addSession(history.DISCHARGE, startAt, startAt + 9000, 80, 70, source="upower")
        self.addReadingRow(startAt + 1, history.ORIGIN_UPOWER, 80)
        self.addReadingRow(startAt + 2000, history.ORIGIN_UPOWER, 75)
        self.addReadingRow(startAt + 2600, history.ORIGIN_UPOWER, 70)
        return session

    def testASwitchBackKeepsTheEarlierRunsLargeStepDrops(self):
        self.addReadingRow(0, history.ORIGIN_WAKE)
        first = self.upowerStepDischarge(0)
        self.addSession(history.DISCHARGE, 10000, 10900, source="hidpp")
        self.addSession(history.DISCHARGE, 11000, 11900, source="upower")
        self.assertNotEqual([drop for drop in history.largeStepFigures(self.database, 1)[1] if drop[0] == first], [])
        self.assertNotEqual([drop for drop in history.largeStepFigures(self.database, 1, "upower")[1] if drop[0] == first], [])

    def testRightAfterASwitchTheEarlierRunsLargeStepDropsStillCount(self):
        # the other source's session is the newest, and no session of the saved source has come since
        self.addReadingRow(0, history.ORIGIN_WAKE)
        first = self.upowerStepDischarge(0)
        self.addSession(history.DISCHARGE, 10000, None, source="hidpp")
        self.assertNotEqual([drop for drop in history.largeStepFigures(self.database, 1)[1] if drop[0] == first], [])
        self.assertNotEqual([drop for drop in history.largeStepFigures(self.database, 1, "upower")[1] if drop[0] == first], [])

    def testARunWithNoWakeGivesNoLargeStepDrops(self):
        self.addSession(history.DISCHARGE, 0, 900, source="hidpp")
        self.addReadingRow(100, history.ORIGIN_WAKE)
        session = self.upowerStepDischarge(1000)
        self.assertNotEqual([drop for drop in history.largeStepFigures(self.database, 1)[1] if drop[0] == session], [])
        self.assertEqual(history.largeStepFigures(self.database, 1, "upower")[1], [])

    def testADischargeHoldingTheOtherSourcesReadingsGivesNoWearDrop(self):
        # the session runs past the brief's 70 at 3000, since a whole step there needs a fall out of it inside the session
        self.addSession(history.DISCHARGE, 0, 4200, 80, 60, readingCount=0)
        self.addReadingRow(0, history.ORIGIN_WAKE)
        self.addReadingRow(10, history.ORIGIN_EVENT, 80)
        self.addReadingRow(1500, history.ORIGIN_UPOWER, 75)
        self.addReadingRow(3000, history.ORIGIN_EVENT, 70)
        # a fall out of 70 and one more, so 70 is a whole step entered from UPower's 75 when the sources aren't checked
        self.addReadingRow(3600, history.ORIGIN_EVENT, 65)
        self.addReadingRow(4200, history.ORIGIN_EVENT, 60)
        self.assertNotEqual(history.largeStepFigures(self.database, 1)[1], [])
        self.assertEqual(history.largeStepFigures(self.database, 1, "hidpp")[1], [])

    def testTheChartsMonthlyEstimatesKeepTheUnscopedLargeSteps(self):
        # twenty large steps saved under UPower and none under HID++ still mark the mouse as a large step mouse for the chart, and its woken whole discharge still gives the month its estimate
        self.largeSteps(self.awakeDischarge(source="upower"))
        self.assertTrue(self.recorder.summary(KEY)["drain"]["largeSteps"])
        self.assertEqual(self.monthDrain(), [("2027-01", 8.0)])

    def testTheWearCheckGetsItsOwnLargeStepsFlagAfterAFineDrop(self):
        # coarse HID++ discharges, then a fine UPower drop and a return to HID++, so the newest steps of both sources aren't all large while HID++'s own still are
        for i in range(12):
            self.largeSteps(self.stepDischarge((85, 80, 75, 70, 65, 60, 55, 50), i * 40000), 1 + i * 40000)
        self.recorder.setWakeSupport(KEY, True)
        self.upower(500000, 52)
        self.upower(501000, 51)
        self.event(502000, 50)
        drain = self.recorder.summary(KEY)["drain"]
        self.assertEqual((drain["largeSteps"], drain["wearLargeSteps"]), (False, True))
        bucket = drain["buckets"][0]
        self.assertEqual((bucket["sessions"], bucket["earlyFirst"], bucket["earlyLast"]), (12, 12.0, [12.0, 12.0, 12.0]))

    def largeSteps(self, session, at=1):
        for j in range(history.LARGE_STEP_COUNT):
            self.addStep(session, history.DISCHARGE, at + j, 60.0, 100 - 5 * (j % 18), 95 - 5 * (j % 18), unbroken=0)

    def awakeDischarge(self, endAt=36000, endPercent=60, lastPercent=60, woke=True, source="hidpp"):
        # awake from 0 to 1 h, 2 to 3 h, 5 to 6 h, and 8 to 10 h, where the level fell from 90 to 80 across the gap that ends the hour from 2 to 3 h, so neither those 10 points nor that hour count, which leaves 4 hours for the 30 points watched
        session = self.addSession(history.DISCHARGE, 0, endAt, 100, endPercent, source=source)
        event = history.ORIGIN_UPOWER if source == "upower" else history.ORIGIN_EVENT
        read = history.ORIGIN_UPOWER if source == "upower" else history.ORIGIN_READ
        if (woke):
            self.addReadingRow(0, history.ORIGIN_WAKE)
        self.addReadingRow(0, event, percent=100)
        self.addReadingRow(3600, history.ORIGIN_ASLEEP)
        self.addReadingRow(7200, read, percent=90)
        self.addReadingRow(10800, history.ORIGIN_GAP)
        self.addReadingRow(18000, event, percent=80)
        self.addReadingRow(21600, history.ORIGIN_ASLEEP)
        self.addReadingRow(28800, history.ORIGIN_WAKE)
        self.addReadingRow(36000, event, percent=lastPercent)
        return session

    def monthDrain(self):
        return [(month["month"], month["drain"]) for month in self.recorder.summary(KEY)["monthly"]]

    def testALargeStepsMouseGetsItsUseFromAwakeTime(self):
        self.largeSteps(self.awakeDischarge())
        self.assertEqual(self.monthDrain(), [("2027-01", 8.0)])

    def testTheOpenDischargeCountsUpToItsNewestReading(self):
        self.largeSteps(self.awakeDischarge(endAt=None, endPercent=None))
        self.assertEqual(self.monthDrain(), [("2027-01", 8.0)])

    def testASleepAfterTheOpenDischargesNewestReadingAddsNoTime(self):
        self.largeSteps(self.awakeDischarge(endAt=None, endPercent=None))
        self.addReadingRow(36000 + 9 * 3600, history.ORIGIN_ASLEEP)
        self.assertEqual(self.monthDrain(), [("2027-01", 8.0)])

    def testAWakeWithNoSleepBeforeItLeavesOutTheTimeSinceTheLastRow(self):
        # the wake says the mouse slept, so the 12 hours from its last reading until then aren't use
        session = self.addSession(history.DISCHARGE, 0, 50400, 100, 60)
        self.addReadingRow(0, history.ORIGIN_WAKE)
        self.addReadingRow(0, percent=100)
        self.addReadingRow(3600, percent=70)
        self.addReadingRow(46800, history.ORIGIN_WAKE)
        self.addReadingRow(46800, percent=70)
        self.addReadingRow(50400, percent=60)
        self.largeSteps(session)
        self.assertEqual(self.monthDrain(), [("2027-01", 3.0)])

    def testAWholeStepLeavesOutTheTimeBeforeAWakeWithNoSleep(self):
        self.addSession(history.DISCHARGE, 0, 57600, 90, 70)
        self.addReadingRow(0, history.ORIGIN_WAKE)
        for at, percent in ((0, 90), (3600, 85), (5400, 85)):
            self.addReadingRow(at, percent=percent)
        # the 12 hours before this wake were a sleep nobody saw
        self.addReadingRow(48600, history.ORIGIN_WAKE)
        for at, percent in ((48600, 85), (50400, 80), (54000, 75), (57600, 70)):
            self.addReadingRow(at, percent=percent)
        estimates, drops = history.largeStepFigures(self.database, 1)
        self.assertEqual([(percent, minutes) for sessionId, percent, minutes in drops], [(85, 12.0), (80, 12.0), (75, 12.0)])

    def gapDischarge(self, afterGap, last):
        # watched from 0 to 2 h falling 100 to 80, away, then watched for an hour more
        session = self.addSession(history.DISCHARGE, 0, 23600, 100, last)
        self.addReadingRow(0, history.ORIGIN_WAKE)
        self.addReadingRow(0, percent=100)
        self.addReadingRow(7200, percent=80)
        self.addReadingRow(7200, history.ORIGIN_GAP)
        self.addReadingRow(20000, percent=afterGap)
        self.addReadingRow(23600, percent=last)
        self.largeSteps(session)

    def testTheEstimateLeavesOutPointsUsedAcrossAGap(self):
        # 3 watched hours over the 30 watched points, while the 30 points lost while away aren't in them
        self.gapDischarge(50, 40)
        self.assertEqual(self.monthDrain(), [("2027-01", 6.0)])

    def testPointsUsedAcrossAGapDontCountTowardsAnEstimate(self):
        # 20 of the 45 points fell while nobody watched, which leaves too few for an estimate
        self.gapDischarge(60, 55)
        self.assertEqual(self.monthDrain(), [("2027-01", None)])

    def stepDischarge(self, percents, startAt=0, woke=True):
        # an awake discharge falling one step of 5 every hour
        session = self.addSession(history.DISCHARGE, startAt, startAt + 3600 * (len(percents) - 1), percents[0], percents[-1])
        if (woke):
            self.addReadingRow(startAt, history.ORIGIN_WAKE)
        for hour, percent in enumerate(percents):
            self.addReadingRow(startAt + hour * 3600, percent=percent)
        return session

    def testALargeStepsMouseGetsItsWearFiguresFromWholeSteps(self):
        self.largeSteps(self.stepDischarge((85, 80, 75, 70, 65)))
        buckets = {entry["bucket"]: entry["sessions"] for entry in self.recorder.summary(KEY)["drain"]["buckets"]}
        # 80 and 75 are whole steps in the 71 to 80 range, and 70 in the 61 to 70, while 85 and 65 weren't seen whole
        self.assertEqual(buckets, {80: 1, 70: 1, 60: 0, 50: 0, 40: 0, 30: 0})

    def testAStepAfterAReboundIsntWhole(self):
        session = self.stepDischarge((85, 80, 75, 80, 75, 70, 65))
        self.largeSteps(session)
        buckets = {entry["bucket"]: entry["sessions"] for entry in self.recorder.summary(KEY)["drain"]["buckets"]}
        self.assertEqual(buckets[70], 1)
        estimates, drops = history.largeStepFigures(self.database, 1)
        self.assertEqual([(percent, minutes) for sessionId, percent, minutes in drops], [(80, 12.0), (70, 12.0)])

    def stepsAfterACharge(self, firstAt, power):
        self.addSession(history.DISCHARGE, 100, firstAt + 400, 90, 65)
        self.addReadingRow(0, history.ORIGIN_WAKE)
        self.addReadingRow(100, percent=90, charging=hidpp.CHARGING_FULL, power=2)
        for i, percent in enumerate((85, 80, 75, 70, 65)):
            self.addReadingRow(firstAt + 100 * i, percent=percent, power=power)
        estimates, drops = history.largeStepFigures(self.database, 1)
        return [percent for sessionId, percent, minutes in drops]

    def testStepsWhileTheLevelSettlesAfterAChargeArentWhole(self):
        # steps a few minutes long in the half hour after the charger, the way the 1% drops aren't measured then either
        self.assertEqual(self.stepsAfterACharge(200, 0), [])

    def testStepsOnExternalPowerArentWhole(self):
        self.assertEqual(self.stepsAfterACharge(3700, 2), [])

    def testAStepFallenBackThroughAfterAReboundIsntWhole(self):
        self.addSession(history.DISCHARGE, 0, 14800, 85, 65)
        self.addReadingRow(0, history.ORIGIN_WAKE)
        # the level came back three steps and fell through them again in minutes
        for at, percent in ((0, 85), (3600, 80), (7200, 75), (10800, 70), (14400, 85), (14500, 80), (14600, 75), (14700, 70), (14800, 65)):
            self.addReadingRow(at, percent=percent)
        estimates, drops = history.largeStepFigures(self.database, 1)
        self.assertEqual([(percent, minutes) for sessionId, percent, minutes in drops], [(80, 12.0), (75, 12.0)])

    def testAStepFallenIntoOrOutOfAcrossAGapIsntWhole(self):
        session = self.addSession(history.DISCHARGE, 0, 27200, 90, 65)
        self.addReadingRow(0, history.ORIGIN_WAKE)
        for at, percent in ((0, 90), (3600, 85), (7200, 80)):
            self.addReadingRow(at, percent=percent)
        # the mouse was away, such as on another computer, and came back a step lower
        self.addReadingRow(7300, history.ORIGIN_GAP)
        for at, percent in ((20000, 75), (23600, 70), (27200, 65)):
            self.addReadingRow(at, percent=percent)
        estimates, drops = history.largeStepFigures(self.database, 1)
        self.assertEqual([(percent, minutes) for sessionId, percent, minutes in drops], [(85, 12.0), (70, 12.0)])

    def testAStepThatGoesOnAcrossAGapAtTheSameLevelIsntWhole(self):
        self.addSession(history.DISCHARGE, 0, 21202, 90, 65)
        self.addReadingRow(0, history.ORIGIN_WAKE)
        for at, percent in ((0, 90), (3600, 85), (7200, 80)):
            self.addReadingRow(at, percent=percent)
        # the mouse was away and came back at the same level, and 3 watched seconds can't say how long the 80 took
        self.addReadingRow(7201, history.ORIGIN_GAP)
        for at, percent in ((14000, 80), (14002, 75), (17602, 70), (21202, 65)):
            self.addReadingRow(at, percent=percent)
        estimates, drops = history.largeStepFigures(self.database, 1)
        self.assertEqual([(percent, minutes) for sessionId, percent, minutes in drops], [(85, 12.0), (75, 12.0), (70, 12.0)])

    def testAStepWatchedForAnHourAcrossAnOvernightGapIsWhole(self):
        self.addSession(history.DISCHARGE, 0, 44100, 90, 70)
        self.addReadingRow(0, history.ORIGIN_WAKE)
        for at, percent in ((0, 90), (3600, 85), (7200, 80), (9900, 80)):
            self.addReadingRow(at, percent=percent)
        # the computer was off for 8 hours, and the 80 was watched for 45 minutes before that and 30 after
        self.addReadingRow(9900, history.ORIGIN_GAP)
        for at, percent in ((38700, 80), (40500, 75), (44100, 70)):
            self.addReadingRow(at, percent=percent)
        estimates, drops = history.largeStepFigures(self.database, 1)
        self.assertEqual([(percent, minutes) for sessionId, percent, minutes in drops], [(85, 12.0), (80, 15.0), (75, 12.0)])

    def testAStepGoesOnAcrossASleepAtTheSameLevel(self):
        self.addSession(history.DISCHARGE, 0, 17999, 90, 70)
        self.addReadingRow(0, history.ORIGIN_WAKE)
        for at, percent in ((0, 90), (3600, 85), (5400, 85)):
            self.addReadingRow(at, percent=percent)
        # a step of 5 nearly always spans a sleep, so one at the same level after it is still whole
        self.addReadingRow(5401, history.ORIGIN_ASLEEP)
        self.addReadingRow(9000, history.ORIGIN_WAKE)
        for at, percent in ((9000, 85), (10799, 80), (14399, 75), (17999, 70)):
            self.addReadingRow(at, percent=percent)
        estimates, drops = history.largeStepFigures(self.database, 1)
        self.assertEqual([(percent, minutes) for sessionId, percent, minutes in drops], [(85, 12.0), (80, 12.0), (75, 12.0)])

    def testALargeStepsMouseThatDoesntShowItsWakesGetsNoDrainFigures(self):
        with self.recorder.store.transaction():
            self.database.execute("update mice set wakeSupport = 0 where id = 1")
        session = self.awakeDischarge()
        self.largeSteps(session)
        self.stepDischarge((85, 80, 75, 70, 65), startAt=40000)
        summary = self.recorder.summary(KEY)
        # its readings can't tell idle time from use, so they give no hours of use and no wear figures
        self.assertEqual([(month["month"], month["drain"]) for month in summary["monthly"]], [("2027-01", None)])
        self.assertEqual([entry["sessions"] for entry in summary["drain"]["buckets"]], [0, 0, 0, 0, 0, 0])

    def testADischargeFromBeforeTheMouseWasSeenWakingIsntCounted(self):
        # a UPower mouse shows its wakes only from the first one seen, and before that its idle time read as use
        session = self.awakeDischarge(woke=False)
        self.largeSteps(session)
        self.stepDischarge((85, 80, 75, 70, 65), startAt=40000)
        summary = self.recorder.summary(KEY)
        self.assertEqual([(month["month"], month["drain"]) for month in summary["monthly"]], [("2027-01", None)])
        buckets = {entry["bucket"]: entry["sessions"] for entry in summary["drain"]["buckets"]}
        self.assertEqual(buckets, {80: 1, 70: 1, 60: 0, 50: 0, 40: 0, 30: 0})
        estimates, drops = history.largeStepFigures(self.database, 1)
        self.assertEqual(sorted(sessionId for sessionId, percent, minutes in drops), [2, 2, 2])

    def testAMouseWithSmallStepsKeepsItsDropFigures(self):
        session = self.stepDischarge((85, 80, 75, 70, 65))
        self.assertEqual([entry["sessions"] for entry in self.recorder.summary(KEY)["drain"]["buckets"]], [0, 0, 0, 0, 0, 0])

    def chargeRises(self, power=1):
        charge = self.addSession(history.CHARGE, 1000, 5000, 20, 90, power=power)
        for j, (fromPercent, minutes) in enumerate(((20, 1.0), (25, 1.0), (30, 2.0), (80, 3.0), (85, 3.0))):
            self.addStep(charge, history.CHARGE, 1001 + j, minutes, fromPercent, fromPercent + 5, power=power)

    def testALargeStepsMouseCountsEachRiseTowardsItsChargingCheck(self):
        self.largeSteps(self.addSession(history.DISCHARGE, 0, 900))
        self.chargeRises()
        summary = self.recorder.summary(KEY)
        self.assertEqual([(entry["bucket"], entry["sessions"]) for entry in summary["charge"][0]["buckets"]], [(20, 1), (30, 1), (40, 0), (50, 0), (60, 0), (70, 0)])
        self.assertEqual(summary["chargeProfile"], [[1, [[20, 1.0], [30, 2.0], [80, 3.0]]]])

    def testAMouseWithSmallStepsGetsNoChargeProfile(self):
        self.chargeRises()
        summary = self.recorder.summary(KEY)
        self.assertEqual([entry["sessions"] for entry in summary["charge"][0]["buckets"]], [0, 0, 0, 0, 0, 0])
        self.assertEqual(summary["chargeProfile"], [])

    def testTheOpenSummaryNamesItsPower(self):
        self.addSession(history.CHARGE, 0, None, 20, None, power=2)
        self.assertEqual(self.recorder.summary(KEY)["open"]["power"], 2)

    def testAShortDischargeGivesNoEstimate(self):
        self.largeSteps(self.awakeDischarge(endPercent=80, lastPercent=80))
        self.assertEqual(self.monthDrain(), [("2027-01", None)])

    def testAMouseWithSmallStepsGetsNoEstimate(self):
        self.awakeDischarge()
        self.assertEqual(self.monthDrain(), [("2027-01", None)])

    def testAMeasuredMonthKeepsItsFigure(self):
        session = self.awakeDischarge()
        for j in range(history.MONTH_DRAIN_STEPS):
            self.addStep(session, history.DISCHARGE, 100 + j, 30.0, 75 - j, 74 - j)
        # the steps of 5 come after the measured drops, so the mouse still reads as one in large steps and its month has an estimate of its own
        self.largeSteps(session, at=200)
        self.assertEqual(history.largeStepFigures(self.database, 1)[0], {"2027-01": 8.0})
        self.assertTrue(self.recorder.summary(KEY)["drain"]["largeSteps"])
        self.assertEqual(self.monthDrain(), [("2027-01", 30.0)])

    def testAMouseInFivePointStepsDrawsASmoothLine(self):
        self.clock.now = START + 8 * 3600
        session = self.addSession(history.DISCHARGE, 0, None, 90, None)
        for hour, percent in enumerate((90, 85, 80, 75, 70)):
            self.addReadingRow(hour * 3600, percent=percent)
            self.addReadingRow(hour * 3600 + 1800, history.ORIGIN_READ, percent=percent)
            if (hour > 0):
                self.addStep(session, history.DISCHARGE, hour * 3600, 12.0, percent + 5, percent, unbroken=0)
        week = [slot[1] for slot in self.recorder.levels(KEY, "week")["slots"] if slot[1] is not None]
        day = [slot[1] for slot in self.recorder.levels(KEY, "day")["slots"] if slot[1] is not None]
        self.assertEqual(week, [85, 75, 70, 70])
        self.assertEqual(day, [93, 90, 88, 85, 83, 80, 78, 75, 73, 70, 70, 70, 70, 70, 70, 70])
        month = [slot[1] for slot in self.recorder.levels(KEY, "month")["slots"] if slot[1] is not None]
        self.assertEqual(month, [70])
        self.assertEqual(self.recorder.levels(KEY, "week")["slots"], self.recorder.summary(KEY)["recent"])

    def testAReadingWithNoPercentLeavesTheSmoothMonthLikeTheWeek(self):
        self.clock.now = START + 8 * 3600
        session = self.addSession(history.DISCHARGE, 0, None, 90, None)
        for hour, percent in enumerate((90, 85, 80, 75, 70)):
            self.addReadingRow(hour * 3600, percent=percent)
            self.addReadingRow(hour * 3600 + 1800, history.ORIGIN_READ, percent=percent)
            if (hour > 0):
                self.addStep(session, history.DISCHARGE, hour * 3600, 12.0, percent + 5, percent, unbroken=0)
        # a mouse on the older battery feature reports a level of 0 while charging as unknown
        self.addReadingRow(5 * 3600, percent=None, charging=hidpp.CHARGING_CHARGING)
        month = self.recorder.levels(KEY, "month")["slots"]
        week = self.recorder.levels(KEY, "week")["slots"]
        self.assertEqual(len(month), 60)
        self.assertEqual((month[-1][1:4], week[-1][1:4]), ([70, None, None], [70, None, None]))
        self.assertEqual(len(self.recorder.levels(KEY, "day")["slots"]), 48)

    def testTheSmoothMonthKeepsARoughLevelTheWayTheYearDoes(self):
        self.clock.now = START + 8 * 3600
        session = self.addSession(history.DISCHARGE, 0, None, 90, None)
        for hour, percent in enumerate((90, 85, 80, 75, 70)):
            self.addReadingRow(hour * 3600, percent=percent)
            self.addReadingRow(hour * 3600 + 1800, history.ORIGIN_READ, percent=percent)
            if (hour > 0):
                self.addStep(session, history.DISCHARGE, hour * 3600, 12.0, percent + 5, percent, unbroken=0)
        # a reading with only a rough level still says where the mouse stood
        with self.recorder.store.transaction():
            self.database.execute("insert into readings (mouseId, at, seq, percent, level, charging, power, origin) values (1, ?, 0, null, 'critical', 0, 0, ?)", (START + 5 * 3600, history.ORIGIN_EVENT))
        month = self.recorder.levels(KEY, "month")["slots"]
        self.assertEqual(month[-1][1:3], [None, "critical"])
        year = self.recorder.levels(KEY, "year")["slots"]
        self.assertEqual([slot[1] for slot in year if slot[1] is not None], [10])

    def testThreeDropsInFivesArentEnoughToSmooth(self):
        self.clock.now = START + 8 * 3600
        session = self.addSession(history.DISCHARGE, 0, None, 90, None)
        for hour, percent in enumerate((90, 85, 80, 75)):
            self.addReadingRow(hour * 3600, percent=percent)
            if (hour > 0):
                self.addStep(session, history.DISCHARGE, hour * 3600, 12.0, percent + 5, percent, unbroken=0)
        day = [slot[1] for slot in self.recorder.levels(KEY, "day")["slots"] if slot[1] is not None]
        self.assertEqual(day[:4], [90, 90, 85, 85])

    def testAPaceComesOnlyFromSingleSteps(self):
        rows = [(0, history.ORIGIN_EVENT, 90, 0, 0), (3600, history.ORIGIN_EVENT, 70, 0, 0), (7200, history.ORIGIN_EVENT, 60, 0, 0)]
        # with no single step there is no pace, so the open 60 holds its level
        self.assertEqual(history.smoothPercents(rows), [90, 72.5, 60])

    def testAnUnwatchedStretchIsFilledFromTheLevelsAroundIt(self):
        self.clock.now = START + 8 * 3600
        self.addReadingRow(0, percent=80)
        self.addReadingRow(3600, history.ORIGIN_GAP)
        self.addReadingRow(6 * 3600, percent=70)
        day = self.recorder.levels(KEY, "day")
        values = [slot[1] for slot in day["slots"] if slot[1] is not None]
        self.assertEqual(values[:13], [80, 80, 79, 78, 77, 76, 75, 75, 74, 73, 72, 71, 70])
        first = next(index for index, slot in enumerate(day["slots"]) if slot[1] is not None)
        self.assertEqual(day["estimated"], list(range(first + 2, first + 12)))
        summary = self.recorder.summary(KEY)
        week = self.recorder.levels(KEY, "week")
        self.assertEqual((week["slots"], week["estimated"]), (summary["recent"], summary["recentEstimated"]))
        # the week's first slot after the reading holds the gap too, so its run starts from that reading
        self.assertEqual([week["slots"][index][1] for index in week["estimated"]], [78, 75, 73])

    def testAMonthSlotGapIsFilledToo(self):
        self.clock.now = START + 30 * 24 * 60 * 60
        self.addReadingRow(0, percent=80)
        self.addReadingRow(3600, history.ORIGIN_GAP)
        self.addReadingRow(40 * 3600, percent=70)
        month = self.recorder.levels(KEY, "month")
        # the month's slots are twelve hours long and the 0th starts at START, and it ends after the gap
        self.assertEqual([slot[1] for slot in month["slots"][:4]], [78, 75, 73, 70])
        self.assertEqual(month["estimated"], [0, 1, 2])

    def testAStretchWithNothingAfterItStaysEmpty(self):
        self.clock.now = START + 8 * 3600
        self.addReadingRow(0, percent=80)
        self.addReadingRow(3600, history.ORIGIN_GAP)
        day = self.recorder.levels(KEY, "day")
        self.assertEqual([slot[1] for slot in day["slots"] if slot[1] is not None], [80, 80])
        self.assertEqual(day["estimated"], [])

    def testAMouseWithFinerStepsKeepsItsReadings(self):
        self.clock.now = START + 8 * 3600
        session = self.addSession(history.DISCHARGE, 0, None, 90, None)
        for hour, percent in enumerate((90, 86, 81, 75, 70)):
            self.addReadingRow(hour * 3600, percent=percent)
            if (hour > 0):
                self.addStep(session, history.DISCHARGE, hour * 3600, 12.0, percent + 1, percent, unbroken=0)
        day = [slot[1] for slot in self.recorder.levels(KEY, "day")["slots"] if slot[1] is not None]
        self.assertEqual(day[:9], [90, 90, 86, 86, 81, 81, 75, 75, 70])

    def testLargeStepsNeedsTwentyDropsOfFiveOrMore(self):
        session = self.addSession(history.DISCHARGE, 0)
        for j in range(19):
            self.addStep(session, history.DISCHARGE, j + 1, 60.0, 100 - 5 * j, 95 - 5 * j, unbroken=0)
        self.assertFalse(self.recorder.summary(KEY)["drain"]["largeSteps"])
        self.addStep(session, history.DISCHARGE, 30, 60.0, 5, 0, unbroken=0)
        self.assertTrue(self.recorder.summary(KEY)["drain"]["largeSteps"])

    def testTheOpenSessionGivesItsMedianAtAnyLevel(self):
        session = self.addSession(history.DISCHARGE, 0)
        for j, minutes in enumerate((20.0, 30.0, 40.0)):
            self.addStep(session, history.DISCHARGE, j + 1, minutes, 95 - j, 94 - j)
        self.assertEqual(self.recorder.summary(KEY)["open"], {"kind": history.DISCHARGE, "startAt": START, "startPercent": 80, "power": 0, "median": 30.0, "count": 3})

    def testNoQueryForASummaryOrALevelsReadScansATable(self):
        # a UPower discharge before the woken large step one, so the wear check's run after the switch looks up its own first wake
        self.addSession(history.DISCHARGE, -20000, -10000, source="upower")
        self.largeSteps(self.awakeDischarge())
        statements = []
        self.database.set_trace_callback(statements.append)
        summary = self.recorder.summary(KEY)
        for name in history.LEVEL_RANGES:
            self.recorder.levels(KEY, name)
        self.database.set_trace_callback(None)
        self.assertTrue(any("from steps" in sql for sql in statements))
        # without these the wear queries could stop running and the test would still pass
        self.assertEqual([(month["month"], month["drain"]) for month in summary["monthly"]], [("2027-01", 8.0)])
        self.assertTrue(any("select id, kind, startAt, source from sessions" in sql for sql in statements))
        self.assertTrue(any("and at >= " in sql and "order by at, seq limit 1" in sql for sql in statements))
        scans = [sql for sql in dict.fromkeys(statements) if any(row[3].startswith("SCAN") for row in self.database.execute("explain query plan " + sql))]
        self.assertEqual(scans, [])

    def testTheOpenSessionsStepsAreFoundByTheSessionOnTheMousesKey(self):
        session = self.addSession(history.DISCHARGE, 5000)
        # a reboot that set the clock back dated this step before the session's start
        self.addStep(session, history.DISCHARGE, 4000, 30.0, 75, 74)
        statements = []
        self.database.set_trace_callback(statements.append)
        opened = self.recorder.summary(KEY)["open"]
        self.database.set_trace_callback(None)
        self.assertEqual(opened["count"], 1)
        found = [sql for sql in statements if "from steps" in sql and "session = " in sql]
        self.assertEqual(len(found), 1)
        plan = " ".join(row[3] for row in self.database.execute("explain query plan " + found[0]))
        self.assertIn("SEARCH steps USING PRIMARY KEY (mouseId=? AND kind=?)", plan)

    def testLastChargeAndLastError(self):
        self.addSession(history.CHARGE, 0, 500, 20, 80, power=2, readingCount=6, slowCount=4)
        self.addSession(history.DISCHARGE, 500)
        self.addReadingRow(700, charging=hidpp.CHARGING_ERROR)
        summary = self.recorder.summary(KEY)
        self.assertEqual((summary["lastCharge"]["startAt"], summary["lastCharge"]["slowCount"], summary["lastError"]), (START, 4, START + 700))

    def testMonthlyFiguresGroupByUtcMonth(self):
        nextMonth = 31 * 24 * 60 * 60
        first = self.addSession(history.DISCHARGE, 0, 1000, 80, 30)
        for j in range(history.MONTH_DRAIN_STEPS):
            self.addStep(first, history.DISCHARGE, j + 1, 30.0, 75 - j, 74 - j)
        self.addSession(history.DISCHARGE, nextMonth, nextMonth + 1000, 90, 40)
        monthly = self.recorder.summary(KEY)["monthly"]
        self.assertEqual([(month["drain"], month["drained"], month["sessions"]) for month in monthly], [(30.0, 50, 1), (None, 50, 1)])
        self.assertEqual(monthly[0]["month"], history.monthOf(START))

    def testAMonthWithFewerThanFiveDropsHasNoDrainFigure(self):
        # on 2026-10-09 three drops measured right after charges gave the X3 12 hours a charge
        first = self.addSession(history.DISCHARGE, 0, 1000, 80, 30)
        for j, minutes in enumerate((7.32, 0.57, 8.32, 60.0)):
            self.addStep(first, history.DISCHARGE, j + 1, minutes, 75 - j, 74 - j)
        self.assertEqual(history.MONTH_DRAIN_STEPS, 5)
        self.assertIsNone(self.recorder.summary(KEY)["monthly"][0]["drain"])

    def testSessionsAreTheLastNinetyDaysOldestFirst(self):
        self.clock.now = START + 100 * 24 * 60 * 60
        self.addSession(history.DISCHARGE, 0, 100)
        self.addSession(history.CHARGE, 95 * 24 * 60 * 60, None, 20, None)
        self.addSession(history.DISCHARGE, 96 * 24 * 60 * 60, None)
        sessions = self.recorder.summary(KEY)["sessions"]
        self.assertEqual([row[0] for row in sessions], [history.CHARGE, history.DISCHARGE])
        self.assertEqual(len(sessions[0]), len(history.SESSION_COLUMNS))

    def testRecentHasEightyFourSlotsCarriedForward(self):
        self.clock.now = START + 8 * 24 * 60 * 60
        self.addReadingRow(0, percent=90)
        self.addReadingRow(7 * 24 * 60 * 60 + 600, percent=70)
        recent = self.recorder.summary(KEY)["recent"]
        self.assertEqual(len(recent), 84)
        self.assertEqual((recent[0][1], recent[-1][1]), (90, 70))

    def testASlotAfterAGapIsEstimatedUntilTheNextReading(self):
        self.clock.now = START + 7 * 24 * 60 * 60
        self.addReadingRow(60, percent=90)
        self.addReadingRow(3 * 60 * 60, origin=history.ORIGIN_GAP)
        self.addReadingRow(9 * 60 * 60, percent=85)
        summary = self.recorder.summary(KEY)
        self.assertEqual([slot[1] for slot in summary["recent"]][:6], [90, 89, 88, 86, 85, 85])
        self.assertEqual(summary["recentEstimated"], [1, 2, 3])

    def testASlotInsideAChargeIsMarkedCharged(self):
        self.clock.now = START + 7 * 24 * 60 * 60
        self.addReadingRow(60, percent=30)
        self.addSession(history.CHARGE, 3 * 60 * 60, 5 * 60 * 60, 30, 80)
        charged = [slot[4] for slot in self.recorder.summary(KEY)["recent"]]
        self.assertEqual(charged[:4], [False, True, True, False])


    def addRoughRow(self, at, level=None, millivolts=None):
        with self.recorder.store.transaction():
            self.database.execute("insert into readings (mouseId, at, seq, level, millivolts, charging, power, origin) values (1, ?, 0, ?, ?, 0, 0, ?)", (START + at, level, millivolts, history.ORIGIN_EVENT))

    def testAReadingWithNoValueLeavesTheSlotsLevel(self):
        hour = 60 * 60
        self.addReadingRow(60, percent=50)
        self.addRoughRow(hour + 60)
        slots, estimated = history.recentSlots(self.database, 1, int(START + 2 * hour), 2, hour)
        self.assertEqual([slot[1:4] for slot in slots], [[50, None, None], [50, None, None]])

    def testAReadingWithNoValueBeforeTheWindowLeavesTheLevelCarriedIn(self):
        hour = 60 * 60
        self.addReadingRow(60, percent=50)
        self.addRoughRow(hour + 60)
        slots, estimated = history.recentSlots(self.database, 1, int(START + 4 * hour), 2, hour)
        self.assertEqual([slot[1:4] for slot in slots], [[50, None, None], [50, None, None]])

    def testALongSlotsReadingWithNoValueLeavesTheLevelCarriedOn(self):
        hour = 60 * 60
        self.addReadingRow(60, percent=50)
        self.addRoughRow(hour + 60)
        slots = history.spanSlots(self.database, 1, [(START, START + 2 * hour), (START + 2 * hour, START + 3 * hour)])
        self.assertEqual([slot[1:3] for slot in slots], [[50, 50], [50, 50]])

    def testAReadingWithNoValueBeforeALongRangeLeavesTheLevelCarriedIn(self):
        hour = 60 * 60
        self.addReadingRow(60, percent=50)
        self.addRoughRow(hour + 60)
        slots = history.spanSlots(self.database, 1, [(START + 2 * hour, START + 3 * hour)])
        self.assertEqual([slot[1:3] for slot in slots], [[50, 50]])

    def testAnEstimateAfterAGapStartsFromTheLastReadingWithAValue(self):
        hour = 60 * 60
        self.addReadingRow(60, percent=50)
        self.addReadingRow(hour + 60, origin=history.ORIGIN_GAP)
        self.addRoughRow(hour + 120)
        self.addReadingRow(5 * hour + 60, percent=40)
        slots, estimated = history.recentSlots(self.database, 1, int(START + 6 * hour), 6, hour)
        self.assertEqual(estimated, [1, 2, 3, 4])
        self.assertEqual([slot[1] for slot in slots[1:5]], [48, 46, 44, 42])

    def testEachRangeEndsNowWithItsOwnSlotCount(self):
        self.clock.now = START + 400 * 24 * 60 * 60
        for name, count, seconds in (("day", 48, 30 * 60), ("week", 84, 2 * 60 * 60), ("month", 60, 12 * 60 * 60), ("halfYear", 26, 7 * 24 * 60 * 60), ("year", 52, 7 * 24 * 60 * 60)):
            levels = self.recorder.levels(KEY, name)
            self.assertEqual((levels["version"], levels["key"], levels["range"]), (1, KEY, name))
            ends = [slot[0] for slot in levels["slots"]]
            self.assertEqual((len(ends), ends[-1], ends[1] - ends[0]), (count, self.clock.now, seconds), name)

    def testTheWeekIsTheHistorysRecentSlots(self):
        self.clock.now = START + 8 * 24 * 60 * 60
        self.addReadingRow(0, percent=90)
        self.addReadingRow(7 * 24 * 60 * 60 + 600, percent=70)
        self.assertEqual(self.recorder.levels(KEY, "week")["slots"], self.recorder.summary(KEY)["recent"])

    def testADayFillsAGapThatStartedBeforeIt(self):
        # a mouse gone since before the day began is drawn from the reading before the gap to the one after
        self.clock.now = START + 48 * 60 * 60
        self.addReadingRow(60, percent=50)
        self.addReadingRow(18 * 60 * 60, origin=history.ORIGIN_GAP)
        self.addReadingRow(43 * 60 * 60, percent=70)
        day = self.recorder.levels(KEY, "day")
        self.assertEqual([slot[1] for slot in day["slots"][:2]], [51, 51])
        self.assertEqual(day["estimated"], list(range(38)))
        self.assertEqual(day["slots"][-1][1], 70)

    def testTheDayHasHalfHourLevelBars(self):
        self.clock.now = START + 24 * 60 * 60
        self.addReadingRow(10, percent=80)
        self.addReadingRow(45 * 60, percent=78)
        slots = self.recorder.levels(KEY, "day")["slots"]
        self.assertEqual([slot[1] for slot in slots[:3]], [80, 78, 78])

    def testTheMonthHasTwelveHourLevelBars(self):
        self.clock.now = START + 30 * 24 * 60 * 60
        self.addReadingRow(60, percent=90)
        self.addReadingRow(3 * 60 * 60, percent=70)
        self.addReadingRow(6 * 60 * 60, percent=60)
        slots = self.recorder.levels(KEY, "month")["slots"]
        # the month's slots are twelve hours long and the 0th starts at START, and each holds the level at its end, the same as the day and the week
        self.assertEqual([slot[1:] for slot in slots[:2]], [[60, None, None, False], [60, None, None, False]])

    def testAChargedMonthSlotStandsAtItsPeak(self):
        self.clock.now = START + 30 * 24 * 60 * 60
        self.addReadingRow(60, percent=30)
        self.addSession(history.CHARGE, 2 * 60 * 60, 5 * 60 * 60, 30, 100)
        self.addReadingRow(5 * 60 * 60, percent=100)
        self.addReadingRow(11 * 60 * 60, percent=94)
        slots = self.recorder.levels(KEY, "month")["slots"]
        self.assertEqual([slot[1:] for slot in slots[:2]], [[100, None, None, True], [94, None, None, False]])
        # the day and the week keep the level at the slot's end
        recent, estimated = history.recentSlots(self.database, 1, int(START + 12 * 60 * 60), 1, 12 * 60 * 60)
        self.assertEqual(recent[0][1:], [94, None, None, True])

    def testAChargedMonthSlotsPeakIgnoresReadingsBeforeItsStart(self):
        self.clock.now = START + 30 * 24 * 60 * 60
        now = int(START + 30 * 24 * 60 * 60)
        first = now - 60 * history.SLOT_SECONDS
        self.addReadingRow(first - 2 * 24 * 60 * 60 - START, percent=100)
        self.addSession(history.CHARGE, first - START + 60, first - START + 3000, 70, 80)
        self.addReadingRow(first - START + 100, percent=70, charging=1)
        self.addReadingRow(first - START + 2000, percent=80, charging=1)
        slots, estimated = history.recentSlots(self.database, 1, now, 60, history.SLOT_SECONDS, coarse=True, peaks=True)
        self.assertEqual(slots[0][1:], [80, None, None, True])

    def testAChargedMonthSlotsPeakIgnoresTheLookbackRowsInsideItsCharge(self):
        self.clock.now = START + 30 * 24 * 60 * 60
        now = int(START + 30 * 24 * 60 * 60)
        halfDay = 12 * 60 * 60
        first = now - 60 * halfDay
        self.addSession(history.CHARGE, first - START - 3000, first - START + 3000, 70, 80)
        self.addReadingRow(first - START - 1000, percent=100, charging=1)
        self.addReadingRow(first - START + 2000, percent=80, charging=1)
        slots, estimated = history.recentSlots(self.database, 1, now, 60, halfDay, coarse=True, peaks=True)
        self.assertEqual(slots[0][1:], [80, None, None, True])

    def testAMonthReadWithManyChargesStaysQuick(self):
        self.clock.now = START + 30 * 24 * 60 * 60
        # a charging code that flips each minute saves a charge with one reading for every other reading
        with self.recorder.store.transaction():
            self.database.executemany("insert into readings (mouseId, at, seq, percent, charging, power, origin) values (1, ?, 0, 50, ?, 0, 0)", [(START + i * 60, i % 2) for i in range(16000)])
            self.database.executemany("insert into sessions (mouseId, kind, startAt, endAt, startPercent, endPercent, power, readingCount, slowCount, errorCount, inferred, source) values (1, 1, ?, ?, 50, 50, 0, 1, 0, 0, 0, 'hidpp')", [(START + i * 60, START + i * 60) for i in range(1, 16000, 2)])
        # one real charge after them, so a read that never finds a charge can't pass
        end = 16000 * 60
        self.addSession(history.CHARGE, end, end + 600, 60, 80)
        self.addReadingRow(end, percent=60, charging=1)
        self.addReadingRow(end + 300, percent=70, charging=1)
        self.addReadingRow(end + 600, percent=80, charging=1)
        self.assertEqual(self.sessions()[-1][6], 3)
        began = time.monotonic()
        slots = self.recorder.levels(KEY, "month")["slots"]
        self.assertLess(time.monotonic() - began, 1)
        self.assertEqual(len(slots), 60)
        charged = (end + 600) // (12 * 60 * 60)
        # each of the many charges counts the reading it started at
        self.assertEqual({tuple(slot[1:]) for slot in slots[:charged]}, {(50, None, None, True)})
        self.assertEqual(slots[charged][1:], [80, None, None, True])
        self.assertEqual({tuple(slot[1:]) for slot in slots[charged + 1:]}, {(80, None, None, False)})

    def testAChargedMonthSlotNamesTheChargesOwnHighestReading(self):
        self.clock.now = START + 30 * 24 * 60 * 60
        self.addReadingRow(60, percent=85)
        self.addSession(history.CHARGE, 2 * 60 * 60, 5 * 60 * 60, 75, 80)
        self.addReadingRow(2 * 60 * 60 + 1000, percent=75, charging=1)
        self.addReadingRow(5 * 60 * 60, percent=80, charging=1)
        slots = self.recorder.levels(KEY, "month")["slots"]
        self.assertEqual(slots[0][1:], [80, None, None, True])

    def testAChargeSavedAcrossARestMarksOnlyTheSlotItEndsIn(self):
        self.clock.now = START + 30 * 24 * 60 * 60
        halfDay = 12 * 60 * 60
        self.addReadingRow(60, percent=40)
        self.addReadingRow(2 * halfDay + 100, percent=95)
        # saved after both readings, so it counts none, as the recorder saves a charge across a rest
        self.addSession(history.CHARGE, 60, 2 * halfDay + 100, 40, 95, inferred=1)
        slots = self.recorder.levels(KEY, "month")["slots"]
        self.assertEqual([slot[1:] for slot in slots[:3]], [[40, None, None, False], [40, None, None, False], [95, None, None, True]])

    def testAChargedMonthSlotsPeakComparesRoughLevelsByHeight(self):
        self.clock.now = START + 30 * 24 * 60 * 60
        self.addRoughRow(60, level="low")
        self.addSession(history.CHARGE, 2 * 60 * 60, 5 * 60 * 60, 10, 90)
        # all three are inside the charge, the higher one has to replace the lower one before it, and the later one is lower by height while its name sorts after the higher one
        self.addRoughRow(2 * 60 * 60 + 600, level="low")
        self.addRoughRow(3 * 60 * 60, level="good")
        self.addRoughRow(5 * 60 * 60, level="normal")
        self.addRoughRow(11 * 60 * 60, level="low")
        slots = self.recorder.levels(KEY, "month")["slots"]
        self.assertEqual(slots[0][1:], [None, "good", None, True])

    def testALongSlotSpansItsLowestToHighest(self):
        self.clock.now = START + 30 * 24 * 60 * 60
        self.addReadingRow(60, percent=90)
        self.addReadingRow(3 * 60 * 60, percent=70)
        self.addReadingRow(6 * 60 * 60, percent=60)
        slots = [slot for slot in self.recorder.levels(KEY, "halfYear")["slots"] if slot[1] is not None]
        # the second slot holds no reading, so it carries the last level as a flat bar
        self.assertEqual([slot[1:3] for slot in slots[:2]], [[60, 90], [60, 60]])

    def testALongSlotStartsFromTheLevelCarriedIntoIt(self):
        self.clock.now = START + 30 * 24 * 60 * 60
        self.addReadingRow(60, percent=90)
        self.addReadingRow(8 * 24 * 60 * 60, percent=80)
        slots = [slot for slot in self.recorder.levels(KEY, "halfYear")["slots"] if slot[1] is not None]
        self.assertEqual(slots[1][1:3], [80, 90])

    def testALongSlotCountsTheChargesStartedInIt(self):
        self.clock.now = START + 30 * 24 * 60 * 60
        self.addReadingRow(60, percent=30)
        self.addSession(history.CHARGE, 2 * 60 * 60, 3 * 60 * 60, 30, 80)
        self.addSession(history.CHARGE, 5 * 60 * 60, 6 * 60 * 60, 70, 90)
        # a month slot counts as charged by its own readings inside a charge
        self.addReadingRow(3 * 60 * 60, percent=80, charging=1)
        slots = self.recorder.levels(KEY, "halfYear")["slots"]
        self.assertEqual([slot[3] for slot in slots if slot[3]], [2])
        # the month's slots are twelve hours long and the 0th starts at START
        month = self.recorder.levels(KEY, "month")["slots"]
        self.assertEqual([slot[4] for slot in month[:2]], [True, False])

    def testAMonthSlotAfterAGapIsEstimatedUntilTheNextReading(self):
        self.clock.now = START + 30 * 24 * 60 * 60
        self.addReadingRow(60, percent=90)
        self.addReadingRow(6 * 60 * 60, origin=history.ORIGIN_GAP)
        self.addReadingRow(37 * 60 * 60, percent=85)
        month = self.recorder.levels(KEY, "month")
        # the 0th slot ends after the gap, so it's estimated too
        self.assertEqual([slot[1] for slot in month["slots"][:4]], [89, 88, 86, 85])
        self.assertEqual(month["estimated"], [0, 1, 2])

    def testAllHasOneSlotPerLocalMonthSinceTheMouseWasFirstSeen(self):
        self.clock.now = START + 70 * 24 * 60 * 60
        self.addReadingRow(60, percent=90)
        slots = self.recorder.levels(KEY, "all")["slots"]
        first = time.localtime(START)
        last = time.localtime(self.clock.now)
        months = (last.tm_year - first.tm_year) * 12 + last.tm_mon - first.tm_mon + 1
        self.assertEqual(len(slots), months)
        self.assertEqual(slots[0][0], time.mktime((first.tm_year + first.tm_mon // 12, first.tm_mon % 12 + 1, 1, 0, 0, 0, 0, 0, -1)))
        self.assertEqual((slots[-1][0], slots[0][1:3]), (self.clock.now, [90, 90]))

    def testAllKeepsTheLastHundredTwentyMonths(self):
        self.clock.now = START + 11 * 366 * 24 * 60 * 60
        self.assertEqual(len(self.recorder.levels(KEY, "all")["slots"]), 120)

    def testAReadingOrAChargeInTheQuerysOwnSecondIsInTheNewestSlot(self):
        now = 30 * 24 * 60 * 60
        self.addReadingRow(60, percent=90)
        # the charge comes first, so it counts the reading that started it, as the recorder saves one
        self.addSession(history.CHARGE, now, None, 70, None)
        self.addReadingRow(now, percent=70)
        self.assertEqual(self.sessions()[-1][6], 1)
        self.clock.now = START + now + 0.4
        newest = self.recorder.summary(KEY)["recent"][-1]
        self.assertEqual((newest[1], newest[4]), (70, True))
        for name in ("day", "week", "month"):
            newest = self.recorder.levels(KEY, name)["slots"][-1]
            self.assertEqual((newest[1], newest[4]), (70, True), name)
        for name in history.SPAN_RANGES:
            newest = self.recorder.levels(KEY, name)["slots"][-1]
            self.assertEqual((newest[1], newest[3]), (70, 1), name)

    def testRoughLevelsAndMillivoltsBecomeHeights(self):
        self.clock.now = START + 30 * 24 * 60 * 60
        self.addRoughRow(60, level="good")
        self.addRoughRow(8 * 24 * 60 * 60, millivolts=3850)
        slots = [slot for slot in self.recorder.levels(KEY, "halfYear")["slots"] if slot[1] is not None]
        self.assertEqual([slot[1:3] for slot in slots[:2]], [[hidpp.LEVEL_HEIGHTS["good"], hidpp.LEVEL_HEIGHTS["good"]], [hidpp.LEVEL_HEIGHTS["good"], 3850]])

    def testAnUnknownRangeIsRefusedAndAnUnknownKeyIsEmpty(self):
        with self.assertRaises(ValueError):
            self.recorder.levels(KEY, "decade")
        self.assertEqual(self.recorder.levels("ffffffff", "year")["slots"], [])
        with self.assertRaises(history.HistoryUnavailable):
            history.Recorder(None, self.clock, timers=False, monotonic=self.clock.monotonic).levels(KEY, "year")

if (__name__ == "__main__"):
    unittest.main()
