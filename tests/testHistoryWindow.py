import json
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PyQt6 import sip
from PyQt6.QtCore import QAbstractAnimation, QEasingCurve, QEvent, QObject, QPoint, QPointF, QRectF, QSize, QSizeF, Qt, pyqtSignal
from PyQt6.QtDBus import QDBusMessage, QDBusPendingCall, QDBusVariant
from PyQt6.QtGui import QColor, QFocusEvent, QIcon, QImage, QImageReader, QPalette, QRegion, QWheelEvent, QWindow
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMenu, QWidget

import charts
import glass
import health
import hidpp
import icon
import historyWindow
import history
import mice
import panelColor
import serviceClient
import serviceState
import settings
import tray
import upower
from serviceState import ServiceEntry, ServiceState
from tests.fakes.recordingBus import RecordingBus

app = QApplication.instance() or QApplication([])
NOW = time.time()
PACKAGING = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "packaging")
SVG_LOADS = b"svg" in [bytes(f) for f in QImageReader.supportedImageFormats()]


def entry(key="02bc524c", name="PRO X3 SUPERSTRIKE", reading=hidpp.BatteryReading(62, 0), asleep=False, pathKey=False, revision=1, lastRead=NOW):
    return ServiceEntry(key, pathKey, name, "/dev/hidraw4", reading, asleep, lastRead, NOW, True, True, revision)


def reply(key):
    summary = history.emptyHistory(key)
    summary["wakeSupport"] = True
    summary["recent"] = [[NOW + 60, 62, None, None, False]]
    return summary


def levelsReply(key, rangeName):
    # a span range's slots hold a low, a high, and a charge count, and the others hold a percent, a level, a voltage, and a charge flag
    if (rangeName in history.SPAN_RANGES):
        slots = [[NOW - (25 - index) * 7 * 24 * 60 * 60, 30, 90, 1] for index in range(26)]
    else:
        slots = [[NOW - (47 - index) * 30 * 60, 40 + index, None, None, index % 2 == 0] for index in range(48)]
    return {"version": 1, "key": key, "range": rangeName, "slots": slots}


class FakeWatcher(QObject):
    serviceRestarted = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.asked = []
        self.answers = {}
        self.hold = False
        self.waiting = []
        self.levelAsks = []
        self.levelAnswers = {}
        self.holdLevels = False
        self.waitingLevels = []

    def getLevels(self, key, rangeName, onAnswer):
        self.levelAsks.append((key, rangeName))
        if (self.holdLevels):
            self.waitingLevels.append((key, rangeName, onAnswer))
            return
        levels, error = self.levelAnswers.get((key, rangeName), (levelsReply(key, rangeName), None))
        onAnswer(levels, error)

    def getHistory(self, key, onAnswer):
        self.asked.append(key)
        if (self.hold):
            self.waiting.append((key, onAnswer))
            return
        summary, error = self.answers.get(key, (reply(key), None))
        onAnswer(summary, error)


class FakeUPower(QObject):
    mouseChanged = pyqtSignal(object)
    mouseRemoved = pyqtSignal(str)


class PortalBus(RecordingBus):
    # answers each portal read by its key with a number or an error name
    def __init__(self, answers):
        super().__init__()
        self.answers = answers

    def asyncCall(self, message, timeout=None):
        answer = self.answers[message.arguments()[1]]
        if (isinstance(answer, str)):
            return QDBusPendingCall.fromCompletedCall(message.createErrorReply(answer, "failed on purpose"))
        return QDBusPendingCall.fromCompletedCall(message.createReply([QDBusVariant(answer)]))


class WindowCase(unittest.TestCase):
    def setUp(self):
        # the state icons are found only in packaging/, so the icons installed on the machine running the tests don't count
        self.themePaths = QIcon.themeSearchPaths()
        QIcon.setThemeSearchPaths([])
        QIcon.setFallbackSearchPaths([PACKAGING])
        self.folder = tempfile.mkdtemp()
        # the offscreen screen is 800 by 800, smaller than the window's design, so the tests get a desktop sized room unless one asks for less
        self.room = mock.patch.object(historyWindow.HistoryWindow, "screenRoom", return_value=QSize(1920, 1040))
        self.room.start()
        self.watcher = FakeWatcher()
        self.upower = FakeUPower()
        self.mouseList = mice.MouseList()
        self.window = historyWindow.HistoryWindow(self.mouseList, self.watcher, self.upower, self.folder, None, tray.mouseLine, tray.iconStateFor)

    def tearDown(self):
        self.window.close()
        self.room.stop()
        QIcon.setFallbackSearchPaths([])
        QIcon.setThemeSearchPaths(self.themePaths)
        # freed here instead of by the cyclic GC, which would free them all in one pass at an unknown moment
        sip.delete(self.window)
        self.mouseList.stop()
        sip.delete(self.mouseList)
        shutil.rmtree(self.folder)

    def state(self, *entries):
        self.mouseList.applyService(ServiceState(False, False, ("/dev/hidraw4",), (), tuple(entries)))

    def opened(self, *entries):
        self.state(*entries)
        self.window.open()
        return self.window

    def pastOpen(self, window):
        # the quiet after an open is over, as it is a few seconds later
        window.openedClock.invalidate()


class WindowTests(WindowCase):
    def testAnOpenWindowShowsTheMouseAndItsVerdictLine(self):
        window = self.opened(entry())
        self.assertEqual((window.nameLabel.text(), window.levelLabel.text(), window.statusLabel.text()), ("PRO X3 SUPERSTRIKE", "62%", "In use"))
        self.assertEqual(window.lineLabels[0].text(), "Still learning. The first figures come after a few charges.")

    def testThreeHealthLinesAllFitInsideTheHealthBox(self):
        summary = reply("02bc524c")
        summary["lastError"] = time.time()
        summary["monthly"] = [{"month": "2020-01", "drain": 25.0, "charge": [], "drained": 0, "sessions": 1}]
        self.watcher.answers["02bc524c"] = (summary, None)
        window = self.opened(entry())
        self.assertEqual([label.text() for label in window.lineLabels], [health.CHARGING_ERROR_TEXT, "A full charge gives about 42 hours of use.", health.WEAR_STARTS_TEXT])
        for label in window.lineLabels:
            self.assertTrue(label.isVisibleTo(window))
            self.assertGreater(label.height(), 0)
        self.assertLessEqual(window.lineLabels[2].geometry().bottom(), window.healthRect.bottom())

    def testItShowsLoadingUntilTheReplyComes(self):
        self.watcher.hold = True
        window = self.opened(entry())
        self.assertEqual((window.message.isVisibleTo(window), window.message.text()), (True, historyWindow.LOADING_TEXT))
        self.assertTrue(window.popup.isVisibleTo(window))
        key, onAnswer = self.watcher.waiting.pop()
        onAnswer(reply(key), None)
        self.assertFalse(window.message.isVisibleTo(window))

    def testAFailedFirstFetchSaysWhyAndARetryWaits(self):
        self.watcher.answers["02bc524c"] = (None, serviceState.HISTORY_UNAVAILABLE)
        window = self.opened(entry())
        self.assertEqual(window.message.text(), historyWindow.UNAVAILABLE_TEXT)
        self.assertTrue(window.retryTimer.isActive())

    def testA111ServiceAsksForARestart(self):
        for error in (serviceState.UNKNOWN_METHOD, serviceState.ACCESS_DENIED):
            self.window.close()
            self.window.replies.clear()
            self.window.errors.clear()
            self.window.lastFetch.clear()
            self.watcher.answers["02bc524c"] = (None, error)
            window = self.opened(entry())
            self.assertEqual(window.message.text(), historyWindow.RESTART_TEXT, error)

    def testALostServiceSaysSoInPlaceOfTheHistory(self):
        window = self.opened(entry())
        self.mouseList.applyService(None)
        self.assertEqual(window.message.text(), historyWindow.NO_SERVICE_TEXT)

    def discharging(self, key="02bc524c"):
        summary = reply(key)
        summary["open"] = {"kind": history.DISCHARGE, "startAt": NOW - 3600, "startPercent": 80, "median": 12.0, "count": 5}
        return summary

    def testALostServiceDropsTheTimeLeft(self):
        self.watcher.answers["02bc524c"] = (self.discharging(), None)
        window = self.opened(entry())
        self.assertIn(", about 12 hours left", window.statusLabel.text())
        self.mouseList.applyService(None)
        self.assertTrue(window.selectedMouse().stale)
        self.assertEqual(window.message.text(), historyWindow.NO_SERVICE_TEXT)
        self.assertNotIn("left", window.statusLabel.text())

    def testALostServiceDropsTheTimeLeftAndTheWarningForAUPowerMouse(self):
        # UPower still reads the mouse, so its reading isn't stale, while the history and its figures are gone
        self.watcher.answers["02bc524c"] = (self.discharging(), None)
        window = self.upowerWindow()
        warned = health.Health(lines=[health.Line(health.DRAIN, "A charge lasts less.")], symbol=health.SYMBOL_WARNING, timeLeft=744.0)
        with mock.patch.object(historyWindow.health, "assess", return_value=warned):
            window.open()
            self.assertIn(", about 12 hours left", window.statusLabel.text())
            self.assertEqual(window.glow, QColor(window.theme.orange))
            self.mouseList.applyService(None)
        self.assertFalse(window.selectedMouse().stale)
        self.assertEqual(window.message.text(), historyWindow.NO_SERVICE_TEXT)
        self.assertNotIn("left", window.statusLabel.text())
        self.assertEqual(window.glow, glass.stateColor(window.theme, window.selectedMouse(), False))

    def testAPathKeyMouseSaysItsHistoryCantBeKept(self):
        window = self.opened(entry(key="/dev/hidraw4#1", pathKey=True))
        self.assertEqual(window.message.text(), historyWindow.NO_SERIAL_TEXT)
        self.assertEqual(self.watcher.asked, [])

    def testNoMouseShowsTheTraysStatusLine(self):
        window = self.opened()
        self.assertEqual((window.paneMessage.isVisibleTo(window), window.paneMessage.text()), (True, mice.STATUS_TEXT[mice.STATUS_WAITING]))

    def testRoughVoltageAndNoReadingMice(self):
        window = self.opened(entry(reading=hidpp.BatteryReading(None, 0, level="good")))
        self.assertEqual(window.levelLabel.text(), "Good")
        self.state(entry(reading=hidpp.BatteryReading(None, 0, millivolts=3850)))
        self.assertEqual(window.levelLabel.text(), "3850 mV")
        self.state(entry(reading=None))
        self.assertEqual((window.levelLabel.text(), window.statusLabel.text()), ("", "No reading yet"))

    def testAVoltageHistoryWithNoLiveReadingIsDrawnOnAVoltageAxis(self):
        summary = reply("02bc524c")
        summary["recent"] = [[NOW - 7200, None, None, 3900, False], [NOW, None, None, 3700, False]]
        self.watcher.answers["02bc524c"] = (summary, None)
        window = self.opened(entry(reading=None))
        chart = window.levelChart
        self.assertEqual(chart.scale(), (3700, 3900, ["3900 mV", "3800 mV", "3700 mV"]))
        month = levelsReply("02bc524c", "month")
        month["slots"] = [[NOW - 43200, None, None, 3600, False], [NOW, None, None, 3950, True]]
        self.watcher.levelAnswers[("02bc524c", "month")] = (month, None)
        window.pickRange("month")
        self.assertEqual(chart.scale(), (3600, 3950, ["3950 mV", "3775 mV", "3600 mV"]))
        self.assertEqual([chart.barRect(index).height() for index in range(2)], [charts.MIN_BAR_HEIGHT / 3, chart.area().height()])

    def testTheStatusWordsFollowTheState(self):
        window = self.opened(entry(reading=hidpp.BatteryReading(45, hidpp.CHARGING_CHARGING)))
        self.assertEqual(window.statusLabel.text(), "Charging")
        # built now, since NOW is from when the suite loaded and a suite that crosses local midnight would put it on another day
        self.state(entry(asleep=True, lastRead=time.time()))
        self.assertTrue(window.statusLabel.text().startswith("Asleep, read at "))

    def testAnAsleepMouseWithNoKnownReadingTimeSaysOnlyAsleep(self):
        mouse = mice.Mouse("02bc524c")
        mouse.reading = hidpp.BatteryReading(45, 0)
        mouse.asleep = True
        mouse.lastRead = time.time()
        mouse.readTimeKnown = False
        self.assertEqual(historyWindow.statusWords(mouse), "Asleep")

    def assertWindowIcon(self, window, name):
        self.assertEqual(window.stateIconName, name)
        # without Qt's SVG plugin no state icon loads, and the window keeps the app's icon
        if (SVG_LOADS):
            self.assertEqual(window.windowIcon().name(), name)

    def testTheWindowIconFollowsTheShownMouse(self):
        window = self.opened(entry())
        self.assertWindowIcon(window, icon.APP_ICON)
        self.state(entry(reading=hidpp.BatteryReading(45, hidpp.CHARGING_CHARGING)))
        self.assertWindowIcon(window, icon.APP_ICON + "-charging")
        self.state(entry(reading=hidpp.BatteryReading(icon.RED_PERCENT, 0)))
        self.assertWindowIcon(window, icon.APP_ICON + "-low")
        self.state(entry(asleep=True, lastRead=time.time()))
        self.assertWindowIcon(window, icon.APP_ICON + "-asleep")
        self.state(entry(reading=None))
        self.assertWindowIcon(window, icon.APP_ICON + "-empty")

    def testWithNoMouseTheWindowKeepsTheAppIcon(self):
        window = self.opened()
        self.assertFalse(window.testAttribute(Qt.WidgetAttribute.WA_SetWindowIcon))
        self.state(entry(reading=hidpp.BatteryReading(45, hidpp.CHARGING_CHARGING)))
        self.assertEqual(window.testAttribute(Qt.WidgetAttribute.WA_SetWindowIcon), SVG_LOADS)
        self.state()
        self.assertEqual(window.stateIconName, None)
        self.assertFalse(window.testAttribute(Qt.WidgetAttribute.WA_SetWindowIcon))

    def testAThemeWithoutTheStateIconsLeavesTheAppIcon(self):
        # an install older than these icons has none of them in the theme
        QIcon.setFallbackSearchPaths([])
        window = self.opened(entry(reading=hidpp.BatteryReading(45, hidpp.CHARGING_CHARGING)))
        self.assertFalse(window.testAttribute(Qt.WidgetAttribute.WA_SetWindowIcon))

    def testTheSidebarComesWithTwoMiceAndGoesWithOne(self):
        window = self.opened(entry())
        self.assertFalse(window.sidebar.isVisibleTo(window))
        self.assertEqual(window.width(), historyWindow.PANE_WIDTH)
        self.state(entry(), entry(key="11111111", name="MX Master 3S", reading=hidpp.BatteryReading(18, 0)))
        self.assertTrue(window.sidebar.isVisibleTo(window))
        self.assertEqual(window.width(), historyWindow.PANE_WIDTH + historyWindow.SIDEBAR_WIDTH)
        self.assertEqual([row[2] for row in window.sidebar.rows], ["62%", "18%"])
        self.state(entry())
        self.assertFalse(window.sidebar.isVisibleTo(window))
        self.assertEqual(window.width(), historyWindow.PANE_WIDTH)

    def testChoosingAMouseShowsLoadingUntilItsReply(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        self.watcher.hold = True
        window.pick("11111111")
        self.assertEqual(window.message.text(), historyWindow.LOADING_TEXT)
        self.assertEqual(window.nameLabel.text(), "MX MASTER 3S")

    def testGoingBackToAMouseFetchesOnlyAfterItsRevisionChanged(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        window.pick("11111111")
        window.pick("02bc524c")
        self.assertEqual(self.watcher.asked, ["02bc524c", "11111111"])
        window.lastFetch.clear()
        self.state(entry(revision=2), entry(key="11111111", name="MX Master 3S"))
        self.assertEqual(self.watcher.asked, ["02bc524c", "11111111", "02bc524c"])

    def testAFetchWaitsOutTheThirtySecondGap(self):
        window = self.opened(entry())
        self.state(entry(revision=2))
        self.assertEqual(self.watcher.asked, ["02bc524c"])
        self.assertTrue(window.fetchTimer.isActive())

    def upowerChange(self, key="02bc524c", reading=hidpp.BatteryReading(61, 0)):
        self.upower.mouseChanged.emit(upower.UPowerMouse("/org/freedesktop/UPower/devices/mouse_" + key, key, None, reading))

    def settle(self, window, key="02bc524c"):
        window.upowerChangedAt[key] -= historyWindow.UPOWER_SETTLE_SECONDS
        window.fetchTimer.stop()
        window.fetchTimer.timeout.emit()

    def testAUPowerChangeWaitsForTheServiceToSaveIt(self):
        # the service holds a reading for its wake set before it writes it, so a fetch at once would come back without it
        self.assertGreater(historyWindow.UPOWER_SETTLE_SECONDS, history.WAKE_SET_SECONDS + 1)
        window = self.opened(entry())
        window.lastFetch.clear()
        self.upowerChange()
        self.assertEqual(self.watcher.asked, ["02bc524c"])
        self.assertTrue(window.fetchTimer.isActive())
        self.assertGreater(window.fetchTimer.remainingTime(), (historyWindow.UPOWER_SETTLE_SECONDS - 1) * 1000)
        self.settle(window)
        self.assertEqual(self.watcher.asked, ["02bc524c", "02bc524c"])
        window.lastFetch.clear()
        window.refresh()
        self.assertEqual(len(self.watcher.asked), 2)

    def testAReplyAskedForDuringTheServicesHoldIsOld(self):
        # a change of the percent alone soon after the last write is held for up to HOLD_SECONDS before it's written
        window = self.opened(entry())
        self.upowerChange()
        mouse = window.selectedMouse()
        askedAt = window.upowerChangedAt["02bc524c"] + history.WAKE_SET_SECONDS + history.HOLD_SECONDS
        self.assertTrue(window.isOld(mouse, historyWindow.Reply(reply("02bc524c"), mouse.historyRevision, askedAt)))
        self.assertGreater(historyWindow.UPOWER_SETTLE_SECONDS, history.WAKE_SET_SECONDS + history.HOLD_SECONDS)

    def upowerReply(self, key, percent, source=history.SOURCE_UPOWER):
        # the newest slot holds the level the service saved last, or None after the gap a start or a removal writes
        summary = reply(key)
        summary["source"] = source
        summary["recent"] = [[NOW + 60, percent, None, None, False]]
        return summary

    def passTime(self, window, seconds):
        # the window's own times move back instead of the test waiting, and a fetch that came due runs
        for key in window.lastFetch:
            window.lastFetch[key] -= seconds
        for key in window.upowerChangedAt:
            window.upowerChangedAt[key] -= seconds
        for each in window.replies.values():
            each.askedAt -= seconds
        if (window.fetchTimer.isActive()):
            window.fetchTimer.stop()
            window.fetchTimer.timeout.emit()

    def upowerWindow(self, heardAgo=0, updatedAt=None):
        # a Bluetooth mouse only UPower reads, heard by the tray before the window is built
        with mock.patch.object(time, "monotonic", return_value=time.monotonic() - heardAgo):
            self.mouseList.applyUPower(upower.UPowerMouse("/org/freedesktop/UPower/devices/mouse_02bc524c", "02bc524c", None, hidpp.BatteryReading(61, 0), updatedAt=updatedAt))
        self.state()
        late = historyWindow.HistoryWindow(self.mouseList, self.watcher, self.upower, self.folder, None, tray.mouseLine, tray.iconStateFor)
        self.addCleanup(sip.delete, late)
        self.addCleanup(late.close)
        return late

    def shownPercent(self, window):
        return window.replies["02bc524c"].summary["recent"][-1][1]

    def testAWindowBuiltAfterAUPowerChangeEndsWithTheSavedReading(self):
        late = self.upowerWindow()
        self.watcher.answers["02bc524c"] = (self.upowerReply("02bc524c", 62), None)
        late.open()
        # the service saves the reading within the settle time
        self.watcher.answers["02bc524c"] = (self.upowerReply("02bc524c", 61), None)
        self.passTime(late, historyWindow.FETCH_GAP_SECONDS)
        self.assertEqual(self.shownPercent(late), 61)
        asked = len(self.watcher.asked)
        self.assertLessEqual(asked, 2)
        self.passTime(late, historyWindow.FETCH_GAP_SECONDS)
        late.refresh()
        self.assertEqual(len(self.watcher.asked), asked)

    def testAWindowBuiltAfterAnOldUPowerTimeEndsWithTheSavedReading(self):
        # UPower's UpdateTime is the device's own and can be old on a reading the tray just heard
        late = self.upowerWindow(updatedAt=time.time() - 10 * historyWindow.UPOWER_SETTLE_SECONDS)
        self.watcher.answers["02bc524c"] = (self.upowerReply("02bc524c", 62), None)
        late.open()
        self.watcher.answers["02bc524c"] = (self.upowerReply("02bc524c", 61), None)
        self.passTime(late, historyWindow.FETCH_GAP_SECONDS)
        self.assertEqual(self.shownPercent(late), 61)
        self.assertLessEqual(len(self.watcher.asked), 2)

    def testAWindowBuiltAfterAServiceRestartEndsWithTheSavedReading(self):
        # the tray's reading stayed the same across the restart, while the new service's history ends in a gap until it saves that reading again
        self.watcher.serviceRestarted.emit()
        late = self.upowerWindow(heardAgo=10 * historyWindow.UPOWER_SETTLE_SECONDS)
        self.watcher.answers["02bc524c"] = (self.upowerReply("02bc524c", None), None)
        late.open()
        self.watcher.answers["02bc524c"] = (self.upowerReply("02bc524c", 61), None)
        self.passTime(late, historyWindow.FETCH_GAP_SECONDS)
        self.assertEqual(self.shownPercent(late), 61)
        self.assertEqual(len(self.watcher.asked), 2)

    def testAServiceRestartWhileOpenEndsWithTheSavedReading(self):
        late = self.upowerWindow(heardAgo=10 * historyWindow.UPOWER_SETTLE_SECONDS)
        self.watcher.answers["02bc524c"] = (self.upowerReply("02bc524c", 61), None)
        late.open()
        self.watcher.answers["02bc524c"] = (self.upowerReply("02bc524c", None), None)
        self.watcher.serviceRestarted.emit()
        self.assertEqual(len(self.watcher.asked), 1)
        # a service slow to save after its start is asked once more
        self.passTime(late, historyWindow.FETCH_GAP_SECONDS)
        self.assertEqual((len(self.watcher.asked), self.shownPercent(late)), (2, None))
        self.watcher.answers["02bc524c"] = (self.upowerReply("02bc524c", 61), None)
        self.passTime(late, historyWindow.FETCH_GAP_SECONDS)
        self.assertEqual((len(self.watcher.asked), self.shownPercent(late)), (3, 61))

    def testAReplyThatShowsTheReadingIsntAskedForAgain(self):
        late = self.upowerWindow(heardAgo=10 * historyWindow.UPOWER_SETTLE_SECONDS)
        self.watcher.answers["02bc524c"] = (self.upowerReply("02bc524c", 61), None)
        late.open()
        self.assertEqual(self.watcher.asked, ["02bc524c"])
        self.passTime(late, historyWindow.FETCH_GAP_SECONDS)
        late.refresh()
        self.assertEqual(self.watcher.asked, ["02bc524c"])

    def testAReadingTheServiceNeverSavesIsAskedForFourMoreTimes(self):
        # a full history or a spent write budget can keep the reading out for good, and a start holds it up to a minute, so each reading costs at most UPOWER_ASKS more asks
        late = self.upowerWindow(heardAgo=10 * historyWindow.UPOWER_SETTLE_SECONDS)
        self.watcher.answers["02bc524c"] = (self.upowerReply("02bc524c", 62), None)
        late.open()
        for _ in range(historyWindow.UPOWER_ASKS + 2):
            self.passTime(late, historyWindow.FETCH_GAP_SECONDS)
            late.refresh()
        asks = 1 + historyWindow.UPOWER_ASKS
        self.assertEqual(len(self.watcher.asked), asks)
        # a change the window saw gets its own ask after the settle time and the same count again
        self.upowerChange(reading=hidpp.BatteryReading(60, 0))
        for _ in range(historyWindow.UPOWER_ASKS + 2):
            self.passTime(late, historyWindow.FETCH_GAP_SECONDS)
            late.refresh()
        asks += 1 + historyWindow.UPOWER_ASKS
        self.assertEqual(len(self.watcher.asked), asks)
        # and so does a service start, since the new service may save what the old one left out
        self.watcher.serviceRestarted.emit()
        for _ in range(historyWindow.UPOWER_ASKS + 2):
            self.passTime(late, historyWindow.FETCH_GAP_SECONDS)
            late.refresh()
        asks += 1 + historyWindow.UPOWER_ASKS
        self.assertEqual(len(self.watcher.asked), asks)

    def testAUPowerReadMouseIsAskedAgainWhateverTheRepliesSource(self):
        # this mouse has no HID++ entry from the service
        late = self.upowerWindow(heardAgo=10 * historyWindow.UPOWER_SETTLE_SECONDS)
        self.watcher.answers["02bc524c"] = (self.upowerReply("02bc524c", 62, source=history.SOURCE_HIDPP), None)
        late.open()
        self.passTime(late, historyWindow.FETCH_GAP_SECONDS)
        late.refresh()
        self.assertEqual(len(self.watcher.asked), 2)
        # the asking stops once a reply's level matches the reading
        self.watcher.answers["02bc524c"] = (self.upowerReply("02bc524c", 61, source=history.SOURCE_HIDPP), None)
        self.passTime(late, historyWindow.FETCH_GAP_SECONDS)
        late.refresh()
        self.assertEqual(len(self.watcher.asked), 3)
        for _ in range(3):
            self.passTime(late, historyWindow.FETCH_GAP_SECONDS)
            late.refresh()
        self.assertEqual(len(self.watcher.asked), 3)

    def serviceMouseReadByUPower(self, source):
        # the service has an entry for the mouse and UPower holds a newer reading
        window = self.opened(entry())
        self.mouseList.applyUPower(upower.UPowerMouse("/org/freedesktop/UPower/devices/mouse_02bc524c", "02bc524c", None, hidpp.BatteryReading(61, 0)))
        self.upowerChange(reading=hidpp.BatteryReading(61, 0))
        self.watcher.answers["02bc524c"] = (self.upowerReply("02bc524c", 62, source=source), None)
        window.lastFetch.clear()
        self.settle(window)
        for _ in range(historyWindow.UPOWER_ASKS + 2):
            self.passTime(window, historyWindow.FETCH_GAP_SECONDS)
            window.refresh()
        return window

    def testAHidppSavedMouseWithANewerUPowerReadingIsntAskedAgain(self):
        self.assertTrue(self.serviceMouseReadByUPower(history.SOURCE_HIDPP).selectedMouse().readFromUPower)
        self.assertEqual(len(self.watcher.asked), 2)

    def testAMouseTheServiceHandedToUPowerIsAskedAgain(self):
        self.assertTrue(self.serviceMouseReadByUPower(history.SOURCE_UPOWER).selectedMouse().readFromUPower)
        self.assertEqual(len(self.watcher.asked), 2 + historyWindow.UPOWER_ASKS)

    def testAWindowBuiltAfterTheChangeStartsAtACountOfZero(self):
        late = self.upowerWindow(heardAgo=10 * historyWindow.UPOWER_SETTLE_SECONDS)
        self.watcher.answers["02bc524c"] = (self.upowerReply("02bc524c", 62), None)
        late.open()
        self.assertEqual(late.upowerAskedAgain["02bc524c"][1], 1)
        for _ in range(historyWindow.UPOWER_ASKS + 2):
            self.passTime(late, historyWindow.FETCH_GAP_SECONDS)
            late.refresh()
        self.assertEqual(late.upowerAskedAgain["02bc524c"][1], historyWindow.UPOWER_ASKS)
        # a window built after the same change knows nothing of the first one's asks
        other = historyWindow.HistoryWindow(self.mouseList, self.watcher, self.upower, self.folder, None, tray.mouseLine, tray.iconStateFor)
        self.addCleanup(sip.delete, other)
        self.addCleanup(other.close)
        before = len(self.watcher.asked)
        other.open()
        for _ in range(historyWindow.UPOWER_ASKS + 2):
            self.passTime(other, historyWindow.FETCH_GAP_SECONDS)
            other.refresh()
        self.assertEqual(len(self.watcher.asked) - before, 1 + historyWindow.UPOWER_ASKS)

    def testAUPowerRefreshThatLeavesTheReadingAloneIsntAChange(self):
        window = self.opened(entry())
        self.upowerChange()
        changedAt = window.upowerChangedAt["02bc524c"]
        self.upowerChange()
        self.assertEqual(window.upowerChangedAt["02bc524c"], changedAt)
        self.upowerChange(reading=hidpp.BatteryReading(60, 0))
        self.assertGreater(window.upowerChangedAt["02bc524c"], changedAt)

    def testAUPowerMouseThatCameBackIsAChangeEvenWithTheSameReading(self):
        # the service writes a gap when the mouse goes and the first reading once it's back
        window = self.opened(entry())
        self.upowerChange()
        changedAt = window.upowerChangedAt["02bc524c"]
        self.upower.mouseRemoved.emit("/org/freedesktop/UPower/devices/mouse_02bc524c")
        self.upowerChange()
        self.assertGreater(window.upowerChangedAt["02bc524c"], changedAt)

    def testAUPowerChangeDuringAFetchMakesItsAnswerOld(self):
        self.watcher.hold = True
        window = self.opened(entry())
        self.upowerChange()
        key, onAnswer = self.watcher.waiting.pop()
        onAnswer(reply(key), None)
        self.assertFalse(window.message.isVisibleTo(window))
        self.watcher.hold = False
        window.lastFetch.clear()
        self.settle(window)
        self.assertEqual(self.watcher.asked, ["02bc524c", "02bc524c"])

    def testTheShownMousesShorterWaitTakesTheTimer(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        window.pick("11111111")
        window.pick("02bc524c")
        self.state(entry(revision=2), entry(key="11111111", name="MX Master 3S", revision=2))
        self.assertGreater(window.fetchTimer.remainingTime(), 25 * 1000)
        window.lastFetch["11111111"] -= historyWindow.FETCH_GAP_SECONDS - 5
        window.pick("11111111")
        # a coarse Qt timer may fire up to 5% late, which remainingTime counts
        self.assertLess(window.fetchTimer.remainingTime(), 10 * 1000)

    def testAnErrorThatWontChangeIsntAskedForAgain(self):
        for error in historyWindow.FINAL_ERRORS:
            self.window.close()
            self.window.replies.clear()
            self.window.lastFetch.clear()
            self.watcher.asked.clear()
            self.watcher.answers["02bc524c"] = (None, error)
            window = self.opened(entry())
            self.assertFalse(window.fetchTimer.isActive(), error)
            window.lastFetch.clear()
            window.refresh()
            self.assertEqual(self.watcher.asked, ["02bc524c"], error)
            # a reopen is a new ask from the user, so it gets one more try
            window.close()
            window.lastFetch.clear()
            window.open()
            self.assertEqual(self.watcher.asked, ["02bc524c"] * 2, error)
            del self.watcher.answers["02bc524c"]
            window.lastFetch.clear()
            self.watcher.serviceRestarted.emit()
            self.assertEqual(self.watcher.asked, ["02bc524c"] * 3, error)

    def testAnErrorThatWontChangeStopsTheRefreshesToo(self):
        window = self.opened(entry())
        self.watcher.answers["02bc524c"] = (None, serviceClient.UNDECODABLE)
        window.lastFetch.clear()
        self.state(entry(revision=2))
        self.assertEqual((len(self.watcher.asked), window.refreshLabel.text()), (2, historyWindow.NOT_REFRESHED_TEXT))
        window.lastFetch.clear()
        window.refresh()
        self.assertEqual(len(self.watcher.asked), 2)
        self.assertFalse(window.fetchTimer.isActive())

    def testARefusedFirstFetchIsAskedAgainAfterTheGap(self):
        for error in (serviceState.READ_ALL_LIMITED, "org.freedesktop.DBus.Error.NoReply"):
            self.window.close()
            self.window.replies.clear()
            self.window.errors.clear()
            self.window.lastFetch.clear()
            self.watcher.asked.clear()
            self.watcher.answers["02bc524c"] = (None, error)
            window = self.opened(entry())
            self.assertEqual((self.watcher.asked, window.message.text()), (["02bc524c"], historyWindow.UNAVAILABLE_TEXT), error)
            self.assertTrue(window.fetchTimer.isActive(), error)
            self.assertGreater(window.fetchTimer.remainingTime(), (historyWindow.FETCH_GAP_SECONDS - 2) * 1000, error)
            del self.watcher.answers["02bc524c"]
            window.lastFetch["02bc524c"] -= historyWindow.FETCH_GAP_SECONDS
            window.fetchTimer.timeout.emit()
            self.assertEqual(self.watcher.asked, ["02bc524c"] * 2, error)
            self.assertFalse(window.message.isVisibleTo(window), error)

    def testARefusedRefreshKeepsTheReplyAndIsAskedAgainAfterTheGap(self):
        window = self.opened(entry())
        self.watcher.answers["02bc524c"] = (None, serviceState.READ_ALL_LIMITED)
        window.lastFetch.clear()
        self.state(entry(revision=2))
        self.assertEqual((len(self.watcher.asked), window.refreshLabel.text(), window.message.isVisibleTo(window)), (2, historyWindow.NOT_REFRESHED_TEXT, False))
        self.assertTrue(window.fetchTimer.isActive())
        del self.watcher.answers["02bc524c"]
        window.lastFetch["02bc524c"] -= historyWindow.FETCH_GAP_SECONDS
        window.fetchTimer.timeout.emit()
        self.assertEqual((len(self.watcher.asked), window.refreshLabel.text()), (3, ""))

    def testAReopenWithinTheGapShowsTheKeptReply(self):
        window = self.opened(entry())
        window.close()
        window.open()
        self.assertFalse(window.message.isVisibleTo(window))
        self.assertEqual(self.watcher.asked, ["02bc524c"])

    def testAReopenFetchesAReplyThatWentOldWhileClosed(self):
        window = self.opened(entry())
        window.close()
        self.state(entry(revision=2))
        window.lastFetch.clear()
        window.open()
        self.assertEqual(self.watcher.asked, ["02bc524c"] * 2)

    def testAHistoryAnswerThatLandsWhileClosedIsKept(self):
        self.watcher.hold = True
        window = self.opened(entry())
        window.close()
        key, onAnswer = self.watcher.waiting.pop()
        onAnswer(reply(key), None)
        window.lastFetch.clear()
        window.open()
        self.assertFalse(window.message.isVisibleTo(window))
        self.assertEqual(self.watcher.asked, ["02bc524c"])

    def testAnErrorThatLandsWhileClosedLeavesTheNextOpenItsTry(self):
        self.watcher.hold = True
        window = self.opened(entry())
        window.close()
        key, onAnswer = self.watcher.waiting.pop()
        onAnswer(None, serviceClient.UNDECODABLE)
        self.assertEqual(window.errors, {})
        self.watcher.hold = False
        window.lastFetch.clear()
        window.open()
        self.assertEqual(self.watcher.asked, ["02bc524c"] * 2)
        self.assertFalse(window.message.isVisibleTo(window))

    def testEstimatedSlotsReachTheChart(self):
        summary = reply("02bc524c")
        summary["recent"] = [[NOW - 7200, 70, None, None, False], [NOW, 62, None, None, False]]
        summary["recentEstimated"] = [0]
        self.watcher.answers["02bc524c"] = (summary, None)
        window = self.opened(entry())
        self.assertEqual(window.levelChart.estimated, {0})
        month = levelsReply("02bc524c", "month")
        month["estimated"] = [2, 3]
        self.watcher.levelAnswers[("02bc524c", "month")] = (month, None)
        window.pickRange("month")
        self.assertEqual(window.levelChart.estimated, {2, 3})
        # a service from before estimates sends no field
        self.watcher.levelAnswers[("02bc524c", "day")] = (levelsReply("02bc524c", "day"), None)
        window.pickRange("day")
        self.assertEqual(window.levelChart.estimated, set())

    def testARangeWhoseReadingsEndInAGapSaysItHasReadings(self):
        summary = reply("02bc524c")
        summary["recent"] = [[NOW - 7200, None, None, None, False], [NOW, None, None, None, False]]
        summary["recentReadings"] = True
        self.watcher.answers["02bc524c"] = (summary, None)
        window = self.opened(entry())
        self.assertEqual(window.levelChart.summary(), charts.RANGE_UNKNOWN["week"])
        month = levelsReply("02bc524c", "month")
        month["slots"] = [[NOW - (59 - index) * 12 * 60 * 60, None, None, None, False] for index in range(60)]
        month["readings"] = True
        self.watcher.levelAnswers[("02bc524c", "month")] = (month, None)
        window.pickRange("month")
        self.assertEqual(window.levelChart.summary(), charts.RANGE_UNKNOWN["month"])
        # a service from before the field sends none
        day = levelsReply("02bc524c", "day")
        day["slots"] = [[NOW - (47 - index) * 30 * 60, None, None, None, False] for index in range(48)]
        self.watcher.levelAnswers[("02bc524c", "day")] = (day, None)
        window.pickRange("day")
        self.assertEqual(window.levelChart.summary(), charts.RANGE_EMPTY["day"])

    def decodedReplies(self, readAt, gapAt):
        # a recorder's own replies, through the service client's decoders the way a D-Bus reply reaches the window
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        now = [int(NOW) + readAt]
        recorder = history.Recorder(folder, lambda: now[0], timers=False, monotonic=lambda: float(now[0]))
        self.addCleanup(recorder.stop)
        recorder.addReading("02bc524c", hidpp.BatteryReading(62, 0), history.ORIGIN_READ, name="PRO X3 SUPERSTRIKE", at=now[0])
        now[0] = int(NOW) + gapAt
        recorder.tick()
        recorder.addMarker("02bc524c", history.ORIGIN_GAP, at=now[0])
        now[0] = int(NOW)

        def replyOf(payload):
            return QDBusMessage.createMethodCall("a.b", "/a", "a.b", "c").createReply([json.dumps(payload, sort_keys=True)])
        summary = serviceClient.historyFrom(replyOf(recorder.summary("02bc524c")), "02bc524c")
        month = serviceClient.levelsFrom(replyOf(recorder.levels("02bc524c", "month")), "02bc524c", "month")
        return summary, month

    def chartSummaries(self, summary, month):
        self.watcher.answers["02bc524c"] = (summary, None)
        self.watcher.levelAnswers[("02bc524c", "month")] = (month, None)
        window = self.opened(entry())
        week = window.levelChart.summary()
        window.pickRange("month")
        return week, window.levelChart.summary()

    def testTheServicesReadingsFlagsReachTheChartForARangeEndingInAGap(self):
        summary, month = self.decodedReplies(-600, -590)
        self.assertEqual((summary["recentReadings"], month["readings"]), (True, True))
        self.assertEqual(self.chartSummaries(summary, month), (charts.RANGE_UNKNOWN["week"], charts.RANGE_UNKNOWN["month"]))

    def testTheServicesReadingsFlagsReachTheChartForAnEmptyRange(self):
        summary, month = self.decodedReplies(-40 * 24 * 60 * 60, -40 * 24 * 60 * 60 + 10)
        self.assertEqual((summary["recentReadings"], month["readings"]), (False, False))
        self.assertEqual(self.chartSummaries(summary, month), (charts.RANGE_EMPTY["week"], charts.RANGE_EMPTY["month"]))

    def testAnOlderServicesRepliesWithoutTheFlagsSayTheRangeIsEmpty(self):
        summary, month = self.decodedReplies(-600, -590)
        del summary["recentReadings"]
        del month["readings"]
        self.assertEqual(self.chartSummaries(summary, month), (charts.RANGE_EMPTY["week"], charts.RANGE_EMPTY["month"]))

    def testARangeErrorThatLandsWhileClosedLeavesTheNextOpenItsTry(self):
        window = self.opened(entry())
        self.watcher.holdLevels = True
        window.pickRange("month")
        window.close()
        key, rangeName, onAnswer = self.watcher.waitingLevels.pop()
        onAnswer(None, serviceState.READ_ALL_LIMITED)
        self.assertEqual((window.levelErrors, window.levelRetryTimer.isActive()), ({}, False))
        self.watcher.holdLevels = False
        window.lastFetch.clear()
        window.open()
        self.assertEqual(self.watcher.levelAsks, [("02bc524c", "month")] * 2)
        self.assertEqual(window.levelChart.slots, levelsReply("02bc524c", "month")["slots"])

    def testARangeAnswerThatLandsWhileClosedIsKept(self):
        window = self.opened(entry())
        self.watcher.holdLevels = True
        window.pickRange("month")
        window.close()
        key, rangeName, onAnswer = self.watcher.waitingLevels.pop()
        onAnswer(levelsReply(key, rangeName), None)
        window.lastFetch.clear()
        window.open()
        self.assertEqual(self.watcher.levelAsks, [("02bc524c", "month")])
        self.assertEqual(window.levelChart.slots, levelsReply("02bc524c", "month")["slots"])

    def testARangeAnswerInTheQuietAfterAReopenSwapsTheBarsAtOnce(self):
        for rangeName in ("month", "day"):
            with self.subTest(rangeName=rangeName):
                window = self.opened(entry())
                window.pickRange("week")
                window.forgetLevels()
                self.watcher.holdLevels = True
                window.pickRange(rangeName)
                window.close()
                window.lastFetch.clear()
                window.open()
                self.assertTrue(window.isQuiet())
                self.assertGreater(window.motionFactor, 0.0)
                key, asked, onAnswer = self.watcher.waitingLevels.pop()
                self.watcher.holdLevels = False
                onAnswer(levelsReply(key, asked), None)
                self.assertEqual(window.levelChart.slots, levelsReply(key, rangeName)["slots"])
                self.assertEqual(window.chartCrossfade.animation.state(), QAbstractAnimation.State.Stopped)
                self.assertFalse(window.chartCrossfade.isVisible())
                self.assertIsNone(window.chartCrossfade.picture)
                window.close()

    def testARangeAnswerPastTheQuietStillCrossfades(self):
        window = self.opened(entry())
        self.watcher.holdLevels = True
        window.pickRange("month")
        window.close()
        window.lastFetch.clear()
        window.open()
        self.pastOpen(window)
        key, asked, onAnswer = self.watcher.waitingLevels.pop()
        onAnswer(levelsReply(key, asked), None)
        self.assertEqual(window.chartCrossfade.animation.state(), QAbstractAnimation.State.Running)

    def testAReopenDoesntAskAgainForARangeOnItsWay(self):
        window = self.opened(entry())
        self.watcher.holdLevels = True
        window.pickRange("month")
        window.close()
        window.lastFetch.clear()
        window.open()
        self.assertEqual(self.watcher.levelAsks, [("02bc524c", "month")])

    def testAServiceRestartForgetsTheReplies(self):
        window = self.opened(entry())
        self.watcher.serviceRestarted.emit()
        # the revisions started over, so the reply is gone and the fetch for it waits out the gap
        self.assertEqual((window.replies, window.message.text()), ({}, historyWindow.LOADING_TEXT))
        self.assertTrue(window.fetchTimer.isActive())
        window.lastFetch.clear()
        self.watcher.serviceRestarted.emit()
        self.assertEqual(len(self.watcher.asked), 2)

    def testAHistoryReplyFromBeforeAServiceRestartIsSetAside(self):
        self.watcher.hold = True
        window = self.opened(entry())
        key, answer = self.watcher.waiting.pop()
        self.watcher.serviceRestarted.emit()
        answer(reply(key), None)
        self.assertEqual(window.replies, {})
        window.lastFetch.clear()
        window.fetchSelected()
        self.assertEqual(self.watcher.asked, [key, key])

    def testAServiceRestartWaitsOutTheSettleTimeForAUPowerMouse(self):
        # the new service writes a UPower mouse's first row only after its hold, so a fetch at the restart would miss it
        window = self.opened(entry())
        self.upowerChange()
        self.settle(window)
        window.lastFetch.clear()
        self.watcher.asked.clear()
        self.watcher.serviceRestarted.emit()
        self.assertEqual(self.watcher.asked, [])
        self.assertGreater(window.fetchTimer.remainingTime(), (historyWindow.UPOWER_SETTLE_SECONDS - 1) * 1000)

    def testAStateChangeWhileClosedKeepsTheSidebarsWidth(self):
        two = (entry(), entry(key="11111111", name="MX Master 3S", reading=hidpp.BatteryReading(18, 0)))
        window = self.opened(*two)
        window.close()
        self.state(*two)
        self.assertEqual(window.width(), historyWindow.PANE_WIDTH + historyWindow.SIDEBAR_WIDTH)

    def testOpeningAMinimizedWindowBringsItBack(self):
        window = self.opened(entry())
        window.showMinimized()
        self.assertTrue(window.isMinimized())
        window.open()
        self.assertEqual((window.isMinimized(), window.isVisible()), (False, True))

    def testAReopenedWindowStartsOnTheTraysMouse(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S", reading=hidpp.BatteryReading(18, 0)))
        shown = self.mouseList.shownMouse().key
        other = "11111111" if shown == "02bc524c" else "02bc524c"
        window.pick(other)
        window.close()
        window.open()
        self.assertEqual(window.selected, shown)
        self.assertEqual(window.sidebar.pillAnimation.state(), QAbstractAnimation.State.Stopped)
        self.assertEqual(window.sidebar.shownPill(), window.sidebar.rowRect(window.sidebar.selectedIndex()))

    def testAReopenWithANewerReplyDoesntMorphTheBars(self):
        window = self.opened(entry())
        window.close()
        newer = reply("02bc524c")
        newer["recent"] = [[NOW + 60, 20, None, None, False]]
        self.watcher.answers["02bc524c"] = (newer, None)
        self.state(entry(revision=2))
        window.lastFetch.clear()
        window.open()
        self.assertEqual(window.levelChart.slots, newer["recent"])
        self.assertIsNone(window.levelChart.fromRects)
        self.assertNotEqual(window.levelChart.morph.state(), QAbstractAnimation.State.Running)

    def testAReopenOnTheTraysMouseDoesntFadeTheGlow(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S", reading=hidpp.BatteryReading(18, 0)))
        shown = self.mouseList.shownMouse().key
        other = "11111111" if shown == "02bc524c" else "02bc524c"
        window.pick(other)
        window.paneCrossfade.finish()
        # the glow only fades once a paint has made the backdrop, and a closed window keeps it for the next open
        window.grab()
        before = QColor(window.glow)
        window.close()
        window.open()
        self.assertEqual(window.glowAnimation.state(), QAbstractAnimation.State.Stopped)
        self.assertNotEqual(window.glow, before)
        self.assertEqual(window.glow, glass.stateColor(window.theme, window.selectedMouse(), False))

    def testTheQuietAfterAnOpenEndsWithItsTime(self):
        window = self.opened(entry())
        self.assertTrue(window.isQuiet())
        with mock.patch.object(window, "openedClock") as clock:
            clock.isValid.return_value = True
            clock.hasExpired.side_effect = lambda ms: ms <= historyWindow.OPEN_QUIET_MS
            self.assertFalse(window.isQuiet())
        self.pastOpen(window)
        self.assertFalse(window.isQuiet())

    def testEveryAnimationButTheCrossfadesUsesTheSharedEaseOut(self):
        window = self.opened(entry())
        for animation in (window.segments.animation, window.rangeControl.animation, window.glowAnimation, window.sidebar.pillAnimation, window.levelChart.morph, window.choiceMenu.animation):
            self.assertEqual(animation.easingCurve().type(), QEasingCurve.Type.BezierSpline)
            self.assertEqual(round(animation.easingCurve().valueForProgress(0.25), 3), 0.775)
        for animation in (window.paneCrossfade.animation, window.chartCrossfade.animation, window.popup.textAnimation):
            self.assertEqual(animation.easingCurve().type(), QEasingCurve.Type.InOutQuad)

    def testTheFadesAreOnlyOnWhileTheyRun(self):
        # an opacity effect draws its widget from a cached image, so the chart's fade inside an idle pane fade never showed until the window lost focus
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S", reading=hidpp.BatteryReading(18, 0)))
        window.motionFactor = 1.0
        self.assertFalse(window.paneFade.isEnabled())
        window.showChart(1)
        self.assertTrue(window.chartFade.isEnabled())
        window.chartCrossfade.animation.setCurrentTime(window.chartCrossfade.animation.duration())
        self.assertFalse(window.chartFade.isEnabled())
        window.pick("11111111")
        self.assertTrue(window.paneFade.isEnabled())
        window.paneCrossfade.animation.setCurrentTime(window.paneCrossfade.animation.duration())
        self.assertFalse(window.paneFade.isEnabled())

    def testTurningMotionOffMidFadeLeavesTheFadeOff(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S", reading=hidpp.BatteryReading(18, 0)))
        window.motionFactor = 1.0
        window.showChart(1)
        window.pick("11111111")
        window.motionFactor = 0.0
        window.showChart(2)
        window.pick("02bc524c")
        self.assertEqual((window.chartFade.isEnabled(), window.paneFade.isEnabled()), (False, False))

    def testTheRangeControlShowsOnlyWithTheLevelChart(self):
        window = self.opened(entry())
        self.assertTrue(window.rangeControl.isVisibleTo(window))
        window.segments.choose(1, animate=False)
        self.assertFalse(window.rangeControl.isVisibleTo(window))
        window.segments.choose(0, animate=False)
        self.assertTrue(window.rangeControl.isVisibleTo(window))

    def testALabelNeverReadsTheMouseNameAsRichText(self):
        window = self.opened(entry(name="<b>X</b>"))
        self.assertEqual(window.nameLabel.text(), "<B>X</B>")
        labels = window.findChildren(historyWindow.QLabel)
        self.assertTrue(labels)
        for each in labels:
            self.assertEqual(each.textFormat(), Qt.TextFormat.PlainText)

    def testAWaitingNotRefreshedLineKeepsTheOldLines(self):
        window = self.opened(entry())
        before = [each.text() for each in window.lineLabels]
        self.watcher.answers["02bc524c"] = (None, serviceState.HISTORY_UNAVAILABLE)
        window.lastFetch.clear()
        self.state(entry(revision=2))
        self.assertEqual(len(self.watcher.asked), 2)
        self.assertEqual(window.refreshLabel.text(), historyWindow.NOT_REFRESHED_TEXT)
        self.assertEqual([each.text() for each in window.lineLabels], before)
        self.assertFalse(window.message.isVisibleTo(window))
        del self.watcher.answers["02bc524c"]
        window.lastFetch.clear()
        self.state(entry(revision=3))
        self.assertEqual(window.refreshLabel.text(), "")

    def testAReplyOlderThanTwoHoursIsAskedForAgain(self):
        old = reply("02bc524c")
        old["recent"] = [[time.time() - 3 * 60 * 60, 62, None, None, False]]
        self.watcher.answers["02bc524c"] = (old, None)
        window = self.opened(entry())
        self.assertEqual(self.watcher.asked, ["02bc524c"])
        self.assertFalse(window.ageTimer.isActive())
        self.assertTrue(window.fetchTimer.isActive())
        window.lastFetch.clear()
        fresh = reply("02bc524c")
        # built now, since NOW is from when the suite loaded and the cap check fails once it is two minutes old
        fresh["recent"] = [[time.time() + 60, 62, None, None, False]]
        self.watcher.answers["02bc524c"] = (fresh, None)
        window.refresh()
        self.assertEqual(self.watcher.asked, ["02bc524c"] * 2)
        # the fresh reply waits for its own two hours, and not a second less than the clock allows
        self.assertTrue(window.ageTimer.isActive())
        self.assertGreater(window.ageTimer.interval(), (historyWindow.STALE_SLOT_SECONDS - 60) * 1000)
        self.assertLessEqual(window.ageTimer.interval(), historyWindow.STALE_SLOT_SECONDS * 1000)
        window.lastFetch.clear()
        window.refresh()
        self.assertEqual(len(self.watcher.asked), 2)

    def testAReplyFromBeforeTheClockWasSetBackIsAskedForAgain(self):
        ahead = reply("02bc524c")
        # the service answered, then the clock was set five hours back
        ahead["recent"] = [[time.time() + 5 * 60 * 60, 62, None, None, False]]
        self.watcher.answers["02bc524c"] = (ahead, None)
        window = self.opened(entry())
        self.assertEqual(self.watcher.asked, ["02bc524c"])
        self.assertTrue(window.isOld(window.selectedMouse(), window.replies["02bc524c"]))
        self.assertFalse(window.ageTimer.isActive())
        self.assertTrue(window.fetchTimer.isActive())

    def testThePortalsDarkChoiceWinsOverALightPalette(self):
        saved = QPalette(app.palette())
        light = QPalette(saved)
        light.setColor(QPalette.ColorRole.Window, QColor("#F6F6F6"))
        app.setPalette(light)
        try:
            window = self.opened(entry())
            window.setPortal("color-scheme", 0)
            self.assertIs(window.theme, glass.LIGHT)
            window.setPortal("color-scheme", panelColor.PREFER_DARK)
            self.assertIs(window.theme, glass.DARK)
        finally:
            app.setPalette(saved)

    def portalSignal(self, key, value):
        # a stand-in, since PyQt6 unwraps a variant when it reads a real message's arguments, and the unwrap in onPortalSetting would never be tested
        return mock.Mock(arguments=lambda: [panelColor.APPEARANCE, key, QDBusVariant(value)])

    def openWithPortal(self, answers, scheme=0, motion=0):
        bus = PortalBus(answers)
        self.window.sessionBus = bus
        self.window.portalScheme = scheme
        self.window.reducedMotion = motion
        self.state(entry())
        self.window.open()
        QTest.qWait(50)
        return bus

    def testTheWindowWatchesThePortalAndReadsBothSettings(self):
        bus = self.openWithPortal({"color-scheme": panelColor.PREFER_DARK, "reduced-motion": 1})
        self.assertEqual(bus.subscriptions, [(panelColor.PORTAL_SERVICE, panelColor.PORTAL_PATH, panelColor.SETTINGS_INTERFACE, "SettingChanged")])
        self.assertEqual((self.window.portalScheme, self.window.reducedMotion, self.window.motionFactor), (panelColor.PREFER_DARK, 1, 0.0))

    def testAPortalThatTimesOutKeepsWhatTheWindowKnew(self):
        noReply = "org.freedesktop.DBus.Error.NoReply"
        self.openWithPortal({"color-scheme": noReply, "reduced-motion": noReply}, panelColor.PREFER_DARK, 1)
        self.assertEqual((self.window.portalScheme, self.window.reducedMotion, self.window.motionFactor), (panelColor.PREFER_DARK, 1, 0.0))

    def testAPortalWithoutTheKeyResetsIt(self):
        self.openWithPortal({"color-scheme": panelColor.NOT_FOUND, "reduced-motion": panelColor.UNKNOWN_METHOD}, panelColor.PREFER_DARK, 1)
        self.assertEqual((self.window.portalScheme, self.window.reducedMotion, self.window.motionFactor), (0, 0, 1.0))

    def testAPortalReadThatLandsAfterASignalKeepsTheSignalsValue(self):
        self.window.sessionBus = PortalBus({"color-scheme": panelColor.PREFER_DARK, "reduced-motion": 1})
        self.state(entry())
        self.window.open()
        self.window.onPortalSetting(self.portalSignal("color-scheme", 0))
        self.window.onPortalSetting(self.portalSignal("reduced-motion", 0))
        QTest.qWait(50)
        self.assertEqual((self.window.portalScheme, self.window.reducedMotion), (0, 0))

    def testOneFailedReadDoesntHoldBackTheOther(self):
        self.openWithPortal({"color-scheme": "org.freedesktop.DBus.Error.NoReply", "reduced-motion": 1}, panelColor.PREFER_DARK, 0)
        self.assertEqual((self.window.portalScheme, self.window.reducedMotion), (panelColor.PREFER_DARK, 1))

    def testTheReducedMotionChoiceTurnsTheFadesOff(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        self.assertEqual(window.motionFactor, 1.0)
        window.onPortalSetting(self.portalSignal("reduced-motion", 1))
        self.assertEqual(window.motionFactor, 0.0)
        window.pick("11111111")
        self.assertEqual((window.paneCrossfade.animation.state(), window.paneFade.isEnabled()), (QAbstractAnimation.State.Stopped, False))

    def testAKnownReducedMotionSurvivesAReopen(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        window.setPortal("reduced-motion", 1)
        window.close()
        window.open()
        self.assertEqual(window.motionFactor, 0.0)
        window.pick("11111111")
        self.assertEqual(window.paneCrossfade.animation.state(), QAbstractAnimation.State.Stopped)
        window.setPortal("reduced-motion", 0)
        self.assertEqual(window.motionFactor, 1.0)

    def testTurningMotionOffFinishesWhatIsRunning(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S", reading=hidpp.BatteryReading(18, 0)))
        window.motionFactor = 1.0
        self.pastOpen(window)
        # the glow only fades once a first paint has made the backdrop
        window.grab()
        window.pick("11111111")
        window.segments.choose(2)
        window.setGlow(QColor("#FF0000"))
        running = (window.paneCrossfade.animation, window.chartCrossfade.animation, window.segments.animation, window.glowAnimation, window.sidebar.pillAnimation)
        for animation in running:
            self.assertEqual(animation.state(), QAbstractAnimation.State.Running)
        window.setPortal("reduced-motion", 1)
        for animation in running:
            self.assertEqual(animation.state(), QAbstractAnimation.State.Stopped)
        self.assertEqual((window.paneFade.opacity(), window.paneFade.isEnabled(), window.chartFade.isEnabled()), (1.0, False, False))
        self.assertEqual(window.segments.thumb, window.segments.segmentRect(2))
        self.assertEqual(window.sidebar.pill, window.sidebar.rowRect(window.sidebar.selectedIndex()))
        self.assertEqual(window.glow, QColor("#FF0000"))

    def testTurningMotionOffFinishesTheBarMorph(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        self.pastOpen(window)
        newer = reply("02bc524c")
        newer["recent"] = [[NOW + 60, 20, None, None, False]]
        saved = window.replies["02bc524c"]
        window.replies["02bc524c"] = historyWindow.Reply(newer, saved.revision, saved.askedAt)
        window.refresh()
        self.assertEqual(window.levelChart.morph.state(), QAbstractAnimation.State.Running)
        window.setPortal("reduced-motion", 1)
        self.assertEqual(window.levelChart.morph.state(), QAbstractAnimation.State.Stopped)
        self.assertEqual(window.levelChart.morphProgress, 1.0)

    def testTheThumbGrowsAsItSlides(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        segments = window.segments
        segments.choose(1)
        segments.animation.setCurrentTime(segments.animation.duration() // 2)
        self.assertTrue(76 < segments.thumb.width() < 134, segments.thumb.width())
        self.assertTrue(segments.segmentX(0) < segments.thumb.x() < segments.segmentX(1), segments.thumb.x())
        segments.animation.setCurrentTime(segments.animation.duration())
        self.assertEqual(segments.thumb, segments.segmentRect(1))

    def testASecondClickMidSlideCarriesOnFromWhereTheThumbIs(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        segments = window.segments
        segments.choose(2)
        segments.animation.setCurrentTime(segments.animation.duration() // 2)
        before = QRectF(segments.thumb)
        segments.choose(0)
        self.assertEqual(segments.animation.startValue(), before)

    def testTheBoldLabelChangesAsTheThumbPassesHalfway(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        segments = window.segments
        segments.choose(2)
        segments.animation.setCurrentTime(1)
        self.assertEqual(segments.underThumb(), 0)
        segments.animation.setCurrentTime(segments.animation.duration())
        self.assertEqual(segments.underThumb(), 2)

    def testTheBoldLabelIsTheOneUnderTheThumbMidSlide(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        segments = window.segments
        segments.choose(2)
        for time in range(1, segments.animation.duration()):
            segments.animation.setCurrentTime(time)
            if (segments.underThumb() == 1):
                break
        self.assertEqual(segments.underThumb(), 1)
        self.assertEqual(segments.index, 2)
        asked = []
        real = historyWindow.font

        def recording(size, weight=historyWindow.QFont.Weight.Normal):
            asked.append(weight)
            return real(size, weight)

        with mock.patch.object(historyWindow, "font", recording):
            segments.grab()
        bold = [index for index, weight in enumerate(asked) if weight == historyWindow.QFont.Weight.DemiBold]
        self.assertEqual(bold, [1])

    def testThePillSlidesBetweenMice(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        window.motionFactor = 1.0
        sidebar = window.sidebar
        window.pick("11111111")
        sidebar.pillAnimation.setCurrentTime(sidebar.pillAnimation.duration() // 2)
        self.assertTrue(sidebar.rowRect(0).y() < sidebar.pill.y() < sidebar.rowRect(1).y(), sidebar.pill.y())
        sidebar.pillAnimation.setCurrentTime(sidebar.pillAnimation.duration())
        self.assertEqual(sidebar.pill, sidebar.rowRect(1))

    def testMinimizingAndRestoringKeepsTheSelectionDrawn(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        window.showMinimized()
        QApplication.processEvents()
        window.showNormal()
        QApplication.processEvents()
        sidebar = window.sidebar
        self.assertEqual(sidebar.shownPill(), sidebar.rowRect(sidebar.selectedIndex()))

    def testResizingAfterAHideLeavesThePillCleared(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        sidebar = window.sidebar
        sidebar.hide()
        sidebar.resize(sidebar.width() + 10, sidebar.height())
        self.assertIsNone(sidebar.pill)

    def testARemovedSelectionDoesNotSlide(self):
        window = self.opened(entry(), entry(key="second"), entry(key="third"))
        window.motionFactor = 1.0
        window.pick("third")
        window.sidebar.pillAnimation.setCurrentTime(window.sidebar.pillAnimation.duration())
        self.state(entry(), entry(key="second"))
        QApplication.processEvents()
        sidebar = window.sidebar
        self.assertNotEqual(window.selected, "third")
        self.assertEqual(sidebar.pillAnimation.state(), QAbstractAnimation.State.Stopped)
        self.assertEqual(sidebar.pill, sidebar.rowRect(sidebar.selectedIndex()))

    def testThePillJumpsWhenMotionIsOff(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        window.motionFactor = 0.0
        window.pick("11111111")
        self.assertEqual(window.sidebar.pill, window.sidebar.rowRect(1))

    def testNewTextForTheSameMouseDoesNotRestartTheSlide(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        window.motionFactor = 1.0
        sidebar = window.sidebar
        window.pick("11111111")
        sidebar.pillAnimation.setCurrentTime(100)
        sidebar.setRows([(row[0], row[1], "50%") + row[3:] for row in sidebar.rows], sidebar.selected)
        self.assertEqual(sidebar.pillAnimation.state(), QAbstractAnimation.State.Running)
        self.assertEqual(sidebar.pillAnimation.currentTime(), 100)

    def assertShowsTheOutgoing(self, fade, outgoing, effect, incoming):
        # the picture is the outgoing content itself, and an early frame still shows it over a spot the incoming content leaves clear
        self.assertEqual(fade.picture.toImage(), outgoing)
        # a range switch draws the incoming chart at full strength, so it has no effect to turn off
        if (effect is not None):
            effect.setEnabled(False)
        clear = incoming.grab().toImage()
        if (effect is not None):
            effect.setEnabled(True)
        point = self.inkOnlyIn(outgoing, clear)
        self.assertIsNotNone(point)
        fade.animation.setCurrentTime(fade.animation.duration() // 20)
        # drawn onto a clear image without the window background a grab would fill in first
        frame = QImage(fade.size(), QImage.Format.Format_ARGB32_Premultiplied)
        frame.fill(0)
        fade.render(frame, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
        self.assertGreater(frame.pixelColor(*point).alpha(), 100)
        self.assertAlmostEqual(frame.pixelColor(*point).alpha(), outgoing.pixelColor(*point).alpha() * historyWindow.pictureOpacity(fade.elapsed), delta=3)

    def testAPickCrossfadesFromAPictureOfTheOldPane(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S", reading=hidpp.BatteryReading(15, 0)))
        window.motionFactor = 1.0
        fade = window.paneCrossfade
        self.assertFalse(fade.isVisible())
        outgoing = window.content.grab().toImage()
        window.pick("11111111" if window.selected == "02bc524c" else "02bc524c")
        self.assertTrue(fade.isVisible())
        self.assertTrue(window.paneFade.isEnabled())
        self.assertShowsTheOutgoing(fade, outgoing, window.paneFade, window.content)
        self.assertEqual(fade.animation.duration(), historyWindow.PANE_FADE_MS)
        fade.animation.setCurrentTime(fade.animation.duration())
        self.assertFalse(fade.isVisible())
        self.assertIsNone(fade.picture)
        self.assertFalse(window.paneFade.isEnabled())

    def testAPickWithMotionOffShowsNoPicture(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        window.motionFactor = 0.0
        window.pick("11111111")
        self.assertFalse(window.paneCrossfade.isVisible())
        self.assertFalse(window.paneFade.isEnabled())

    def testAPickDuringACrossfadeStartsAFreshPicture(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        window.motionFactor = 1.0
        fade = window.paneCrossfade
        window.pick("11111111")
        first = fade.picture
        fade.animation.setCurrentTime(fade.animation.duration() // 2)
        window.pick("02bc524c")
        self.assertIsNot(fade.picture, first)
        self.assertLess(fade.animation.currentTime(), 20)
        self.assertEqual(fade.animation.state(), QAbstractAnimation.State.Running)
        self.assertEqual(window.paneFade.opacity(), 0.0)
        self.assertTrue(window.paneFade.isEnabled())

    def drawnAtFullStrength(self, widget):
        # the window's chartFade can be an effect the chart doesn't carry, so the chart's own effect is the one that counts
        effect = widget.graphicsEffect()
        return effect is None or not effect.isEnabled()

    def inkOnlyIn(self, image, other):
        # a point the outgoing picture inks and the finished incoming content leaves clear
        for y in range(0, image.height(), 2):
            for x in range(0, image.width(), 2):
                if (image.pixelColor(x, y).alpha() > 200 and other.pixelColor(x, y).alpha() == 0):
                    return (x, y)
        return None

    def testAPickDuringACrossfadeTakesItsPictureOfWhatsOnScreen(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S", reading=hidpp.BatteryReading(15, 0)))
        window.motionFactor = 1.0
        fade = window.paneCrossfade
        first = window.selected
        window.pick("11111111" if first == "02bc524c" else "02bc524c")
        outgoing = fade.picture.toImage()
        fade.animation.setCurrentTime(fade.animation.duration() // 5)
        shownOpacity = historyWindow.pictureOpacity(fade.elapsed)
        window.paneFade.setEnabled(False)
        finished = window.content.grab().toImage()
        window.paneFade.setEnabled(True)
        point = self.inkOnlyIn(outgoing, finished)
        self.assertIsNotNone(point)
        window.pick(first)
        picture = fade.picture.toImage()
        self.assertNotEqual(picture, finished)
        # the first mouse's picture was still fading out over that spot, so the new picture keeps it at the strength it had
        self.assertAlmostEqual(picture.pixelColor(*point).alpha(), outgoing.pixelColor(*point).alpha() * shownOpacity, delta=3)

    def testAChartSwitchDuringACrossfadeTakesItsPictureOfWhatsOnScreen(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        fade = window.chartCrossfade
        window.segments.choose(1)
        outgoing = fade.picture.toImage()
        fade.animation.setCurrentTime(fade.animation.duration() // 5)
        shownOpacity = historyWindow.pictureOpacity(fade.elapsed)
        window.chartFade.setEnabled(False)
        finished = window.hoursChart.grab().toImage()
        window.chartFade.setEnabled(True)
        point = self.inkOnlyIn(outgoing, finished)
        self.assertIsNotNone(point)
        window.segments.choose(2)
        picture = fade.picture.toImage()
        self.assertNotEqual(picture, finished)
        self.assertAlmostEqual(picture.pixelColor(*point).alpha(), outgoing.pixelColor(*point).alpha() * shownOpacity, delta=3)

    def testARangeSwitchDuringACrossfadeTakesItsPictureOfWhatsOnScreen(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        fade = window.chartCrossfade
        window.pickRange("month")
        self.assertEqual(fade.animation.state(), QAbstractAnimation.State.Running)
        outgoing = fade.picture.toImage()
        fade.animation.setCurrentTime(fade.animation.duration() // 5)
        shownOpacity = historyWindow.pictureOpacity(fade.elapsed)
        window.chartFade.setEnabled(False)
        finished = window.levelChart.grab().toImage()
        window.chartFade.setEnabled(True)
        point = self.inkOnlyIn(outgoing, finished)
        self.assertIsNotNone(point)
        window.pickRange("week")
        picture = fade.picture.toImage()
        self.assertNotEqual(picture, finished)
        self.assertAlmostEqual(picture.pixelColor(*point).alpha(), outgoing.pixelColor(*point).alpha() * shownOpacity, delta=3)

    def testAPickSettlesARunningChartCrossfade(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        window.motionFactor = 1.0
        window.segments.choose(1)
        window.chartCrossfade.animation.setCurrentTime(window.chartCrossfade.animation.duration() // 2)
        window.pick("11111111" if window.selected == "02bc524c" else "02bc524c")
        self.assertEqual(window.chartCrossfade.animation.state(), QAbstractAnimation.State.Stopped)
        self.assertIsNone(window.chartCrossfade.picture)
        self.assertFalse(window.chartFade.isEnabled())
        self.assertEqual(window.paneCrossfade.animation.state(), QAbstractAnimation.State.Running)

    def testAPickRightAfterARangeSwitchEndsWithBothFadesOff(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        window.motionFactor = 1.0
        window.pickRange("month")
        self.assertTrue(self.drawnAtFullStrength(window.levelChart))
        window.pick("11111111" if window.selected == "02bc524c" else "02bc524c")
        window.paneCrossfade.animation.setCurrentTime(window.paneCrossfade.animation.duration())
        self.assertEqual((self.drawnAtFullStrength(window.levelChart), window.paneFade.isEnabled()), (True, False))
        self.assertEqual((window.chartCrossfade.isVisible(), window.paneCrossfade.isVisible()), (False, False))

    def testAChartSwitchCrossfadesFromAPictureOfTheOldChart(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        fade = window.chartCrossfade
        self.assertFalse(fade.isVisible())
        outgoing = window.levelChart.grab().toImage()
        window.segments.choose(1)
        self.assertTrue(fade.isVisible())
        self.assertTrue(window.chartFade.isEnabled())
        self.assertFalse(window.levelChart.isVisible())
        self.assertShowsTheOutgoing(fade, outgoing, window.chartFade, window.hoursChart)
        fade.animation.setCurrentTime(fade.animation.duration())
        self.assertFalse(fade.isVisible())
        self.assertFalse(window.chartFade.isEnabled())

    def testAChartSwitchWithMotionOffShowsNoPicture(self):
        window = self.opened(entry())
        window.motionFactor = 0.0
        window.segments.choose(1)
        self.assertFalse(window.chartCrossfade.isVisible())
        self.assertFalse(window.chartFade.isEnabled())

    def testAChartSwitchDuringACrossfadeStartsAFreshPicture(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        fade = window.chartCrossfade
        window.segments.choose(1)
        first = fade.picture
        fade.animation.setCurrentTime(fade.animation.duration() // 2)
        window.segments.choose(2)
        self.assertIsNot(fade.picture, first)
        self.assertLess(fade.animation.currentTime(), 20)
        self.assertEqual(fade.animation.state(), QAbstractAnimation.State.Running)
        self.assertEqual(window.chartFade.opacity(), 0.0)

    def testAFastBackAndForthBetweenChartsEndsWithTheEffectOffAndNoPicture(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        window.segments.choose(1)
        window.segments.choose(0)
        window.segments.choose(1)
        window.chartCrossfade.animation.setCurrentTime(window.chartCrossfade.animation.duration())
        self.assertFalse(window.chartFade.isEnabled())
        self.assertFalse(window.chartCrossfade.isVisible())

    def testNoAncestorOfThePaneCrossfadeCarriesThePaneFade(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        window.motionFactor = 1.0
        window.pick("11111111")
        self.assertIs(window.content.graphicsEffect(), window.paneFade)
        widget = window.paneCrossfade.parentWidget()
        while (widget is not None):
            effect = widget.graphicsEffect()
            self.assertFalse(effect is not None and effect is window.paneFade)
            widget = widget.parentWidget()

    def testTheRangeControlStaysAboveTheChartCrossfade(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        window.segments.choose(1)
        order = window.content.children()
        self.assertGreater(order.index(window.rangeControl), order.index(window.chartCrossfade))
        window.segments.choose(0, animate=False)
        window.pickRange("month")
        order = window.content.children()
        self.assertGreater(order.index(window.rangeControl), order.index(window.chartCrossfade))

    def testAnErrorDuringTheDelayStopsTheTimer(self):
        window = self.opened(entry())
        self.watcher.holdLevels = True
        window.pickRange("month")
        self.assertTrue(window.loadingTimer.isActive())
        key, rangeName, answer = self.watcher.waitingLevels.pop()
        answer(None, "failed on purpose")
        self.assertEqual(window.levelChart.emptyText(), historyWindow.RANGE_ERROR_TEXT)
        self.assertFalse(window.loadingTimer.isActive())

    def testARangeErrorGivesWayToLoadingAtOnce(self):
        window = self.opened(entry())
        self.watcher.levelAnswers[("02bc524c", "month")] = (None, "failed on purpose")
        window.pickRange("month")
        self.assertEqual((window.levelChart.rangeName, window.levelChart.emptyText()), ("month", historyWindow.RANGE_ERROR_TEXT))
        self.watcher.holdLevels = True
        window.pickRange("day")
        # the error belongs to the month, so it isn't held up under the day
        self.assertEqual((window.levelChart.rangeName, window.levelChart.emptyText()), ("day", historyWindow.LOADING_TEXT))
        self.assertFalse(window.loadingTimer.isActive())

    def testTheDelayAppliesAgainAfterTheLevelsAreForgotten(self):
        window = self.opened(entry())
        self.watcher.holdLevels = True
        window.pickRange("month")
        window.showLoading()
        key, rangeName, answer = self.watcher.waitingLevels.pop()
        answer(levelsReply(key, rangeName), None)
        window.forgetLevels()
        window.pickRange("week")
        window.pickRange("month")
        self.assertEqual((window.levelChart.rangeName, window.levelChart.message), ("week", None))

    def testSwitchingBackToTheWeekCrossfades(self):
        window = self.opened(entry())
        window.pickRange("month")
        window.motionFactor = 1.0
        window.chartCrossfade.finish()
        outgoing = window.levelChart.grab().toImage()
        window.pickRange("week")
        self.assertEqual(window.levelChart.rangeName, "week")
        self.assertTrue(window.chartCrossfade.isVisible())
        self.assertShowsTheOutgoing(window.chartCrossfade, outgoing, None, window.levelChart)

    def testTheFirstRangeSwitchCrossfadesFromTheWholeBars(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        outgoing = window.levelChart.grab().toImage()
        window.pickRange("month")
        self.assertEqual(window.levelChart.rangeName, "month")
        self.assertShowsTheOutgoing(window.chartCrossfade, outgoing, None, window.levelChart)

    def testClosingFinishesTheCrossfades(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        window.motionFactor = 1.0
        window.pick("11111111")
        window.segments.choose(1)
        window.close()
        for fade in (window.paneCrossfade, window.chartCrossfade):
            self.assertEqual(fade.animation.state(), QAbstractAnimation.State.Stopped)
            self.assertIsNone(fade.picture)
        self.assertFalse(window.paneFade.isEnabled())
        self.assertFalse(window.chartFade.isEnabled())

    def testClosingFinishesTheGlowAndTheThumbs(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S", reading=hidpp.BatteryReading(18, 0)))
        window.motionFactor = 1.0
        self.pastOpen(window)
        window.grab()
        window.setGlow(QColor("#FF0000"))
        window.segments.choose(2)
        window.rangeControl.choose(0)
        running = (window.glowAnimation, window.segments.animation, window.rangeControl.animation)
        for animation in running:
            self.assertEqual(animation.state(), QAbstractAnimation.State.Running)
        window.close()
        for animation in running:
            self.assertEqual(animation.state(), QAbstractAnimation.State.Stopped)
        self.assertEqual((window.glow, window.segments.thumb), (QColor("#FF0000"), window.segments.segmentRect(2)))

    def testTheCrossfadeScalesWithTheMotionFactor(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        window.motionFactor = 0.5
        window.pick("11111111")
        self.assertEqual(window.paneCrossfade.animation.duration(), historyWindow.PANE_FADE_MS // 2)
        # the owner's AnimationDurationFactor of 0.5 halves it, and a 100 ms fade was mostly over in two frames
        self.assertEqual(window.paneCrossfade.animation.duration(), 150)

    def testTheCrossfadesAreHiddenOnOpen(self):
        for rangeName in ("week", "month"):
            window = historyWindow.HistoryWindow(self.mouseList, self.watcher, self.upower, self.folder, None, tray.mouseLine, tray.iconStateFor, levelRange=rangeName)
            try:
                self.state(entry())
                window.open()
                self.assertEqual((window.paneCrossfade.isVisible(), window.chartCrossfade.isVisible()), (False, False))
            finally:
                window.close()
                sip.delete(window)

    def testTheOldPictureFadesOutAsTheNewContentFadesIn(self):
        for progress in (0.0, 0.1, 0.3, 0.5, 0.8, 1.0):
            self.assertAlmostEqual(historyWindow.pictureOpacity(progress), 1.0 - glass.fadeCurve().valueForProgress(progress))
        self.assertAlmostEqual(historyWindow.pictureOpacity(0.5), 0.5)

    def testTheOldPictureAndTheNewContentFadeOnTheFadeCurve(self):
        # the strong ease out passes 0.6 at about a sixth of the time, so a fade on it read as a cut
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        window.motionFactor = 1.0
        fade = window.paneCrossfade
        window.pick("11111111")
        fade.animation.setCurrentTime(round(fade.animation.duration() * 0.3))
        opacities = []

        class RecordingPainter(historyWindow.QPainter):
            def setOpacity(self, opacity):
                opacities.append(opacity)
                super().setOpacity(opacity)

        with mock.patch.object(historyWindow, "QPainter", RecordingPainter):
            fade.grab()
        self.assertEqual(len(opacities), 1)
        self.assertAlmostEqual(opacities[0], 1.0 - glass.fadeCurve().valueForProgress(0.3), places=3)
        self.assertAlmostEqual(window.paneFade.opacity(), glass.fadeCurve().valueForProgress(0.3), places=3)

    def testTheRangeControlSitsInTheChartBoxsTopRightCorner(self):
        window = self.opened(entry())
        control = window.rangeControl.geometry()
        chart = window.chartRect
        self.assertTrue(chart.contains(QRectF(control)))
        self.assertLess(chart.right() - control.right(), 24)
        self.assertLess(control.top() - chart.top(), 12)

    def testTheWeekIsDrawnFromTheHistoryWithoutACall(self):
        window = self.opened(entry())
        self.assertEqual(self.watcher.levelAsks, [])
        self.assertEqual(window.levelChart.slots, reply("02bc524c")["recent"])

    def testPickingAnotherMouseDoesNotMorphTheBars(self):
        other = reply("11111111")
        other["recent"] = [[NOW + 60, 20, None, None, False]]
        self.watcher.answers["11111111"] = (other, None)
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S", reading=hidpp.BatteryReading(18, 0)))
        window.motionFactor = 1.0
        self.assertTrue(window.levelChart.isVisible())
        window.pick("11111111")
        self.assertEqual(window.levelChart.slots, other["recent"])
        self.assertIsNone(window.levelChart.fromRects)
        self.assertNotEqual(window.levelChart.morph.state(), QAbstractAnimation.State.Running)

    def testAFreshReplyUnderThePaneCrossfadeDoesNotMorphTheBars(self):
        low = hidpp.BatteryReading(18, 0)
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S", reading=low))
        window.motionFactor = 1.0
        self.pastOpen(window)
        shown = window.selected
        other = "11111111" if shown == "02bc524c" else "02bc524c"
        window.pick(other)
        window.pick(shown)
        window.paneCrossfade.finish()
        # the other mouse's kept reply goes old while it isn't shown, so picking it shows that reply and asks for a fresh one
        self.watcher.hold = True
        window.lastFetch.clear()
        self.state(entry(revision=2 if other == "02bc524c" else 1), entry(key="11111111", name="MX Master 3S", reading=low, revision=2 if other == "11111111" else 1))
        window.pick(other)
        self.assertEqual(window.paneCrossfade.animation.state(), QAbstractAnimation.State.Running)
        key, answer = self.watcher.waiting.pop()
        fresh = reply(key)
        fresh["recent"] = [[NOW + 60, 5, None, None, False]]
        answer(fresh, None)
        self.assertEqual(window.levelChart.slots, fresh["recent"])
        self.assertIsNone(window.levelChart.fromRects)
        self.assertNotEqual(window.levelChart.morph.state(), QAbstractAnimation.State.Running)

    def testBarsReturningFromAMessageDoNotMorph(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        self.assertTrue(window.levelChart.isVisible())
        saved = window.replies.pop("02bc524c")
        window.refresh()
        self.assertFalse(window.levelChart.isVisible())
        newer = reply("02bc524c")
        newer["recent"] = [[NOW + 60, 20, None, None, False]]
        window.replies["02bc524c"] = historyWindow.Reply(newer, saved.revision, saved.askedAt)
        window.refresh()
        self.assertTrue(window.levelChart.isVisible())
        self.assertEqual(window.levelChart.slots, newer["recent"])
        self.assertIsNone(window.levelChart.fromRects)

    def testANewReadingMorphsTheBars(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        self.pastOpen(window)
        newer = reply("02bc524c")
        newer["recent"] = [[NOW + 60, 20, None, None, False]]
        saved = window.replies["02bc524c"]
        window.replies["02bc524c"] = historyWindow.Reply(newer, saved.revision, saved.askedAt)
        window.refresh()
        self.assertIsNotNone(window.levelChart.fromRects)
        self.assertEqual(window.levelChart.morph.state(), QAbstractAnimation.State.Running)

    def testClosingTheWindowFinishesTheBarMorph(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        self.pastOpen(window)
        newer = reply("02bc524c")
        newer["recent"] = [[NOW + 60, 20, None, None, False]]
        saved = window.replies["02bc524c"]
        window.replies["02bc524c"] = historyWindow.Reply(newer, saved.revision, saved.askedAt)
        window.refresh()
        self.assertEqual(window.levelChart.morph.state(), QAbstractAnimation.State.Running)
        window.close()
        self.assertEqual(window.levelChart.morphProgress, 1.0)

    def testAStateChangeKeepsTheLevelChartsReadout(self):
        window = self.opened(entry())
        QTest.mouseMove(window.levelChart, window.levelChart.area().center().toPoint())
        hovered = window.levelChart.hover
        self.assertIsNotNone(hovered)
        self.state(entry(reading=hidpp.BatteryReading(61, 0)))
        self.assertEqual(window.levelChart.hover, hovered)

    def testClosingDropsTheLevelChartsReadout(self):
        window = self.opened(entry())
        QTest.qWaitForWindowExposed(window)
        chart = window.levelChart
        # the offscreen cursor is shared, so it's moved off first in case an earlier test left it on the same spot
        QTest.mouseMove(window.windowHandle(), QPoint(4, 4))
        QTest.mouseMove(window.windowHandle(), chart.mapTo(window, chart.area().center().toPoint()))
        self.assertIsNotNone(chart.hover)
        window.close()
        window.open()
        self.assertIsNone(chart.hover)

    def testPickingARangeAsksForItOnceAndSavesTheChoice(self):
        window = self.opened(entry())
        saved = []
        window.levelRangeChanged.connect(saved.append)
        window.pickRange("month")
        self.assertEqual((self.watcher.levelAsks, saved, window.levelChart.title), ([("02bc524c", "month")], ["month"], "Battery Level, Last 30 Days"))
        self.assertEqual(window.levelChart.slots, levelsReply("02bc524c", "month")["slots"])
        window.pickRange("week")
        window.pickRange("month")
        self.assertEqual(len(self.watcher.levelAsks), 1)
        self.assertEqual(window.rangeControl.index, historyWindow.RANGE_NAMES.index("month"))

    def testPickingTheDayShowsItsPercentBars(self):
        window = self.opened(entry())
        window.pickRange("day")
        self.assertEqual((self.watcher.levelAsks, window.levelChart.title, window.levelChart.isSpan()), ([("02bc524c", "day")], "Battery Level, Last 24 Hours", False))
        self.assertEqual(window.levelChart.slots, levelsReply("02bc524c", "day")["slots"])
        self.assertTrue(all(window.levelChart.barRect(index) is not None for index in range(48)))
        window.levelChart.hover = 47
        self.assertTrue(window.levelChart.hoverText(47).endswith(", 87%"))
        window.levelChart.grab()

    def testANewHistoryAsksForTheRangeAgain(self):
        window = self.opened(entry())
        window.pickRange("month")
        window.lastFetch.clear()
        self.state(entry(revision=2))
        self.assertEqual(self.watcher.levelAsks, [("02bc524c", "month")] * 2)

    def testARangeReplyFromBeforeANewHistoryIsSetAside(self):
        window = self.opened(entry())
        self.watcher.holdLevels = True
        window.pickRange("month")
        key, rangeName, answer = self.watcher.waitingLevels.pop()
        window.lastFetch.clear()
        self.state(entry(revision=2))
        answer(levelsReply(key, rangeName), None)
        self.assertNotIn((key, rangeName), window.freshLevels)
        self.assertEqual(self.watcher.levelAsks, [(key, "month")] * 2)

    def testALoadingRangeSaysSo(self):
        window = self.opened(entry())
        self.watcher.holdLevels = True
        window.pickRange("month")
        window.showLoading()
        self.assertEqual((window.levelChart.title, window.levelChart.emptyText()), ("Battery Level, Last 30 Days", historyWindow.LOADING_TEXT))

    def testARangeSwitchKeepsTheOldBarsUntilTheNewOnesCome(self):
        window = self.opened(entry())
        self.watcher.holdLevels = True
        window.pickRange("month")
        self.assertEqual((window.levelChart.rangeName, window.levelChart.message), ("week", None))
        self.assertTrue(window.loadingTimer.isActive())
        key, rangeName, answer = self.watcher.waitingLevels.pop()
        answer(levelsReply(key, rangeName), None)
        self.assertEqual((window.levelChart.rangeName, window.levelChart.message), ("month", None))
        self.assertEqual(window.levelChart.slots, levelsReply(key, "month")["slots"])
        self.assertFalse(window.loadingTimer.isActive())

    def testARangeThatTakesLongerThanTheDelayShowsLoading(self):
        window = self.opened(entry())
        self.watcher.holdLevels = True
        window.pickRange("month")
        window.showLoading()
        self.assertEqual((window.levelChart.rangeName, window.levelChart.emptyText()), ("month", historyWindow.LOADING_TEXT))

    def testANewMouseShowsLoadingAtOnce(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S", reading=hidpp.BatteryReading(18, 0)))
        self.watcher.holdLevels = True
        window.pickRange("month")
        shown = window.selected
        other = "11111111" if shown == "02bc524c" else "02bc524c"
        self.watcher.holdLevels = True
        window.pick(other)
        self.assertEqual((window.levelChart.rangeName, window.levelChart.emptyText()), ("month", historyWindow.LOADING_TEXT))
        self.assertFalse(window.loadingTimer.isActive())

    def testARangeSwitchFadesTheOldBarsOverTheNewOnesGrowing(self):
        window = self.opened(entry())
        window.motionFactor = 0.5
        window.pickRange("month")
        self.assertTrue(window.chartCrossfade.isVisible())
        self.assertIsNotNone(window.chartCrossfade.picture)
        # the new bars are the motion, so the chart under the picture is drawn at full strength while they grow
        self.assertTrue(self.drawnAtFullStrength(window.levelChart))
        self.assertEqual(window.levelChart.fromRects, [None] * len(window.levelChart.slots))
        self.assertEqual(window.levelChart.morph.state(), QAbstractAnimation.State.Running)
        self.assertEqual(window.levelChart.morph.duration(), historyWindow.BAR_MORPH_MS // 2)

    def testARangeSwitchWithMotionOffNeitherFadesNorGrows(self):
        window = self.opened(entry())
        window.motionFactor = 0.0
        window.pickRange("month")
        self.assertFalse(window.chartCrossfade.isVisible())
        self.assertIsNone(window.levelChart.fromRects)
        self.assertEqual(window.levelChart.morphProgress, 1.0)

    def testANewHistoryKeepsTheOldBarsWhileTheRangeReloads(self):
        window = self.opened(entry())
        window.pickRange("month")
        before = window.levelChart.slots
        self.watcher.holdLevels = True
        window.lastFetch.clear()
        self.state(entry(revision=2))
        self.assertEqual((window.levelChart.slots, window.levelChart.message), (before, None))
        self.assertEqual(self.watcher.levelAsks, [("02bc524c", "month")] * 2)

    def testAFailedReloadKeepsTheOldBarsAndSaysSo(self):
        window = self.opened(entry())
        window.pickRange("month")
        before = window.levelChart.slots
        self.watcher.levelAnswers[("02bc524c", "month")] = (None, serviceState.HISTORY_UNAVAILABLE)
        window.lastFetch.clear()
        self.state(entry(revision=2))
        self.assertEqual((window.levelChart.slots, window.refreshLabel.text()), (before, historyWindow.RANGE_NOT_REFRESHED_TEXT))
        window.pickRange("week")
        self.assertEqual(window.refreshLabel.text(), "")
        del self.watcher.levelAnswers[("02bc524c", "month")]
        window.pickRange("month")
        window.retryLevels()
        self.assertEqual(window.refreshLabel.text(), "")

    def testTheRangeLineStaysThroughARetryAndOnlyWithTheLevelChart(self):
        window = self.opened(entry())
        window.pickRange("month")
        self.watcher.levelAnswers[("02bc524c", "month")] = (None, serviceState.HISTORY_UNAVAILABLE)
        window.lastFetch.clear()
        self.state(entry(revision=2))
        self.watcher.holdLevels = True
        window.retryLevels()
        self.assertEqual(window.refreshLabel.text(), historyWindow.RANGE_NOT_REFRESHED_TEXT)
        window.segments.choose(1, animate=False)
        self.assertEqual(window.refreshLabel.text(), "")
        window.segments.choose(0, animate=False)
        self.assertEqual(window.refreshLabel.text(), historyWindow.RANGE_NOT_REFRESHED_TEXT)

    def testARefusedReloadKeepsTheOldBars(self):
        window = self.opened(entry())
        window.pickRange("month")
        before = window.levelChart.slots
        self.watcher.levelAnswers[("02bc524c", "month")] = (None, serviceState.READ_ALL_LIMITED)
        window.lastFetch.clear()
        self.state(entry(revision=2))
        self.assertEqual((window.levelChart.slots, window.levelChart.message, window.refreshLabel.text()), (before, None, ""))
        self.assertTrue(window.levelRetryTimer.isActive())

    def answerOnce(self, error):
        self.watcher.levelAnswers[("02bc524c", "month")] = (None, error)
        window = self.opened(entry())
        window.pickRange("month")
        return (window.levelChart.emptyText(), window.levelRetryTimer.isActive())

    def testAnUndecodableRangeIsntAskedForAgain(self):
        self.assertEqual(self.answerOnce(serviceClient.UNDECODABLE), (historyWindow.RANGE_ERROR_TEXT, False))

    def testARangeTheServiceDoesntKnowSaysToRestart(self):
        self.assertEqual(self.answerOnce(serviceState.INVALID_ARGS), (historyWindow.RANGE_RESTART_TEXT, False))

    def testTheCustomControlsHaveNamesForScreenReaders(self):
        window = self.opened(entry())
        window.popup.setSeconds(60)
        self.assertEqual(window.popup.accessibleName(), "Check whether mice are asleep, 1 min")
        self.assertEqual(window.choiceMenu.accessibleName(), "Check whether mice are asleep")
        self.assertEqual(window.rangeControl.accessibleName(), "Chart range, Last 7 Days")
        window.pickRange("month")
        self.assertEqual(window.rangeControl.accessibleName(), "Chart range, Last 30 Days")
        self.assertEqual((window.segments.accessibleName(), window.levelChart.accessibleName(), window.hoursChart.accessibleName()), ("Chart, Level", "Battery Level, Last 30 Days", "Hours per Charge, All Time"))
        window.segments.choose(1, animate=False)
        self.assertEqual(window.segments.accessibleName(), "Chart, Hours per Charge")
        self.state(entry(), entry(key="11111111", name="MX Master 3S", reading=hidpp.BatteryReading(18, 0)))
        window.pick("02bc524c")
        self.assertEqual(window.sidebar.accessibleName(), "Mice, PRO X3 SUPERSTRIKE, 62%")
        window.pick("11111111")
        self.assertEqual(window.sidebar.accessibleName(), "Mice, MX Master 3S, 18%")
        window.popup.setSeconds(30)
        QTest.mouseClick(window.popup, Qt.MouseButton.LeftButton)
        self.assertEqual(window.choiceMenu.accessibleDescription(), "Every 30 seconds")
        QTest.keyClick(window.choiceMenu, Qt.Key.Key_Down)
        self.assertEqual(window.choiceMenu.accessibleDescription(), "Every minute")

    def testAnOldServiceSaysToRestartForTheRange(self):
        self.watcher.levelAnswers[("02bc524c", "month")] = (None, serviceState.UNKNOWN_METHOD)
        window = self.opened(entry())
        window.pickRange("month")
        self.assertEqual(window.levelChart.emptyText(), historyWindow.RANGE_RESTART_TEXT)

    def testARefusedRangeIsAskedAgainSoon(self):
        self.watcher.levelAnswers[("02bc524c", "month")] = (None, serviceState.READ_ALL_LIMITED)
        window = self.opened(entry())
        window.pickRange("month")
        self.assertTrue(window.levelRetryTimer.isActive())
        self.assertEqual(window.levelChart.emptyText(), historyWindow.LOADING_TEXT)
        del self.watcher.levelAnswers[("02bc524c", "month")]
        window.levelRetryTimer.timeout.emit()
        self.assertEqual(window.levelChart.slots, levelsReply("02bc524c", "month")["slots"])

    def testTheWindowOpensOnTheSavedRange(self):
        window = historyWindow.HistoryWindow(self.mouseList, self.watcher, self.upower, self.folder, None, tray.mouseLine, tray.iconStateFor, levelRange="month")
        try:
            self.state(entry())
            window.open()
            self.assertEqual((window.rangeControl.index, self.watcher.levelAsks), (historyWindow.RANGE_NAMES.index("month"), [("02bc524c", "month")]))
        finally:
            window.close()
            sip.delete(window)

    def testASavedRangeThatIsntOfferedAnyMoreOpensOnTheWeek(self):
        window = historyWindow.HistoryWindow(self.mouseList, self.watcher, self.upower, self.folder, None, tray.mouseLine, tray.iconStateFor, levelRange="year")
        try:
            self.state(entry())
            window.open()
            self.assertEqual((window.levelRange, window.rangeControl.index), ("week", historyWindow.RANGE_NAMES.index("week")))
        finally:
            window.close()
            sip.delete(window)

    def testTheSettingButtonSendsTheChoiceAndShowsItShort(self):
        window = self.opened(entry())
        picked = []
        window.sleepCheckChanged.connect(picked.append)
        window.popup.pick(30)
        self.assertEqual((picked, window.popup.text()), ([30], "30 s"))

    def openMenu(self, seconds=0):
        window = self.opened(entry())
        window.popup.setSeconds(seconds)
        QTest.mouseClick(window.popup, Qt.MouseButton.LeftButton)
        return window, window.choiceMenu

    def rowCenter(self, menu, index):
        return menu.rowRect(index).center().toPoint()

    def testTheSleepMenuOpensOverItsButtonWithOneChoiceMarked(self):
        window, menu = self.openMenu(300)
        self.assertTrue(menu.isVisibleTo(window))
        self.assertEqual(menu.marked, 3)
        # the marked row sits over the button, the way a macOS pop up button opens, wherever the window has room for the rows around it
        button = window.popup.mapTo(window, window.popup.rect().center())
        self.assertTrue(menu.rowRect(3).contains(QPointF(menu.rowRect(3).center().x(), button.y())))
        self.assertTrue(QRectF(window.rect()).contains(menu.panel))

    def buttonCenter(self, window):
        return window.popup.mapTo(window, window.popup.rect().center())

    def testADoubleClickOnTheSleepButtonPicksNothing(self):
        window = self.opened(entry())
        QTest.qWaitForWindowExposed(window)
        picked = []
        window.sleepCheckChanged.connect(picked.append)
        for seconds in (0, 30):
            window.choiceMenu.hide()
            window.popup.setSeconds(seconds)
            # sent through the window, so the press opens the menu and the double click lands on whatever then covers the button
            QTest.mouseDClick(window.windowHandle(), Qt.MouseButton.LeftButton, pos=self.buttonCenter(window))
            self.assertEqual((picked, window.choiceMenu.isVisibleTo(window)), ([], True), seconds)

    def testASecondClickOnTheSleepButtonClosesTheMenuWithoutAPick(self):
        for seconds in (0, 30):
            window, menu = self.openMenu(seconds)
            picked = []
            window.sleepCheckChanged.connect(picked.append)
            QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=menu.mapFrom(window, self.buttonCenter(window)))
            menu.animation.setCurrentTime(menu.animation.duration())
            self.assertEqual((picked, menu.isVisibleTo(window)), ([], False), seconds)
            window.sleepCheckChanged.disconnect(picked.append)

    def testTheThreeSleepCheckTablesListTheSameChoices(self):
        self.assertEqual(tuple(seconds for seconds, name in historyWindow.SLEEP_CHOICES), settings.SLEEP_CHECK_CHOICES)
        self.assertEqual(tuple(historyWindow.SLEEP_SHORT), settings.SLEEP_CHECK_CHOICES)

    def testOnlyTheMarkedChoiceEverSitsUnderTheButton(self):
        for seconds, name in historyWindow.SLEEP_CHOICES:
            window, menu = self.openMenu(seconds)
            button = QRectF(QPointF(window.popup.mapTo(window, QPoint(0, 0))), QSizeF(window.popup.size()))
            x = button.center().x()
            for y in (button.top() + 0.5, button.center().y(), button.bottom() - 0.5):
                under = menu.rowAt(QPointF(menu.mapFrom(window, QPointF(x, y).toPoint())))
                self.assertIn(under, (None, menu.marked), (name, y))
            for index in range(len(menu.choices)):
                if (index != menu.marked):
                    self.assertFalse(menu.rowRect(index).intersects(button), (name, index))
            self.assertTrue(QRectF(menu.rect()).contains(menu.panel), name)
            QTest.keyClick(menu, Qt.Key.Key_Escape)

    def testOtherMouseButtonsPickNothingAndCloseFromOutside(self):
        window, menu = self.openMenu()
        picked = []
        window.sleepCheckChanged.connect(picked.append)
        for button in (Qt.MouseButton.RightButton, Qt.MouseButton.MiddleButton):
            QTest.mouseClick(menu, button, pos=self.rowCenter(menu, 3))
            self.assertEqual((picked, menu.isVisibleTo(window), menu.pressed), ([], True, False))
            QTest.mouseClick(menu, button, pos=QPoint(4, 4))
            menu.animation.setCurrentTime(menu.animation.duration())
            self.assertEqual((picked, menu.isVisibleTo(window), menu.pressed), ([], False, False))
            QTest.mouseClick(window.popup, Qt.MouseButton.LeftButton)
            self.assertTrue(menu.isVisibleTo(window))
        # a right release after a left press inside the menu picks nothing either
        QTest.mousePress(menu, Qt.MouseButton.LeftButton, pos=self.rowCenter(menu, 3))
        QTest.mouseRelease(menu, Qt.MouseButton.RightButton, pos=self.rowCenter(menu, 3))
        self.assertEqual((picked, menu.isVisibleTo(window)), ([], True))
        menu.hide()
        QTest.mouseClick(window.popup, Qt.MouseButton.RightButton)
        self.assertFalse(menu.isVisibleTo(window))

    def testOtherMouseButtonsDontMoveTheSegmentsOrPickAMouse(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        for control in (window.segments, window.rangeControl):
            before = control.index
            QTest.mouseClick(control, Qt.MouseButton.RightButton, pos=QPoint(control.width() - 6, control.height() // 2))
            self.assertEqual(control.index, before)
        self.assertEqual(window.selected, "02bc524c")
        QTest.mouseClick(window.sidebar, Qt.MouseButton.RightButton, pos=window.sidebar.rowRect(1).center().toPoint())
        self.assertEqual(window.selected, "02bc524c")
        QTest.mouseClick(window.sidebar, Qt.MouseButton.LeftButton, pos=window.sidebar.rowRect(1).center().toPoint())
        self.assertEqual(window.selected, "11111111")

    def testClickingAChoicePicksOnlyThatOne(self):
        window, menu = self.openMenu()
        picked = []
        window.sleepCheckChanged.connect(picked.append)
        QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=self.rowCenter(menu, 3))
        menu.animation.setCurrentTime(menu.animation.duration())
        self.assertEqual((picked, window.popup.text(), menu.isVisibleTo(window)), ([300], "5 min", False))

    def testTheKeysMoveAndPick(self):
        window, menu = self.openMenu(30)
        picked = []
        window.sleepCheckChanged.connect(picked.append)
        QTest.keyClick(menu, Qt.Key.Key_Down)
        QTest.keyClick(menu, Qt.Key.Key_Return)
        self.assertEqual(picked, [60])

    def testTheSidebarsStatusLineUsesTheThemesTextColors(self):
        window = self.opened(entry(reading=hidpp.BatteryReading(62, 1)), entry(key="11111111", name="MX Master 3S", reading=hidpp.BatteryReading(12, 0)))
        window.theme = glass.LIGHT
        charging, low = (next(mouse for mouse in self.mouseList.mice if mouse.key == key) for key in ("02bc524c", "11111111"))
        self.assertEqual((window.secondColor(charging), window.secondColor(low)), (glass.LIGHT.greenText, glass.LIGHT.redText))
        low.reading = hidpp.BatteryReading(None, 0, level="low")
        self.assertEqual(window.secondColor(low), glass.LIGHT.redText)

    def testASmallScreenGetsAWindowThatFitsWithItsSettingInside(self):
        # 1920 by 1080 at 200% leaves 960 by 540, and the title bar takes some of that
        self.room.stop()
        self.room = mock.patch.object(historyWindow.HistoryWindow, "screenRoom", return_value=QSize(960, 500))
        self.room.start()
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        self.assertLessEqual(window.width(), 960)
        self.assertLessEqual(window.height(), 500)
        self.assertLessEqual(window.popup.geometry().translated(window.pane.pos()).bottom(), window.height())
        self.assertLessEqual(window.formRect.bottom(), window.height())
        self.assertLessEqual(window.nameLabel.geometry().right(), window.healthRect.left())

    def smallRoom(self, width, height):
        self.room.stop()
        self.room = mock.patch.object(historyWindow.HistoryWindow, "screenRoom", return_value=QSize(width, height))
        self.room.start()

    def testReopeningOnASmallerScreenShrinksTheWindowToIt(self):
        window = self.opened(entry(), entry(key="second"))
        window.resize(1400, 900)
        window.close()
        self.smallRoom(960, 500)
        window.open()
        self.assertLessEqual((window.width(), window.height()), (960, 500))
        self.assertLessEqual(window.popup.geometry().translated(window.pane.pos()).bottom(), window.height())

    def testAWindowTheUserMadeBiggerKeepsItsSizeWhereThereIsRoom(self):
        window = self.opened(entry(), entry(key="second"))
        window.resize(1400, 900)
        window.close()
        window.open()
        self.assertEqual((window.width(), window.height()), (1400, 900))

    def testAScreenChangeWhileOpenShrinksTheWindow(self):
        window = self.opened(entry(), entry(key="second"))
        window.resize(1400, 900)
        self.smallRoom(960, 500)
        window.windowHandle().screenChanged.emit(window.screen())
        self.assertLessEqual((window.width(), window.height()), (960, 500))

    def testTheSameScreenGettingSmallerShrinksTheWindow(self):
        # a resolution or scale change, or a panel moving, changes the room without changing the screen
        window = self.opened(entry(), entry(key="second"))
        window.resize(1400, 900)
        self.smallRoom(960, 500)
        window.screen().availableGeometryChanged.emit(window.screen().availableGeometry())
        self.assertLessEqual((window.width(), window.height()), (960, 500))

    def testAScreenScaleChangeShrinksTheWindow(self):
        window = self.opened(entry(), entry(key="second"))
        window.resize(1400, 900)
        self.smallRoom(960, 500)
        window.screen().logicalDotsPerInchChanged.emit(192.0)
        self.assertLessEqual((window.width(), window.height()), (960, 500))

    def testAWindowStopsWatchingTheScreenItLeft(self):
        window = self.opened(entry(), entry(key="second"))
        old = window.screen()
        other = mock.Mock()
        window.watchRoom(other)
        window.resize(1400, 900)
        self.smallRoom(960, 500)
        old.availableGeometryChanged.emit(old.availableGeometry())
        self.assertEqual((window.width(), window.height()), (1400, 900))

    def reachable(self, window, widget):
        # the widget's bottom right corner in the window once the pane is scrolled as far as it goes
        window.scrollTo(10 ** 6, 10 ** 6)
        corner = widget.mapTo(window, widget.rect().bottomRight())
        return corner.x() <= window.width() and corner.y() <= window.height()

    def testAWindowOnATinyScreenStaysInsideItAndScrollsToTheSetting(self):
        # 1366 by 768 at 200%, less the panel and the title bar
        self.smallRoom(683, 344)
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        self.assertLessEqual((window.width(), window.height()), (683, 344))
        self.assertLessEqual((window.minimumWidth(), window.minimumHeight()), (683, 344))
        self.assertTrue(self.reachable(window, window.popup))
        self.assertTrue(self.reachable(window, window.rangeControl))

    def testAWindowOnAScaledLaptopScreenStaysInsideIt(self):
        # 1280 by 720 at 150%
        self.smallRoom(853, 493)
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        self.assertLessEqual((window.width(), window.height()), (853, 493))
        self.assertLessEqual((window.minimumWidth(), window.minimumHeight()), (853, 493))
        self.assertTrue(self.reachable(window, window.popup))

    def testAWindowWithOneMouseOnATinyScreenFitsItsWidth(self):
        self.smallRoom(683, 344)
        window = self.opened(entry())
        self.assertLessEqual((window.width(), window.height()), (683, 344))
        self.assertFalse(window.hScroll.isVisibleTo(window))
        self.assertTrue(window.vScroll.isVisibleTo(window))
        self.assertTrue(self.reachable(window, window.popup))

    def testNothingScrollsWhereTheWindowHasRoom(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        window.scrollTo(50, 50)
        self.assertEqual((window.scrollX, window.scrollY), (0, 0))
        self.assertFalse(window.vScroll.isVisibleTo(window) or window.hScroll.isVisibleTo(window))
        self.assertEqual(window.content.pos(), QPoint(0, 0))

    def testTheWheelScrollsATightWindow(self):
        self.smallRoom(683, 344)
        window = self.opened(entry())
        point = QPointF(300, 100)
        event = QWheelEvent(point, window.mapToGlobal(point), QPoint(0, 0), QPoint(0, -120), Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
        QApplication.sendEvent(window, event)
        self.assertGreater(window.scrollY, 0)
        before = window.scrollY
        event = QWheelEvent(point, window.mapToGlobal(point), QPoint(0, 0), QPoint(0, 120), Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
        QApplication.sendEvent(window, event)
        self.assertLess(window.scrollY, before)

    def testFocusingTheSettingScrollsItIntoView(self):
        self.smallRoom(683, 344)
        window = self.opened(entry())
        window.activateWindow()
        QTest.qWaitForWindowActive(window)
        window.scrollTo(0, 0)
        window.popup.setFocus(Qt.FocusReason.TabFocusReason)
        corner = window.popup.mapTo(window, window.popup.rect().bottomRight())
        self.assertLessEqual(corner.y(), window.height())

    def testGrowingTheScreenBackPutsTheScrollBack(self):
        self.smallRoom(683, 344)
        window = self.opened(entry())
        window.scrollTo(0, 10 ** 6)
        self.assertGreater(window.scrollY, 0)
        self.smallRoom(1920, 1040)
        window.resize(window.width(), 900)
        self.assertEqual((window.scrollX, window.scrollY), (0, 0))

    def testAMaximizedWindowIsLeftToTheCompositor(self):
        window = self.opened(entry(), entry(key="second"))
        window.resize(1400, 900)
        self.smallRoom(960, 500)
        with mock.patch.object(window, "isMaximized", return_value=True):
            window.layoutParts()
        self.assertEqual((window.width(), window.height()), (1400, 900))

    def testRemovingTheSecondMouseLeavesAMaximizedWindowMaximized(self):
        window = self.opened(entry(), entry(key="second"))
        window.showMaximized()
        QApplication.processEvents()
        self.assertTrue(window.isMaximized())
        size = window.size()
        self.state(entry())
        QApplication.processEvents()
        self.assertTrue(window.isMaximized())
        self.assertEqual(window.size(), size)

    def testRemovingTheSecondMouseLeavesAFullScreenWindowFullScreen(self):
        window = self.opened(entry(), entry(key="second"))
        window.showFullScreen()
        QApplication.processEvents()
        self.assertTrue(window.isFullScreen())
        size = window.size()
        self.state(entry())
        QApplication.processEvents()
        self.assertTrue(window.isFullScreen())
        self.assertEqual(window.size(), size)

    def testRemovingTheSecondMouseStillShrinksANormalWindow(self):
        window = self.opened(entry(), entry(key="second"))
        before = window.width()
        self.state(entry())
        self.assertEqual(window.width(), before - historyWindow.SIDEBAR_WIDTH)

    def testTheMouseIconDrawsAgainOnAScreenWithAnotherScale(self):
        window = self.opened(entry())
        window.mouseIcon.grab()
        with mock.patch.object(window.mouseIcon, "devicePixelRatioF", return_value=2.0):
            window.mouseIcon.grab()
        self.assertEqual(window.mouseIcon.image.devicePixelRatio(), 2.0)

    def testTheSidebarCapsuleFillsToTheEstimate(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        mouse = next(each for each in self.mouseList.mice if each.key == "11111111")
        fills = []
        for reading in (hidpp.BatteryReading(None, 0, level="low"), hidpp.BatteryReading(None, 0, millivolts=3700)):
            mouse.reading = reading
            fills.append(window.capsuleFill(mouse))
        self.assertEqual(fills, [0.10, 0.15])

    def testTabReachesEachCustomControl(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        for control in (window.segments, window.rangeControl, window.popup, window.sidebar):
            self.assertTrue(control.focusPolicy() & Qt.FocusPolicy.TabFocus, type(control).__name__)

    def testTheArrowKeysMoveTheChartAndTheRange(self):
        window = self.opened(entry())
        QTest.keyClick(window.segments, Qt.Key.Key_Right)
        self.assertEqual(window.segments.index, 1)
        QTest.keyClick(window.segments, Qt.Key.Key_Left)
        QTest.keyClick(window.segments, Qt.Key.Key_Left)
        self.assertEqual(window.segments.index, 0)
        QTest.keyClick(window.rangeControl, Qt.Key.Key_Right)
        self.assertEqual(window.levelRange, "month")
        QTest.keyClick(window.rangeControl, Qt.Key.Key_End)
        self.assertEqual(window.levelRange, "month")
        QTest.keyClick(window.rangeControl, Qt.Key.Key_Home)
        self.assertEqual(window.levelRange, "day")

    def testTheKeysOpenTheSleepMenuAndClosingItGivesFocusBack(self):
        window = self.opened(entry())
        for key in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Down):
            window.popup.setFocus()
            QTest.keyClick(window.popup, key)
            self.assertTrue(window.choiceMenu.isVisibleTo(window), key)
            QTest.keyClick(window.choiceMenu, Qt.Key.Key_Escape)
            window.choiceMenu.animation.setCurrentTime(window.choiceMenu.animation.duration())
            self.assertFalse(window.choiceMenu.isVisibleTo(window))
            self.assertIs(window.focusWidget(), window.popup)
        window.popup.setFocus()
        QTest.keyClick(window.popup, Qt.Key.Key_Space)
        QTest.keyClick(window.choiceMenu, Qt.Key.Key_Down)
        QTest.keyClick(window.choiceMenu, Qt.Key.Key_Return)
        window.choiceMenu.animation.setCurrentTime(window.choiceMenu.animation.duration())
        self.assertEqual((window.popup.seconds, window.focusWidget()), (30, window.popup))

    def testUpAndDownPickTheNextMouse(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        QTest.keyClick(window.sidebar, Qt.Key.Key_Down)
        self.assertEqual(window.selected, "11111111")
        QTest.keyClick(window.sidebar, Qt.Key.Key_Down)
        self.assertEqual(window.selected, "11111111")
        QTest.keyClick(window.sidebar, Qt.Key.Key_Up)
        self.assertEqual(window.selected, "02bc524c")

    def testAFocusedControlDrawsAFocusRingOnlyWhenTheKeysPutItThere(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        for control in (window.segments, window.rangeControl, window.popup, window.sidebar):
            plain = control.grab().toImage()
            with mock.patch.object(control, "hasFocus", return_value=True):
                # the window gives its first control focus when it's activated, which is no reason to draw a ring
                QApplication.sendEvent(control, QFocusEvent(QEvent.Type.FocusIn, Qt.FocusReason.ActiveWindowFocusReason))
                activated = control.grab().toImage()
                QApplication.sendEvent(control, QFocusEvent(QEvent.Type.FocusIn, Qt.FocusReason.TabFocusReason))
                ringed = control.grab().toImage()
            self.assertEqual(plain, activated, type(control).__name__)
            self.assertNotEqual(plain, ringed, type(control).__name__)

    def testAMenuPickedWithTheMouseGivesFocusBackWithoutARing(self):
        window = self.opened(entry())
        window.popup.setFocus(Qt.FocusReason.MouseFocusReason)
        QTest.mouseClick(window.popup, Qt.MouseButton.LeftButton)
        menu = window.choiceMenu
        QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=self.rowCenter(menu, 1))
        menu.animation.setCurrentTime(menu.animation.duration())
        self.assertFalse(menu.isVisibleTo(window))
        self.assertFalse(window.popup.keyFocus)

    def testEscapeAndAClickOutsideCloseItWithoutAPick(self):
        window, menu = self.openMenu()
        picked = []
        window.sleepCheckChanged.connect(picked.append)
        QTest.keyClick(menu, Qt.Key.Key_Escape)
        menu.animation.setCurrentTime(menu.animation.duration())
        self.assertFalse(menu.isVisibleTo(window))
        QTest.mouseClick(window.popup, Qt.MouseButton.LeftButton)
        QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=QPoint(4, 4))
        menu.animation.setCurrentTime(menu.animation.duration())
        self.assertEqual((menu.isVisibleTo(window), picked), (False, []))

    def testTheSleepMenuGrowsInWhenMotionIsOn(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        window.popup.setSeconds(0)
        QTest.mouseClick(window.popup, Qt.MouseButton.LeftButton)
        menu = window.choiceMenu
        self.assertTrue(menu.isVisibleTo(window))
        self.assertLess(menu.progress, 1.0)
        self.assertEqual(menu.animation.state(), QAbstractAnimation.State.Running)
        menu.animation.setCurrentTime(menu.animation.duration())
        self.assertEqual(menu.progress, 1.0)

    def testEscapeFadesTheSleepMenuThenHidesItAndReturnsFocus(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        window.popup.setFocus()
        QTest.keyClick(window.popup, Qt.Key.Key_Space)
        menu = window.choiceMenu
        menu.animation.setCurrentTime(menu.animation.duration())
        QTest.keyClick(menu, Qt.Key.Key_Escape)
        self.assertTrue(menu.isVisibleTo(window))
        self.assertTrue(menu.closing)
        self.assertIs(window.focusWidget(), menu)
        menu.animation.setCurrentTime(menu.animation.duration())
        self.assertFalse(menu.isVisibleTo(window))
        self.assertIs(window.focusWidget(), window.popup)

    def testAPickAppliesAtOnceWhileTheSleepMenuFades(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        window.popup.setSeconds(0)
        QTest.mouseClick(window.popup, Qt.MouseButton.LeftButton)
        menu = window.choiceMenu
        menu.animation.setCurrentTime(menu.animation.duration())
        QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=self.rowCenter(menu, 1))
        self.assertEqual(window.popup.seconds, 30)
        self.assertTrue(menu.isVisibleTo(window))
        self.assertTrue(menu.closing)

    def sleepTextDrawn(self, popup):
        drawn = []

        class RecordingPainter(historyWindow.QPainter):
            def drawText(self, *args):
                drawn.append((args[-1], round(self.opacity(), 2), args[0].y() if isinstance(args[0], QRectF) else None))
                super().drawText(*args)

        with mock.patch.object(historyWindow, "QPainter", RecordingPainter):
            popup.grab()
        return drawn

    def testPickingASleepCheckFadesTheOldValueIntoTheNew(self):
        window = self.opened(entry())
        window.motionFactor = 0.5
        popup = window.popup
        popup.setSeconds(0)
        popup.pick(30)
        self.assertEqual(popup.seconds, 30)
        self.assertEqual(popup.textAnimation.state(), QAbstractAnimation.State.Running)
        self.assertEqual(popup.textAnimation.duration(), historyWindow.TEXT_FADE_MS // 2)
        popup.textAnimation.setCurrentTime(popup.textAnimation.duration() // 2)
        drawn = {text: (opacity, y) for text, opacity, y in self.sleepTextDrawn(popup)}
        self.assertEqual(set(drawn), {"Off", "30 s"})
        self.assertAlmostEqual(drawn["Off"][0], 0.5, delta=0.02)
        self.assertAlmostEqual(drawn["30 s"][0], 0.5, delta=0.02)
        # the old value leaves upward while the new one comes in from below
        self.assertLess(drawn["Off"][1], drawn["30 s"][1])
        popup.textAnimation.setCurrentTime(popup.textAnimation.duration())
        self.assertEqual([text for text, opacity, y in self.sleepTextDrawn(popup)], ["30 s"])

    def testASleepCheckSetWithoutAPickOrWithMotionOffDoesntFade(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        popup = window.popup
        popup.setSeconds(60)
        self.assertNotEqual(popup.textAnimation.state(), QAbstractAnimation.State.Running)
        popup.pick(60)
        self.assertNotEqual(popup.textAnimation.state(), QAbstractAnimation.State.Running)
        window.motionFactor = 0.0
        popup.pick(300)
        self.assertNotEqual(popup.textAnimation.state(), QAbstractAnimation.State.Running)
        self.assertEqual([text for text, opacity, y in self.sleepTextDrawn(popup)], ["5 min"])

    def testClosingTheWindowFinishesTheSleepTextFade(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        window.popup.setSeconds(0)
        window.popup.pick(30)
        window.close()
        self.assertEqual([text for text, opacity, y in self.sleepTextDrawn(window.popup)], ["30 s"])

    def testAClosingSleepMenuTakesNoInputAndTheButtonOpensItAgain(self):
        window = self.opened(entry())
        QTest.qWaitForWindowExposed(window)
        window.motionFactor = 1.0
        window.popup.setSeconds(0)
        QTest.mouseClick(window.popup, Qt.MouseButton.LeftButton)
        menu = window.choiceMenu
        menu.animation.setCurrentTime(menu.animation.duration())
        picked = []
        window.sleepCheckChanged.connect(picked.append)
        QTest.keyClick(menu, Qt.Key.Key_Escape)
        QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=self.rowCenter(menu, 2))
        QTest.keyClick(menu, Qt.Key.Key_Return)
        self.assertEqual((picked, menu.closing), ([], True))
        menu.animation.setCurrentTime(menu.animation.duration() // 2)
        halfway = menu.progress
        QTest.mouseClick(window.windowHandle(), Qt.MouseButton.LeftButton, pos=self.buttonCenter(window))
        self.assertFalse(menu.closing)
        self.assertEqual(menu.animation.endValue(), 1.0)
        self.assertEqual(menu.animation.state(), QAbstractAnimation.State.Running)
        self.assertGreater(menu.progress, 0.0)
        self.assertLessEqual(menu.progress, halfway)
        self.assertEqual(picked, [])
        menu.animation.setCurrentTime(menu.animation.duration())
        self.assertTrue(menu.isVisibleTo(window))
        self.assertEqual(menu.progress, 1.0)

    def testTurningMotionOffWhileTheSleepMenuClosesHidesIt(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        QTest.mouseClick(window.popup, Qt.MouseButton.LeftButton)
        menu = window.choiceMenu
        menu.animation.setCurrentTime(menu.animation.duration())
        QTest.keyClick(menu, Qt.Key.Key_Escape)
        self.assertTrue(menu.closing)
        window.setPortal("reduced-motion", 1)
        self.assertEqual(menu.animation.state(), QAbstractAnimation.State.Stopped)
        self.assertFalse(menu.isVisibleTo(window))
        self.assertFalse(menu.closing)

    def testTheSleepMenuIsInstantWhenMotionIsOff(self):
        window = self.opened(entry())
        window.motionFactor = 0.0
        window.popup.setSeconds(0)
        QTest.mouseClick(window.popup, Qt.MouseButton.LeftButton)
        menu = window.choiceMenu
        self.assertEqual((menu.isVisibleTo(window), menu.progress), (True, 1.0))
        QTest.keyClick(menu, Qt.Key.Key_Escape)
        self.assertFalse(menu.isVisibleTo(window))

    def testADoubleClickOnARowThroughTheWindowPicksItOnceAndTouchesNothingUnder(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        QTest.qWaitForWindowExposed(window)
        window.motionFactor = 1.0
        window.popup.setSeconds(0)
        QTest.mouseClick(window.popup, Qt.MouseButton.LeftButton)
        menu = window.choiceMenu
        menu.animation.setCurrentTime(menu.animation.duration())
        picked = []
        window.sleepCheckChanged.connect(picked.append)
        before = (window.segments.index, window.levelRange, window.selected)
        QTest.mouseDClick(window.windowHandle(), Qt.MouseButton.LeftButton, pos=self.rowCenter(menu, 2))
        self.assertEqual(picked, [historyWindow.SLEEP_CHOICES[2][0]])
        self.assertEqual((window.segments.index, window.levelRange, window.selected), before)
        self.assertTrue(menu.closing)

    def testReopeningMidCloseKeepsWhereFocusGoesBack(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        window.popup.setFocus(Qt.FocusReason.TabFocusReason)
        window.popup.keyFocus = True
        QTest.keyClick(window.popup, Qt.Key.Key_Space)
        menu = window.choiceMenu
        menu.animation.setCurrentTime(menu.animation.duration())
        QTest.keyClick(menu, Qt.Key.Key_Escape)
        window.popup.openMenu()
        QTest.keyClick(menu, Qt.Key.Key_Escape)
        menu.animation.setCurrentTime(menu.animation.duration())
        self.assertFalse(menu.isVisibleTo(window))
        self.assertIs(window.focusWidget(), window.popup)
        self.assertEqual(menu.returnReason, Qt.FocusReason.TabFocusReason)

    def testMinimizingMidCloseStillHidesTheSleepMenu(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        QTest.mouseClick(window.popup, Qt.MouseButton.LeftButton)
        menu = window.choiceMenu
        menu.animation.setCurrentTime(menu.animation.duration())
        QTest.keyClick(menu, Qt.Key.Key_Escape)
        window.showMinimized()
        QApplication.processEvents()
        window.showNormal()
        QApplication.processEvents()
        self.assertTrue(menu.closing)
        menu.animation.setCurrentTime(menu.animation.duration())
        self.assertFalse(menu.isVisibleTo(window))

    def testAFadingSleepMenuIsDrawnThroughOneLayer(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        QTest.mouseClick(window.popup, Qt.MouseButton.LeftButton)
        menu = window.choiceMenu
        menu.animation.setCurrentTime(menu.animation.duration())
        with mock.patch.object(menu, "paintLayer", wraps=menu.paintLayer) as layer:
            menu.grab()
            self.assertEqual(layer.call_count, 0)
            menu.progress = 0.5
            menu.grab()
            self.assertEqual(layer.call_count, 1)

    def menuBounds(self, menu):
        # the panel and its shadow, which spreads past the panel and drops below it
        grow = max(spread for spread, alpha in glass.SHADOWS) + glass.SHADOW_DROP
        return menu.panel.adjusted(-grow, -grow, grow, grow)

    def testAFadingSleepMenuPaintsOnlyAroundItsPanel(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        QTest.mouseClick(window.popup, Qt.MouseButton.LeftButton)
        menu = window.choiceMenu
        bounds = self.menuBounds(menu)
        ratio = menu.devicePixelRatioF()
        layer = menu.paintLayer()
        self.assertLessEqual(layer.width(), (bounds.width() + 2) * ratio)
        self.assertLessEqual(layer.height(), (bounds.height() + 2) * ratio)
        updated = []
        with mock.patch.object(menu, "update", side_effect=lambda *args: updated.append(args)):
            menu.onProgress(0.5)
        self.assertEqual(len(updated), 1)
        self.assertEqual(len(updated[0]), 1)
        rect = QRectF(updated[0][0])
        # the layer starts a bit smaller, scaled towards the button's center, so the repaint covers that too
        start = historyWindow.MENU_START_SCALE
        small = QRectF(menu.origin.x() + (bounds.x() - menu.origin.x()) * start, menu.origin.y() + (bounds.y() - menu.origin.y()) * start, bounds.width() * start, bounds.height() * start)
        self.assertTrue(rect.contains(bounds.united(small)))
        self.assertTrue(bounds.united(small).adjusted(-1, -1, 1, 1).contains(rect))

    def testTheSleepMenuNeedsAWayToReopen(self):
        # a press on the button while the menu fades calls it, so a menu opened without one would raise there
        window = self.opened(entry())
        anchor = QRectF(QPointF(window.popup.mapTo(window, QPoint(0, 0))), QSizeF(window.popup.size()))
        with self.assertRaises(TypeError):
            window.choiceMenu.open(historyWindow.SLEEP_CHOICES, 0, anchor, window.popup.pick)

    def testAFadingSleepMenuDrawsItsLayerSmoothly(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        QTest.mouseClick(window.popup, Qt.MouseButton.LeftButton)
        menu = window.choiceMenu
        hints = []

        class RecordingPainter(historyWindow.QPainter):
            def setRenderHint(self, hint, on=True):
                hints.append(hint)
                super().setRenderHint(hint, on)

        with mock.patch.object(historyWindow, "QPainter", RecordingPainter):
            menu.progress = 0.5
            menu.grab()
        self.assertIn(historyWindow.QPainter.RenderHint.SmoothPixmapTransform, hints)

    def testTheSleepMenuNeverPaintsAFullFrameWhenItStartsToMove(self):
        window = self.opened(entry())
        window.motionFactor = 1.0
        QTest.mouseClick(window.popup, Qt.MouseButton.LeftButton)
        menu = window.choiceMenu
        menu.animation.setCurrentTime(menu.animation.duration())
        QTest.keyClick(menu, Qt.Key.Key_Escape)
        menu.animation.setCurrentTime(menu.animation.duration())
        self.assertFalse(menu.isVisibleTo(window))
        self.assertEqual(menu.progress, 1.0)
        QTest.keyClick(window.popup, Qt.Key.Key_Space)
        self.assertLess(menu.progress, 1.0)

    def testTheMenuIsMadeOnceAndClosesWithTheWindow(self):
        window, menu = self.openMenu()
        for count in range(4):
            QTest.keyClick(menu, Qt.Key.Key_Escape)
            QTest.mouseClick(window.popup, Qt.MouseButton.LeftButton)
        self.assertEqual((window.findChildren(QMenu), window.findChildren(historyWindow.ChoiceMenu)), ([], [menu]))
        window.close()
        self.assertFalse(menu.isVisibleTo(window))

    def testTheHealthBoxGrowsTheWindowUpTo640(self):
        window = self.opened(entry())
        summary = reply("02bc524c")
        summary["lastError"] = NOW
        summary["lastCharge"] = {"kind": 1, "startAt": NOW, "endAt": NOW, "startPercent": 20, "endPercent": 80, "power": 1, "readingCount": 10, "slowCount": 9, "errorCount": 1, "inferred": 0}
        summary["drain"]["buckets"] = [{"bucket": top, "sessions": 42, "first": 30.0, "last": [24.0, 24.0, 24.0]} for top in (80, 70, 60)] + [{"bucket": top, "sessions": 0, "first": None, "last": None} for top in (50, 40, 30)]
        window.replies["02bc524c"] = historyWindow.Reply(summary, 1, time.monotonic())
        window.refresh()
        self.assertEqual(len(window.health.lines), 2)
        self.assertGreater(window.height(), historyWindow.BASE_HEIGHT)
        self.assertLessEqual(window.height(), historyWindow.MAX_HEIGHT)


class FrostTests(unittest.TestCase):
    def testTheFrostIsMadeAgainOnlyOnAResizeOrAGlowChange(self):
        folder = tempfile.mkdtemp()
        mouseList = mice.MouseList()
        mouseList.applyService(ServiceState(False, False, ("/dev/hidraw4",), (), (entry(),)))
        window = historyWindow.HistoryWindow(mouseList, FakeWatcher(), None, folder, None, tray.mouseLine, tray.iconStateFor)
        try:
            with mock.patch.object(glass, "paintBackdrop", wraps=glass.paintBackdrop) as painted:
                window.open()
                window.grab()
                window.grab()
                self.assertEqual(painted.call_count, 1)
                window.resize(window.width() + 40, window.height())
                window.grab()
                self.assertEqual(painted.call_count, 2)
                window.motionFactor = 0.0
                mouseList.applyService(ServiceState(False, False, ("/dev/hidraw4",), (), (entry(reading=hidpp.BatteryReading(15, 0)),)))
                window.grab()
                self.assertEqual(painted.call_count, 3)
        finally:
            window.close()
            sip.delete(window)
            sip.delete(mouseList)
            shutil.rmtree(folder)



class DesktopBlurTests(unittest.TestCase):
    def testOutsideKdeTheBlurIsntAskedFor(self):
        with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "GNOME"}):
            self.assertFalse(historyWindow.enableDesktopBlur(QWidget()))

    def testAMissingLibraryLeavesThePaintedBackdrop(self):
        with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "KDE"}), mock.patch.object(historyWindow.ctypes, "CDLL", side_effect=OSError("missing")):
            self.assertFalse(historyWindow.enableDesktopBlur(QWidget()))
    def testABlurKWinWontDrawIsntCountedAsAvailable(self):
        library = mock.Mock()
        getattr(library, historyWindow.AVAILABLE_SYMBOL).return_value = False
        with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "KDE"}), mock.patch.object(historyWindow.ctypes, "CDLL", return_value=library):
            self.assertFalse(historyWindow.desktopBlurAvailable())
        getattr(library, historyWindow.AVAILABLE_SYMBOL).assert_called_once_with(historyWindow.BLUR_BEHIND)

    def testOutsideKdeTheBlurIsntAvailable(self):
        with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "GNOME"}):
            self.assertFalse(historyWindow.desktopBlurAvailable())


class WindowBlurTests(WindowCase):
    def openWithBlur(self, answers):
        library = mock.Mock()
        getattr(library, historyWindow.AVAILABLE_SYMBOL).side_effect = answers
        intervals = []
        with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "KDE"}), mock.patch.object(historyWindow.ctypes, "CDLL", return_value=library):
            window = self.opened(entry())
            self.assertFalse(window.blurred)
            while (window.blurTimer.isActive()):
                intervals.append(window.blurTimer.interval())
                window.blurTimer.stop()
                window.blurTimer.timeout.emit()
        self.assertEqual(getattr(library, historyWindow.BLUR_SYMBOL).call_count, 1)
        return window, intervals

    def testTheBlurIsCheckedAgainOnceKWinHasAnswered(self):
        # KWin's blur manager is only bound after the event loop has run, so the check made as the window shows reads False
        window, intervals = self.openWithBlur([False, True])
        self.assertTrue(window.blurred)
        self.assertTrue(window.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground))
        self.assertEqual(intervals, [historyWindow.BLUR_CHECK_MS[0]])

    def testTheBlurIsCheckedSoonAndOnceMoreLater(self):
        # KWin answered within 20 ms on the machine it was measured on, so the first check comes soon and a slower one still gets a second
        window, intervals = self.openWithBlur([False, False, True])
        self.assertTrue(window.blurred)
        self.assertEqual(intervals, list(historyWindow.BLUR_CHECK_MS))
        self.assertLessEqual(historyWindow.BLUR_CHECK_MS[0], 30)

    def testABlurThatNeverComesKeepsTheBackdropOpaque(self):
        window, intervals = self.openWithBlur([False, False, False])
        self.assertFalse(window.blurred)


class TitleStripTests(WindowCase):
    def stripPoint(self, window):
        # empty space in the title strip, left of the buttons
        return QPoint(window.titleButtons[0].x() - 60, historyWindow.TITLE_HEIGHT // 2)

    def testTheWindowAsksForNoFrame(self):
        self.assertTrue(self.window.windowFlags() & Qt.WindowType.FramelessWindowHint)
        self.assertEqual(self.window.windowTitle(), "Mouse Battery")

    def testTheButtonsSitInTheTopRightAboveTheContent(self):
        window = self.opened(entry())
        names = [button.accessibleName() for button in window.titleButtons]
        self.assertEqual(names, ["Minimize", "Maximize", "Close"])
        close = window.titleButtons[2].geometry()
        self.assertEqual(close.right() + 1, window.width() - historyWindow.TITLE_BUTTON_RIGHT)
        self.assertEqual(close.top(), historyWindow.TITLE_BUTTON_Y)
        for button in window.titleButtons:
            self.assertLessEqual(button.geometry().bottom(), window.healthRect.top())
        self.assertEqual(window.healthRect.top(), historyWindow.TOP_MARGIN)

    def testTheMaximizeButtonTogglesAndRenamesItself(self):
        window = self.opened(entry())
        button = window.titleButtons[1]
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        self.assertTrue(window.isMaximized())
        self.assertEqual(button.accessibleName(), "Restore")
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        self.assertFalse(window.isMaximized())
        self.assertEqual(button.accessibleName(), "Maximize")

    def testAPressThatLeavesTheButtonDoesNothing(self):
        window = self.opened(entry())
        button = window.titleButtons[2]
        QTest.mousePress(button, Qt.MouseButton.LeftButton)
        QTest.mouseRelease(button, Qt.MouseButton.LeftButton, pos=QPoint(button.width() + 10, 4))
        self.assertTrue(window.isVisible())

    def testTheCloseButtonClosesAndTheKeysPressIt(self):
        window = self.opened(entry())
        QTest.mouseClick(window.titleButtons[2], Qt.MouseButton.LeftButton)
        self.assertFalse(window.isVisible())
        window.open()
        QTest.keyClick(window.titleButtons[2], Qt.Key.Key_Space)
        self.assertFalse(window.isVisible())

    def testTheCloseButtonIsntLitWhenTheWindowComesBack(self):
        window = self.opened(entry())
        QTest.qWaitForWindowExposed(window)
        button = window.titleButtons[2]
        center = button.mapTo(window, button.rect().center())
        QTest.mouseMove(window.windowHandle(), QPoint(4, 4))
        QTest.mouseMove(window.windowHandle(), center)
        self.assertTrue(button.hovered)
        QTest.mouseClick(window.windowHandle(), Qt.MouseButton.LeftButton, pos=center)
        self.assertFalse(window.isVisible())
        window.open()
        self.assertFalse(button.hovered)
        self.assertFalse(button.pressed)

    def testADoubleClickOnEmptySpaceMaximizes(self):
        window = self.opened(entry())
        QTest.qWaitForWindowExposed(window)
        QTest.mouseDClick(window.windowHandle(), Qt.MouseButton.LeftButton, pos=self.stripPoint(window))
        self.assertTrue(window.isMaximized())

    def testADoubleClickOnTheChartLeavesTheWindowAlone(self):
        window = self.opened(entry())
        QTest.qWaitForWindowExposed(window)
        QTest.mouseDClick(window.windowHandle(), Qt.MouseButton.LeftButton, pos=window.levelChart.mapTo(window, window.levelChart.rect().center()))
        self.assertFalse(window.isMaximized())

    def testADragPastTheDistanceMovesTheWindowAndAClickDoesnt(self):
        window = self.opened(entry())
        QTest.qWaitForWindowExposed(window)
        start = self.stripPoint(window)
        with mock.patch.object(QWindow, "startSystemMove") as move:
            QTest.mousePress(window.windowHandle(), Qt.MouseButton.LeftButton, pos=start)
            QTest.mouseRelease(window.windowHandle(), Qt.MouseButton.LeftButton, pos=start)
            move.assert_not_called()
            QTest.mousePress(window.windowHandle(), Qt.MouseButton.LeftButton, pos=start)
            QTest.mouseMove(window.windowHandle(), start + QPoint(QApplication.startDragDistance() + 4, 0))
            move.assert_called_once_with()
            QTest.mouseRelease(window.windowHandle(), Qt.MouseButton.LeftButton, pos=start)

    def testThePlaceBetweenTheMiceMovesTheWindow(self):
        window = self.opened(entry(), entry(key="11111111", name="MX Master 3S"))
        QTest.qWaitForWindowExposed(window)
        start = QPoint(historyWindow.SIDEBAR_WIDTH // 2, window.height() - 60)
        with mock.patch.object(QWindow, "startSystemMove") as move:
            QTest.mousePress(window.windowHandle(), Qt.MouseButton.LeftButton, pos=start)
            QTest.mouseMove(window.windowHandle(), start + QPoint(0, -(QApplication.startDragDistance() + 4)))
            QTest.mouseRelease(window.windowHandle(), Qt.MouseButton.LeftButton, pos=start)
        move.assert_called_once_with()
        self.assertEqual(window.selected, "02bc524c")

    def testTheEdgesResizeUnlessTheWindowIsMaximized(self):
        window = self.opened(entry())
        width, height = window.width(), window.height()
        self.assertEqual(window.edgesAt(QPointF(2, 2)), Qt.Edge.LeftEdge | Qt.Edge.TopEdge)
        self.assertEqual(window.edgesAt(QPointF(width - 2, height / 2)), Qt.Edge.RightEdge)
        self.assertEqual(window.edgesAt(QPointF(width / 2, height - 1)), Qt.Edge.BottomEdge)
        self.assertEqual(window.edgesAt(QPointF(width / 2, height / 2)), Qt.Edge(0))
        window.showMaximized()
        self.assertEqual(window.edgesAt(QPointF(2, 2)), Qt.Edge(0))

    def testAPressOnTheEdgeResizesInsteadOfReachingTheWidgets(self):
        window = self.opened(entry())
        QTest.qWaitForWindowExposed(window)
        with mock.patch.object(QWindow, "startSystemResize") as resize, mock.patch.object(QWindow, "startSystemMove") as move:
            QTest.mouseMove(window.windowHandle(), QPoint(window.width() - 2, window.height() - 2))
            self.assertEqual(window.cursor().shape(), Qt.CursorShape.SizeFDiagCursor)
            QTest.mousePress(window.windowHandle(), Qt.MouseButton.LeftButton, pos=QPoint(window.width() - 2, window.height() - 2))
            QTest.mouseRelease(window.windowHandle(), Qt.MouseButton.LeftButton, pos=QPoint(window.width() - 2, window.height() - 2))
        resize.assert_called_once_with(Qt.Edge.RightEdge | Qt.Edge.BottomEdge)
        move.assert_not_called()


class RoundedCornerTests(WindowCase):
    def openedWithBlur(self):
        self.library = mock.Mock()
        getattr(self.library, historyWindow.AVAILABLE_SYMBOL).return_value = True
        self.blur = mock.patch.object(historyWindow.ctypes, "CDLL", return_value=self.library)
        self.desktop = mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "KDE"})
        self.blur.start()
        self.desktop.start()
        self.addCleanup(self.blur.stop)
        self.addCleanup(self.desktop.stop)
        window = self.opened(entry())
        QTest.qWaitForWindowExposed(window)
        return window

    def testTheBlurCoversTheRoundedShapeOnly(self):
        window = self.openedWithBlur()
        self.assertTrue(window.roundedCorners())
        region = window.blurRegion()
        self.assertFalse(region.contains(QPoint(1, 1)))
        self.assertFalse(region.contains(QPoint(window.width() - 2, window.height() - 2)))
        self.assertTrue(region.contains(QPoint(historyWindow.WINDOW_RADIUS, 1)))
        self.assertTrue(region.contains(window.rect().center()))

    def testTheCornersArentPainted(self):
        window = self.openedWithBlur()
        image = window.grab().toImage()
        ratio = image.devicePixelRatio()
        self.assertEqual(image.pixelColor(0, 0).alpha(), 0)
        self.assertEqual(image.pixelColor(image.width() - 1, image.height() - 1).alpha(), 0)
        # the backdrop is painted at three quarters over KWin's blur
        self.assertGreater(image.pixelColor(round(historyWindow.WINDOW_RADIUS * 2 * ratio), round(4 * ratio)).alpha(), 150)

    def testAResizeAsksForANewRegionAndTheSameSizeDoesnt(self):
        window = self.openedWithBlur()
        enable = getattr(self.library, historyWindow.BLUR_SYMBOL)
        count = enable.call_count
        window.resize(window.width(), window.height())
        self.assertEqual(enable.call_count, count)
        window.resize(window.width() + 40, window.height())
        self.assertEqual(enable.call_count, count + 1)

    def testAMaximizedWindowIsSquareAndBlursEverything(self):
        window = self.openedWithBlur()
        window.showMaximized()
        self.assertFalse(window.roundedCorners())
        self.assertTrue(window.blurRegion().isEmpty())

    def testAWindowThatCantShowThroughStaysSquare(self):
        with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "GNOME"}):
            window = self.opened(entry())
        self.assertFalse(window.roundedCorners())


class WindowShadowTests(unittest.TestCase):
    def testOutsideKdeNoShadowIsMade(self):
        with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "GNOME"}):
            self.assertFalse(historyWindow.WindowShadow().show(QWindow(), 1.0))

    def testTheShadowGetsEightTilesAndIsDestroyedOnHide(self):
        library = mock.Mock()
        window = QWindow()
        with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "KDE"}), mock.patch.object(historyWindow.ctypes, "CDLL", return_value=library):
            shadow = historyWindow.WindowShadow()
            self.assertTrue(shadow.show(window, 2.0))
            self.assertTrue(shadow.show(window, 2.0))
            shadow.hide()
        getattr(library, "_ZN13KWindowShadowC1EP7QObject").assert_called_once()
        self.assertEqual(getattr(library, "_ZN17KWindowShadowTileC1Ev").call_count, 8)
        self.assertEqual(getattr(library, "_ZN13KWindowShadow6createEv").call_count, 2)
        getattr(library, "_ZN13KWindowShadow7destroyEv").assert_called_once()
        for side in historyWindow.SHADOW_SIDES:
            name = "set" + side + "Tile"
            getattr(library, "_ZN13KWindowShadow" + str(len(name)) + name + "E14QSharedPointerI17KWindowShadowTileE").assert_called_once()

    def testTheTilesFadeOutwardsFromTheWindow(self):
        images = historyWindow.shadowImages(1.0)
        top = images["Top"]
        self.assertGreater(top.pixelColor(0, historyWindow.SHADOW_SIZE - 1).alpha(), top.pixelColor(0, 0).alpha())
        corner = images["BottomRight"]
        radius = historyWindow.WINDOW_RADIUS
        far = historyWindow.SHADOW_SIZE + radius - 1
        self.assertGreater(corner.pixelColor(radius, radius).alpha(), corner.pixelColor(far, far).alpha())

    def testACornerTileReachesUnderTheCutCornerButNotTheWindow(self):
        radius = historyWindow.WINDOW_RADIUS
        corner = historyWindow.shadowImages(1.0)["BottomRight"]
        self.assertEqual((corner.width(), corner.height()), (historyWindow.SHADOW_SIZE + radius,) * 2)
        # the arc's center is the tile's top left, so a point near it is inside the window and one past the arc is in the cut corner
        self.assertEqual(corner.pixelColor(1, 1).alpha(), 0)
        self.assertGreater(corner.pixelColor(radius - 2, radius - 2).alpha(), 0)

    def testACornerMeetsItsSidesWithoutASeam(self):
        images = historyWindow.shadowImages(1.0)
        radius = historyWindow.WINDOW_RADIUS
        for offset in (2, 10):
            side = images["Bottom"].pixelColor(0, offset).alpha()
            corner = images["BottomRight"].pixelColor(0, radius + offset).alpha()
            self.assertLessEqual(abs(side - corner), 6)


if (__name__ == "__main__"):
    unittest.main()
