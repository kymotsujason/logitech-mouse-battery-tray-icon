import contextlib
import errno
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QEvent
from PyQt6.QtDBus import QDBusConnection, QDBusVariant
from PyQt6.QtGui import QAction, QColor, QPalette, QSessionManager
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMessageBox, QSystemTrayIcon

import autostart
import dbusCalls
import exceptionHooks
import hidpp
import historyWindow
import installWatch
import lowBattery
import mice
import notify
import panelColor
import serviceClient
import settings
import tray
import trayHost
import upower
from icon import IconState
from serviceState import ServiceEntry, ServiceState
from tests.fakes.recordingBus import RecordingBus

app = QApplication.instance() or QApplication([])
NAME = "PRO X3 SUPERSTRIKE"
LAST_READ = 1000000.0
PATH = "/org/freedesktop/UPower/devices/mouse_hidpp_battery_0"
FAKES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fakes")


def makeMouse(reading, asleep=False):
    mouse = mice.Mouse("02bc524c")
    mouse.name = NAME
    mouse.reading = reading
    mouse.asleep = asleep
    mouse.lastRead = LAST_READ
    return mouse


class BrokenStream(io.StringIO):
    # stderr once the journal's end of it has gone away
    def write(self, text):
        raise BrokenPipeError(errno.EPIPE, "Broken pipe")


def waitUntil(condition, timeout=3.0):
    deadline = time.monotonic() + timeout
    while (time.monotonic() < deadline):
        if (condition()):
            return True
        QTest.qWait(10)
    return condition()


class TrayTextTests(unittest.TestCase):
    def testIconStates(self):
        self.assertEqual(tray.iconStateFor(None), IconState(empty=True))
        self.assertEqual(tray.iconStateFor(makeMouse(None)), IconState(empty=True))
        self.assertEqual(tray.iconStateFor(makeMouse(hidpp.BatteryReading(81, 0))), IconState(percent=81))
        self.assertEqual(tray.iconStateFor(makeMouse(hidpp.BatteryReading(50, 2))), IconState(percent=50, charging=True))
        self.assertEqual(tray.iconStateFor(makeMouse(hidpp.BatteryReading(81, 0), asleep=True)), IconState(percent=81, asleep=True))
        self.assertEqual(tray.iconStateFor(makeMouse(hidpp.BatteryReading(None, 0, level="low"))), IconState(percent=10, rough=True))
        self.assertEqual(tray.iconStateFor(makeMouse(hidpp.BatteryReading(None, 0, millivolts=3700))), IconState(percent=15, rough=True))
        self.assertEqual(tray.iconStateFor(makeMouse(hidpp.BatteryReading(None, 0, level="unknown level"))), IconState())

    def testMouseLines(self):
        self.assertEqual(tray.mouseLine(NAME, makeMouse(hidpp.BatteryReading(69, 0))), NAME + ", 69%")
        self.assertEqual(tray.mouseLine(NAME, makeMouse(hidpp.BatteryReading(82, hidpp.CHARGING_CHARGING))), NAME + ", charging, 82%")
        self.assertEqual(tray.mouseLine(NAME, makeMouse(hidpp.BatteryReading(82, hidpp.CHARGING_SLOW))), NAME + ", charging, 82%")
        self.assertEqual(tray.mouseLine(NAME, makeMouse(hidpp.BatteryReading(100, hidpp.CHARGING_FULL))), NAME + ", full, 100%")
        self.assertEqual(tray.mouseLine(NAME, makeMouse(hidpp.BatteryReading(50, hidpp.CHARGING_ERROR))), NAME + ", charging error, 50%")
        self.assertEqual(tray.mouseLine(NAME, makeMouse(hidpp.BatteryReading(50, hidpp.CHARGING_PENDING))), NAME + ", pending charge, 50%")
        self.assertEqual(tray.mouseLine(NAME, makeMouse(hidpp.BatteryReading(50, hidpp.CHARGING_UNKNOWN))), NAME + ", unknown state, 50%")
        self.assertEqual(tray.mouseLine(NAME, makeMouse(hidpp.BatteryReading(None, 0, level="low"))), NAME + ", low")
        self.assertEqual(tray.mouseLine(NAME, makeMouse(None)), NAME + ", no reading yet")

    def testAnAsleepLineWithNoKnownReadingTimeLeavesItOut(self):
        asleep = makeMouse(hidpp.BatteryReading(69, 0), asleep=True)
        asleep.readTimeKnown = False
        self.assertEqual(tray.mouseLine(NAME, asleep), NAME + ", asleep, 69%")

    def testAnAsleepLineDatesAnOlderReading(self):
        local = time.localtime(LAST_READ)
        clock = time.strftime("%H:%M", local)
        day = mice.MONTH_NAMES[local.tm_mon - 1] + " " + str(local.tm_mday)
        asleep = makeMouse(hidpp.BatteryReading(69, 0), asleep=True)
        self.assertEqual(tray.mouseLine(NAME, asleep, now=LAST_READ), NAME + ", asleep, 69% at " + clock)
        self.assertEqual(tray.mouseLine(NAME, asleep, now=LAST_READ + 3 * 86400), NAME + ", asleep, 69% on " + day + " at " + clock)

    def linesFor(self, state):
        mouseList = mice.MouseList()
        mouseList.applyService(state)
        lines = tray.statusLines(mouseList)
        mouseList.stop()
        sip.delete(mouseList)
        return lines

    def testADeniedNodeIsShownNextToAnOpenOne(self):
        self.assertEqual(self.linesFor(ServiceState(False, False, ("/dev/hidraw18",), ("/dev/hidraw30",), ())), ["No mouse answered yet. Move your mouse to wake it.", "Can't read the receiver or cable. Unplug it and plug it back in."])

    def testADeniedNodeIsShownUnderTheMice(self):
        entry = ServiceEntry("02bc524c", False, NAME, "/dev/hidraw18", hidpp.BatteryReading(69, 0), False, LAST_READ, LAST_READ)
        self.assertEqual(self.linesFor(ServiceState(False, False, ("/dev/hidraw18",), ("/dev/hidraw30",), (entry,))), [NAME + ", 69%", "Can't read the receiver or cable. Unplug it and plug it back in."])

    def testALostServiceShowsTheLastReadingAndSaysSo(self):
        local = time.localtime(LAST_READ)
        stamp = " on " + mice.MONTH_NAMES[local.tm_mon - 1] + " " + str(local.tm_mday) + " at " + time.strftime("%H:%M", local)
        listed = ServiceState(False, False, ("/dev/hidraw18",), (), (ServiceEntry("02bc524c", False, NAME, "/dev/hidraw18", hidpp.BatteryReading(69, 0), False, LAST_READ, LAST_READ),))
        mouseList = mice.MouseList()
        mouseList.applyService(listed)
        mouseList.applyService(None)
        self.assertEqual(tray.statusLines(mouseList), [NAME + ", 69%" + stamp, "Can't reach the battery service."])
        mouseList.applyService(listed)
        self.assertEqual(tray.statusLines(mouseList), [NAME + ", 69%"])
        mouseList.stop()
        sip.delete(mouseList)


class ProcessTests(unittest.TestCase):
    def testTheLockLetsOneCopyRun(self):
        with tempfile.TemporaryDirectory() as runtimeDir:
            first = tray.takeLock(runtimeDir)
            self.assertTrue(first[0])
            self.assertEqual(tray.takeLock(runtimeDir), (False, None))
            first[1].close()
            again = tray.takeLock(runtimeDir)
            self.assertTrue(again[0])
            again[1].close()

    def runMain(self, stderr):
        with mock.patch.object(tray, "installExceptionHooks"), mock.patch.object(tray, "raiseNiceness"), mock.patch.object(tray.signal, "signal"), mock.patch.object(tray, "QApplication"), mock.patch.object(tray, "QIcon"), mock.patch.object(tray, "takeLock", return_value=(True, None)), mock.patch.object(tray, "MouseBatteryApp") as mouseApp, mock.patch.object(tray.sys, "stderr", stderr):
            mouseApp.return_value.start.side_effect = lambda: None
            return (tray.main(), mouseApp)

    def testStartingLogsTheVersion(self):
        errors = io.StringIO()
        self.runMain(errors)
        self.assertEqual(errors.getvalue(), "Mouse Battery " + tray.VERSION + " started\n")

    def testAWindowThatFailsToReopenAtStartGoesToTheHookAndTheTrayRuns(self):
        hooked = []
        with mock.patch.object(tray, "installExceptionHooks"), mock.patch.object(tray, "raiseNiceness"), mock.patch.object(tray.signal, "signal"), mock.patch.object(tray, "QApplication"), mock.patch.object(tray, "QIcon"), mock.patch.object(tray, "takeLock", return_value=(True, None)), mock.patch.object(tray, "MouseBatteryApp") as mouseApp, mock.patch.object(tray.sys, "stderr", io.StringIO()), mock.patch.object(sys, "excepthook", lambda *info: hooked.append(info[1])):
            mouseApp.return_value.applyArguments.side_effect = RuntimeError("broken window")
            tray.main()
            # the restart's arguments are applied from the event loop, the way a click's slot runs
            self.assertEqual(mouseApp.return_value.applyArguments.call_count, 0)
            QTest.qWait(20)
        mouseApp.return_value.applyArguments.assert_called_once_with(sys.argv)
        self.assertEqual([str(error) for error in hooked], ["broken window"])

    def testABrokenStderrDoesNotStopStartup(self):
        code, mouseApp = self.runMain(mock.Mock(write=mock.Mock(side_effect=OSError(5, "I/O error"))))
        self.assertTrue(mouseApp.return_value.start.called)

    def testTheLockDoesntTruncateThroughALink(self):
        with tempfile.TemporaryDirectory() as runtimeDir, tempfile.TemporaryDirectory() as other:
            victim = os.path.join(other, "victim")
            with open(victim, "w") as f:
                f.write("keep")
            os.symlink(victim, os.path.join(runtimeDir, tray.LOCK_NAME))
            canRun, handle = tray.takeLock(runtimeDir)
            if (handle is not None):
                handle.close()
            with open(victim) as f:
                self.assertEqual((canRun, f.read()), (True, "keep"))

    def testNoRuntimeFolderMeansNoLockAndSaysSo(self):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            self.assertEqual(tray.takeLock(None), (True, None))
            self.assertEqual(tray.takeLock(""), (True, None))
        self.assertEqual(errors.getvalue(), "Running without the single copy lock, since XDG_RUNTIME_DIR isn't set\n" * 2)

    def testALockThatCantBeOpenedIsPrinted(self):
        errors = io.StringIO()
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stderr(errors):
            self.assertEqual(tray.takeLock(os.path.join(folder, "missing")), (True, None))
        self.assertTrue(errors.getvalue().startswith("Running without the single copy lock, since it couldn't be opened: [Errno 2]"), errors.getvalue())

    def testABrokenStderrStillRunsWithoutTheLock(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(sys, "stderr", BrokenStream()):
            self.assertEqual(tray.takeLock(""), (True, None))
            self.assertEqual(tray.takeLock(os.path.join(folder, "missing")), (True, None))

    def testACopyThatFindsAnotherRunningStillSendsItsNoticeWithABrokenStderr(self):
        with mock.patch.object(tray.signal, "signal"), mock.patch.object(tray, "raiseNiceness"), mock.patch.object(tray, "QApplication"), mock.patch.object(tray, "takeLock", return_value=(False, None)), mock.patch.object(tray, "Notifier") as notifier, mock.patch.object(sys, "excepthook", sys.excepthook), mock.patch.object(exceptionHooks.threading, "excepthook", exceptionHooks.threading.excepthook), mock.patch.object(sys, "stderr", BrokenStream()):
            self.assertEqual(tray.main(), 0)
        notifier.return_value.sendNow.assert_called_once_with(tray.APP_NAME, "Mouse Battery is already running.")

    def testACopyThatFindsAnotherRunningSaysSoOnStderr(self):
        errors = io.StringIO()
        with mock.patch.object(tray.signal, "signal"), mock.patch.object(tray, "raiseNiceness"), mock.patch.object(tray, "QApplication"), mock.patch.object(tray, "takeLock", return_value=(False, None)), mock.patch.object(tray, "Notifier"), mock.patch.object(sys, "excepthook", sys.excepthook), mock.patch.object(exceptionHooks.threading, "excepthook", exceptionHooks.threading.excepthook), contextlib.redirect_stderr(errors):
            self.assertEqual(tray.main(), 0)
        self.assertEqual(errors.getvalue(), "Mouse Battery is already running.\n")

    def testMainInstallsTheExceptionHooks(self):
        with mock.patch.object(tray.signal, "signal"), mock.patch.object(sys, "excepthook", sys.excepthook), mock.patch.object(exceptionHooks.threading, "excepthook", exceptionHooks.threading.excepthook), mock.patch.object(tray, "raiseNiceness"), mock.patch.object(tray, "QApplication"), mock.patch.object(tray, "takeLock", return_value=(False, None)), mock.patch.object(tray, "Notifier"):
            self.assertEqual(tray.main(), 0)
            self.assertEqual((sys.excepthook, exceptionHooks.threading.excepthook), (exceptionHooks.printException, exceptionHooks.printThreadException))

    def testMainLetsCtrlCEndItAndAsksNotToBeRestored(self):
        with mock.patch.object(tray.signal, "signal") as setSignal, mock.patch.object(sys, "excepthook", sys.excepthook), mock.patch.object(exceptionHooks.threading, "excepthook", exceptionHooks.threading.excepthook), mock.patch.object(tray, "raiseNiceness"), mock.patch.object(tray, "QApplication") as application, mock.patch.object(tray, "takeLock", return_value=(False, None)), mock.patch.object(tray, "Notifier"):
            tray.main()
        setSignal.assert_called_once_with(tray.signal.SIGINT, tray.signal.SIG_DFL)
        application.return_value.saveStateRequest.connect.assert_called_once_with(tray.neverRestart)

    def testNeverRestartSetsTheHint(self):
        manager = mock.Mock()
        tray.neverRestart(manager)
        manager.setRestartHint.assert_called_once_with(QSessionManager.RestartHint.RestartNever)

    def testNicenessIsOnlyToppedUp(self):
        for current, expected in ((0, [mock.call(0), mock.call(10)]), (10, [mock.call(0)]), (12, [mock.call(0)])):
            with mock.patch.object(tray.os, "nice", return_value=current) as nice:
                tray.raiseNiceness()
            self.assertEqual(nice.call_args_list, expected)


class AppTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.patches = [
            mock.patch.object(hidpp, "findHidppNodes", lambda *args, **kwargs: []),
            mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.temp.name, "XDG_CURRENT_DESKTOP": "XFCE"}),
        ]
        for patch in self.patches:
            patch.start()
        self.bus = QDBusConnection.connectToBus("unix:path=/nonexistent/bus", "trayTestBus")
        self.mouseApp = None

    def tearDown(self):
        if (self.mouseApp is not None):
            self.mouseApp.stop()
            fileWatcher = self.mouseApp.installWatcher.watcher
            fileWatcher.removePaths(fileWatcher.files() + fileWatcher.directories())
            if (self.mouseApp.tray is not None):
                self.mouseApp.tray.hide()
        for patch in self.patches:
            patch.stop()
        QDBusConnection.disconnectFromBus("trayTestBus")
        self.temp.cleanup()

    def makeApp(self, hostUp):
        with mock.patch.object(trayHost, "askHostRegistered", lambda bus, owner, onAnswer: onAnswer(hostUp)):
            self.mouseApp = tray.MouseBatteryApp(app, self.bus, self.bus)
            self.mouseApp.start()
        return self.mouseApp

    def testAPanelColorErrorStillShowsTheIconInThePaletteColor(self):
        mouseApp = self.makeApp(False)
        errors = io.StringIO()
        with mock.patch.object(tray.panelColor, "baseColor", side_effect=ValueError("embedded null byte")), mock.patch.object(trayHost, "askHostRegistered", lambda bus, owner, onAnswer: onAnswer(True)), contextlib.redirect_stderr(errors):
            mouseApp.trayHost.checkHost()
            mouseApp.onColorsChanged()
        self.assertTrue(mouseApp.tray.isVisible())
        self.assertEqual(mouseApp.shownColor, app.palette().color(QPalette.ColorRole.WindowText))
        self.assertEqual(errors.getvalue(), "Couldn't read the panel color: embedded null byte\n")

    def testAPanelColorErrorThatComesBackAfterAGoodReadIsPrintedAgain(self):
        mouseApp = self.makeApp(True)
        errors = io.StringIO()
        good = app.palette().color(QPalette.ColorRole.WindowText)
        with mock.patch.object(tray.panelColor, "baseColor", side_effect=[ValueError("embedded null byte"), good, ValueError("embedded null byte")]), contextlib.redirect_stderr(errors):
            for i in range(3):
                mouseApp.clearColor()
                mouseApp.baseColor()
        self.assertEqual(errors.getvalue(), "Couldn't read the panel color: embedded null byte\nRead the panel color again\nCouldn't read the panel color: embedded null byte\n")

    def testAPanelColorErrorWithABrokenStderrStillDrawsTheTray(self):
        mouseApp = self.makeApp(True)
        with mock.patch.object(tray.panelColor, "baseColor", side_effect=ValueError("embedded null byte")), mock.patch.object(sys, "stderr", BrokenStream()):
            mouseApp.shownColor = None
            mouseApp.shownTooltip = None
            mouseApp.onColorsChanged()
        self.assertEqual((mouseApp.shownColor, mouseApp.shownTooltip), (app.palette().color(QPalette.ColorRole.WindowText), mouseApp.tray.toolTip()))

    def testAFailedFirstDrawStillShowsTheIconAndKeepsRunning(self):
        mouseApp = self.makeApp(False)
        realUpdate = mouseApp.updateTray
        hooked = []

        def failingUpdate(*args):
            realUpdate()
            raise RuntimeError("update failed")

        with mock.patch.object(mouseApp, "updateTray", failingUpdate), mock.patch.object(trayHost, "askHostRegistered", lambda bus, owner, onAnswer: onAnswer(True)), mock.patch.object(tray.sys, "excepthook", lambda *info: hooked.append(info[0])):
            mouseApp.trayHost.checkHost()
        self.assertTrue(mouseApp.tray.isVisible())
        self.assertEqual(hooked, [RuntimeError])

    def testAnExportThatCantStartTurnsItsEntryBackOn(self):
        mouseApp = self.makeApp(False)
        hooked = []
        with mock.patch.object(mouseApp.serviceWatcher, "exportHistory", side_effect=RuntimeError("no copy")), mock.patch.object(tray.sys, "excepthook", lambda *info: hooked.append(info[0])):
            mouseApp.exportAction.trigger()
        self.assertTrue(mouseApp.exportAction.isEnabled())
        self.assertEqual(hooked, [RuntimeError])

    def testMenuLinesAndTooltipFollowTheMice(self):
        mouseApp = self.makeApp(True)
        self.assertTrue(waitUntil(lambda: [action.text() for action in mouseApp.statusActions] == ["Can't reach the battery service."]))
        mouseApp.mouseList.applyUPower(upower.UPowerMouse(PATH, "12ab34cd", "MX Master 3", hidpp.BatteryReading(55, 0)))
        self.assertEqual([action.text() for action in mouseApp.statusActions], ["MX Master 3, 55%", "Can't reach the battery service."])
        self.assertEqual(mouseApp.shownTooltip, "MX Master 3, 55%\nCan't reach the battery service.")

    def lowBatterySends(self, replies):
        mouseApp = self.makeApp(True)
        sent = []

        def send(summary, body, actions=(), onAction=None, onSent=None):
            sent.append(body)
            onSent(*replies.pop(0))

        with mock.patch.object(mouseApp.notifier, "send", send):
            for percent in (9, 8, 7):
                mouseApp.mouseList.applyUPower(upower.UPowerMouse(PATH, "12ab34cd", "MX Master 3", hidpp.BatteryReading(percent, 0)))
        return sent

    def testARoughLevelsNoticeSaysLowWithoutAPercent(self):
        mouseApp = self.makeApp(True)
        sent = []
        with mock.patch.object(mouseApp.notifier, "send", lambda summary, body, **kwargs: sent.append(body)):
            mouseApp.mouseList.applyUPower(upower.UPowerMouse(PATH, "12ab34cd", "MX Master 3", hidpp.BatteryReading(None, 0, level="critical")))
        self.assertEqual(sent, ["MX Master 3's battery is critically low."])

    def testALowBatteryNoticeOnItsWayIsntSentAgain(self):
        mouseApp = self.makeApp(True)
        held = []

        def send(summary, body, actions=(), onAction=None, onSent=None):
            held.append(onSent)

        with mock.patch.object(mouseApp.notifier, "send", send):
            for percent in (9, 8):
                mouseApp.mouseList.applyUPower(upower.UPowerMouse(PATH, "12ab34cd", "MX Master 3", hidpp.BatteryReading(percent, 0)))
            self.assertEqual(len(held), 1)
            held[0](7, None)
            mouseApp.mouseList.applyUPower(upower.UPowerMouse(PATH, "12ab34cd", "MX Master 3", hidpp.BatteryReading(7, 0)))
        self.assertEqual(len(held), 1)

    def testFreshLowMiceInOneStateStopAtTheLimitWhileTheirNoticesAreOnTheirWay(self):
        mouseApp = self.makeApp(True)
        held = []

        def send(summary, body, actions=(), onAction=None, onSent=None):
            held.append(onSent)

        entries = tuple(ServiceEntry("%08x" % key, False, NAME, "/dev/hidraw18", hidpp.BatteryReading(9, 0), False, LAST_READ, LAST_READ) for key in range(lowBattery.NOTICE_LIMIT + 3))
        with mock.patch.object(mouseApp.notifier, "send", send):
            mouseApp.mouseList.applyService(ServiceState(False, False, ("/dev/hidraw18",), (), entries))
        self.assertEqual(len(held), lowBattery.NOTICE_LIMIT)

    def testALowBatteryNoticeMakesNoBlockingCall(self):
        mouseApp = self.makeApp(True)
        blocking = []
        realCall = dbusCalls.call
        with mock.patch.object(dbusCalls, "call", lambda bus, message, *args: blocking.append(message.member()) or realCall(bus, message, *args)), contextlib.redirect_stderr(io.StringIO()):
            mouseApp.mouseList.applyUPower(upower.UPowerMouse(PATH, "12ab34cd", "Tom & Jerry", hidpp.BatteryReading(9, 0)))
            QTest.qWait(50)
        self.assertEqual(blocking, [])

    def testALowBatteryNoticeThatFailsIsSentAgain(self):
        with contextlib.redirect_stderr(io.StringIO()):
            sends = self.lowBatterySends([(None, "org.freedesktop.DBus.Error.ServiceUnknown"), (7, None), (7, None)])
        self.assertEqual(sends, ["MX Master 3 has 9% left.", "MX Master 3 has 8% left."])

    def testALowBatteryNoticeThatFailsIsSentAgainWhenItsPrintFails(self):
        mouseApp = self.makeApp(True)
        sent = []
        replies = [(None, "org.freedesktop.DBus.Error.ServiceUnknown"), (7, None), (7, None)]
        hooked = []

        def send(summary, body, actions=(), onAction=None, onSent=None):
            sent.append(body)
            onSent(*replies.pop(0))

        with mock.patch.object(mouseApp.notifier, "send", send), mock.patch.object(sys, "stderr", BrokenStream()), mock.patch.object(sys, "excepthook", lambda *info: hooked.append(info[1])):
            for percent in (9, 8, 7):
                mouseApp.mouseList.applyUPower(upower.UPowerMouse(PATH, "12ab34cd", "MX Master 3", hidpp.BatteryReading(percent, 0)))
        self.assertEqual((hooked, sent), ([], ["MX Master 3 has 9% left.", "MX Master 3 has 8% left."]))

    def testALowBatteryNoticeThatTimedOutIsntSentAgain(self):
        self.assertEqual(self.lowBatterySends([(None, "org.freedesktop.DBus.Error.NoReply"), (7, None), (7, None)]), ["MX Master 3 has 9% left."])

    def testThemeChangeRedrawsTheIcon(self):
        mouseApp = self.makeApp(True)
        mouseApp.mouseList.applyUPower(upower.UPowerMouse(PATH, "12ab34cd", "MX Master 3", hidpp.BatteryReading(81, 0)))
        original = QPalette(app.palette())
        self.addCleanup(app.setPalette, original)
        palette = QPalette(original)
        palette.setColor(QPalette.ColorRole.WindowText, QColor("#102030"))
        app.setPalette(palette)
        QTest.qWait(20)
        # the fill at 81% is drawn in the base color
        color = mouseApp.tray.icon().pixmap(22, 22).toImage().pixelColor(11, 19)
        self.assertEqual((color.red(), color.green(), color.blue(), color.alpha()), (0x10, 0x20, 0x30, 255))

    def testOpenAtLoginToggles(self):
        mouseApp = self.makeApp(True)
        self.assertTrue(mouseApp.loginAction.isChecked())
        mouseApp.onLoginToggled(False)
        self.assertFalse(autostart.isEnabled(self.temp.name))
        self.assertFalse(mouseApp.loginAction.isChecked())

    def testDontOpenAtLoginWritesTheOverrideAndQuits(self):
        mouseApp = self.makeApp(False)
        with mock.patch.object(mouseApp, "quitApp") as quitApp:
            mouseApp.trayHost.onNoticeAction("dontOpen")
        self.assertFalse(autostart.isEnabled(self.temp.name))
        self.assertTrue(quitApp.called)

    def testARemovedInstallQuitsTheApp(self):
        mouseApp = self.makeApp(False)
        with mock.patch.object(mouseApp.app, "quit") as quit:
            mouseApp.installWatcher.removed.emit()
        self.assertTrue(quit.called)

    def notices(self, mouseApp):
        sent = []
        return sent, mock.patch.object(mouseApp.notifier, "send", lambda summary, body, actions=(), onAction=None, onSent=None: sent.append((body, list(actions))))

    def writeReadOnlyOverride(self):
        path = autostart.overridePath(self.temp.name)
        os.makedirs(os.path.dirname(path))
        with open(path, "w") as f:
            f.write("[Desktop Entry]\nType=Application\nName=Mouse Battery\nExec=logitech-mouse-battery\n")
        os.chmod(path, 0o400)

    def testAToggleFromTheMenuThatCantWriteSaysSo(self):
        mouseApp = self.makeApp(False)
        self.writeReadOnlyOverride()
        sent, patch = self.notices(mouseApp)
        with patch, contextlib.redirect_stderr(io.StringIO()):
            mouseApp.onLoginToggled(False)
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0][0].startswith("Couldn't change Open at Login. [Errno 13] Permission denied"), sent[0][0])
        self.assertTrue(mouseApp.loginAction.isChecked())

    def testAToggleThatCantWriteStillShowsTheRealStateWithABrokenStderr(self):
        mouseApp = self.makeApp(False)
        self.writeReadOnlyOverride()
        sent, patch = self.notices(mouseApp)
        with patch, mock.patch.object(sys, "stderr", BrokenStream()):
            mouseApp.loginAction.setChecked(False)
            mouseApp.onLoginToggled(False)
        self.assertEqual((len(sent), mouseApp.loginAction.isChecked()), (1, True))

    def testDontOpenAtLoginThatCantWriteSaysSoAndKeepsRunning(self):
        mouseApp = self.makeApp(False)
        self.writeReadOnlyOverride()
        sent, patch = self.notices(mouseApp)
        errors = io.StringIO()
        with patch, mock.patch.object(mouseApp, "quitApp") as quitApp, contextlib.redirect_stderr(errors):
            mouseApp.onDontOpenAtLogin()
        self.assertFalse(quitApp.called)
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0][0].startswith("Couldn't turn off Open at Login. [Errno 13] Permission denied"), sent[0][0])

    def testAFailedRestartKeepsTheMouseListRunning(self):
        mouseApp = self.makeApp(True)
        with tempfile.TemporaryDirectory() as folder:
            with open(os.path.join(folder, "tray.py"), "w") as f:
                f.write("")
            with open(os.path.join(folder, "version.py"), "w") as f:
                f.write("VERSION = \"9.9.9\"\n")
            errors = io.StringIO()
            with mock.patch.object(installWatch, "APP_FOLDER", folder), mock.patch.object(installWatch.os, "execv", side_effect=OSError(8, "Exec format error")), contextlib.redirect_stderr(errors):
                mouseApp.installWatcher.onChanged()
                self.assertTrue(waitUntil(lambda: mouseApp.installWatcher.check is None, timeout=10.0))
        self.assertIn("couldn't start", errors.getvalue())
        self.assertTrue(mouseApp.mouseList.readTimer.isActive())

    def testARemovedStatusLineIsFreed(self):
        mouseApp = self.makeApp(True)
        other = "/org/freedesktop/UPower/devices/mouse_hidpp_battery_1"
        mouseApp.mouseList.applyUPower(upower.UPowerMouse(PATH, "12ab34cd", "MX Master 3", hidpp.BatteryReading(55, 0)))
        mouseApp.mouseList.applyUPower(upower.UPowerMouse(other, "56ef78ab", "MX Anywhere 3", hidpp.BatteryReading(60, 0)))
        before = len(mouseApp.menu.findChildren(QAction))
        mouseApp.mouseList.removeUPower(other)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        self.assertEqual(len(mouseApp.menu.findChildren(QAction)), before - 1)

    def testAnAmpersandIsDoubledOnlyInTheMenu(self):
        mouseApp = self.makeApp(True)
        self.assertTrue(waitUntil(mouseApp.mouseList.serviceLost))
        mouseApp.mouseList.applyUPower(upower.UPowerMouse(PATH, "12ab34cd", "Tom & Jerry", hidpp.BatteryReading(55, 0)))
        self.assertEqual(([action.text() for action in mouseApp.statusActions], mouseApp.shownTooltip), (["Tom && Jerry, 55%", "Can't reach the battery service."], "Tom & Jerry, 55%\nCan't reach the battery service."))

    def testAngleBracketsInANameNeverReachTheTooltip(self):
        mouseApp = self.makeApp(True)
        self.assertTrue(waitUntil(mouseApp.mouseList.serviceLost))
        mouseApp.mouseList.applyUPower(upower.UPowerMouse(PATH, "12ab34cd", '<img src="http://example.invalid/x">', hidpp.BatteryReading(55, 0)))
        self.assertEqual(([action.text() for action in mouseApp.statusActions], mouseApp.tray.toolTip()), (['<img src="http://example.invalid/x">, 55%', "Can't reach the battery service."], 'img src="http://example.invalid/x", 55%\nCan\'t reach the battery service.'))

    def testAboutOpensOneBox(self):
        mouseApp = self.makeApp(True)
        # the old modal about() would block the test, so it's stubbed for the run before the fix
        with mock.patch.object(tray.QMessageBox, "about"):
            mouseApp.showAbout()
            first = mouseApp.aboutBox
            mouseApp.showAbout()
        self.assertIs(mouseApp.aboutBox, first)
        self.assertTrue(first.isVisible())
        self.assertIn("Mouse Battery " + tray.VERSION, first.text())
        first.close()

    def testAboutOpenedAgainBringsBackAMinimizedBox(self):
        mouseApp = self.makeApp(True)
        mouseApp.showAbout()
        first = mouseApp.aboutBox
        first.showMinimized()
        self.assertTrue(first.isMinimized())
        mouseApp.showAbout()
        self.assertIs(mouseApp.aboutBox, first)
        self.assertEqual((first.isMinimized(), first.isVisible()), (False, True))
        first.close()

    def testAboutOpenedAgainAfterOkIsANewBox(self):
        mouseApp = self.makeApp(True)
        mouseApp.showAbout()
        first = mouseApp.aboutBox
        first.button(QMessageBox.StandardButton.Ok).click()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        mouseApp.showAbout()
        self.assertTrue(sip.isdeleted(first))
        self.assertTrue(mouseApp.aboutBox.isVisible())
        mouseApp.aboutBox.close()

    def testAboutOpenedAgainAfterItsWindowIsHiddenIsANewBox(self):
        mouseApp = self.makeApp(True)
        mouseApp.showAbout()
        first = mouseApp.aboutBox
        first.hide()
        mouseApp.showAbout()
        self.assertIsNot(mouseApp.aboutBox, first)
        self.assertTrue(mouseApp.aboutBox.isVisible())
        mouseApp.aboutBox.close()
        first.close()

    def testAboutAsksForQtsOwnDialog(self):
        if (not hasattr(QMessageBox, "Option")):
            self.skipTest("Qt before 6.6 has no message box options and never hands a box to the platform")
        mouseApp = self.makeApp(True)
        mouseApp.showAbout()
        # KDE's own dialog left the box open off screen after a close from its title bar
        self.assertTrue(mouseApp.aboutBox.testOption(QMessageBox.Option.DontUseNativeDialog))
        mouseApp.aboutBox.close()

    def runAboutCycles(self, *ways):
        env = {key: value for key, value in os.environ.items() if key not in ("DISPLAY", "WAYLAND_DISPLAY")}
        env.update(QT_QPA_PLATFORM="offscreen", QT_QPA_PLATFORMTHEME="kde")
        result = subprocess.run([sys.executable, os.path.join(FAKES, "aboutCycles.py"), *ways], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        cycles = json.loads(result.stdout.splitlines()[-1])
        if (not cycles["helper"]):
            self.skipTest("Qt didn't load a platform theme with its own message dialog, such as KDE's")
        return cycles

    def testAboutKeepsOneOkButtonUnderKdesMessageDialog(self):
        cycles = self.runAboutCycles("ok", "ok", "ok")
        # KDE's helper adds the buttons again each time the same box is shown
        self.assertEqual(cycles["buttons"], [1, 1, 1])

    def testAboutShowsAgainAfterItsWindowIsClosedUnderKdesMessageDialog(self):
        cycles = self.runAboutCycles("close", "escape", "ok", "close")
        # KDE's helper shows a box of its own, and closing that one from its title bar never closed the app's box
        self.assertEqual(cycles["shown"], [1, 1, 1, 1])

    def testTheBaseColorIsCachedUntilTheColorTimerFires(self):
        with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "KDE"}):
            mouseApp = self.makeApp(True)
        self.assertEqual((mouseApp.colorTimer.isActive(), mouseApp.colorTimer.interval()), (True, tray.COLOR_CHECK_MS))
        with mock.patch.object(tray.panelColor, "baseColor", return_value=QColor("#102030")) as baseColor:
            mouseApp.clearColor()
            mouseApp.updateTray()
            mouseApp.updateTray()
            self.assertEqual(baseColor.call_count, 1)
            mouseApp.colorTimer.start(10)
            QTest.qWait(100)
            mouseApp.colorTimer.stop()
        self.assertGreater(baseColor.call_count, 1)

    def testTheColorTimerRunsOnlyUnderKde(self):
        mouseApp = self.makeApp(True)
        self.assertFalse(mouseApp.colorTimer.isActive())

    def testTheSavedSleepCheckReachesTheMouseListAtStart(self):
        settings.saveSleepCheck(self.temp.name, 60)
        mouseApp = self.makeApp(True)
        self.assertEqual(mouseApp.mouseList.sleepCheckSeconds, 60)

    def testATimedSilentReadAsksTheServiceForReadSilent(self):
        # the signal is connected when the app is made, so the method is replaced before that
        with mock.patch.object(serviceClient.ServiceWatcher, "readSilent") as readSilent:
            mouseApp = self.makeApp(True)
            mouseApp.mouseList.readSilentRequested.emit(False)
        readSilent.assert_called_once_with(False)

    def testAPortalThatDoesntAnswerYetIsAskedOnceMore(self):
        mouseApp = self.makeApp(True)
        reads = [(0, notify.NO_REPLY), (1, None)]
        asked = []

        def ask(bus, owner, onAnswer):
            asked.append(1)
            onAnswer(*reads.pop(0))

        with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "GNOME"}), mock.patch.object(tray.panelColor, "askPortalColorScheme", ask):
            mouseApp.watchColors()
            self.assertTrue(mouseApp.portalTimer.isActive())
            mouseApp.cachedColor = QColor("#123456")
            mouseApp.portalTimer.stop()
            mouseApp.onPortalRetry()
            self.assertFalse(mouseApp.portalTimer.isActive())
        self.assertEqual((len(asked), mouseApp.portalScheme), (2, 1))
        self.assertNotEqual(mouseApp.cachedColor, QColor("#123456"))

    def testAPortalReadFromBeforeASignalKeepsTheSignalsScheme(self):
        mouseApp = self.makeApp(True)
        held = []
        with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "GNOME"}), mock.patch.object(tray.panelColor, "askPortalColorScheme", lambda bus, owner, onAnswer: held.append(onAnswer)):
            mouseApp.watchColors()
        mouseApp.onPortalSetting(mock.Mock(arguments=lambda: [tray.panelColor.APPEARANCE, "color-scheme", QDBusVariant(2)]))
        held[0](1, None)
        self.assertEqual(mouseApp.portalScheme, 2)

    def testAFailedPortalReadKeepsTheSchemeASignalSet(self):
        mouseApp = self.makeApp(True)
        # SettingChanged already said prefer light while the read waited
        mouseApp.portalScheme = 2
        mouseApp.onPortalScheme(0, notify.NO_REPLY, False, mouseApp.portalChanges)
        self.assertEqual(mouseApp.portalScheme, 2)

    def testTheColorSchemeIsReadWithoutABlockingCall(self):
        mouseApp = self.makeApp(True)
        blocking = []
        realCall = dbusCalls.call
        with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "GNOME"}), mock.patch.object(dbusCalls, "call", lambda bus, message, *args: blocking.append(message.member()) or realCall(bus, message, *args)):
            mouseApp.watchColors()
            QTest.qWait(50)
        self.assertEqual(blocking, [])

    def testTheTrayShowsOnceTheHostIsReady(self):
        mouseApp = self.makeApp(False)
        self.assertIsNone(mouseApp.tray)
        with mock.patch.object(trayHost, "askHostRegistered", lambda bus, owner, onAnswer: onAnswer(True)):
            mouseApp.trayHost.checkHost()
        self.assertIsNotNone(mouseApp.tray)

    def testStopEndsTheHostTimers(self):
        mouseApp = self.makeApp(False)
        mouseApp.stop()
        self.assertEqual((mouseApp.trayHost.hostTimer.isActive(), mouseApp.trayHost.noticeTimer.isActive()), (False, False))

    def testUPowersOwnerIsWatched(self):
        mouseApp = self.makeApp(True)
        self.assertEqual(mouseApp.upower.ownerWatcher.watchedServices(), [upower.SERVICE])

    def testThePortalSignalIsTakenOnlyFromThePortal(self):
        mouseApp = self.makeApp(True)
        bus = RecordingBus()
        mouseApp.sessionBus = bus
        with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "GNOME"}), mock.patch.object(tray.panelColor, "askPortalColorScheme"):
            mouseApp.watchColors()
        self.assertIn((panelColor.PORTAL_SERVICE, panelColor.PORTAL_PATH, panelColor.SETTINGS_INTERFACE, "SettingChanged"), bus.subscriptions)

    def testAFailedLowBatteryNoticeIsLoggedOnce(self):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            self.lowBatterySends([(None, "org.freedesktop.DBus.Error.ServiceUnknown")] * 3)
        # the recording bus has no service, so the service watcher prints its own line beside this one
        self.assertEqual([line for line in errors.getvalue().splitlines() if "low battery" in line], ["Couldn't send the low battery notice for MX Master 3: org.freedesktop.DBus.Error.ServiceUnknown"])

    def testALowBatteryNoticeThatFailsAgainAfterOneWentThroughIsLoggedAgain(self):
        mouseApp = self.makeApp(True)
        replies = [(None, "org.freedesktop.DBus.Error.ServiceUnknown"), (7, None), (None, "org.freedesktop.DBus.Error.ServiceUnknown")]

        def send(summary, body, actions=(), onAction=None, onSent=None):
            onSent(*replies.pop(0))

        errors = io.StringIO()
        with mock.patch.object(mouseApp.notifier, "send", send), contextlib.redirect_stderr(errors):
            for percent in (9, 8, lowBattery.CRITICAL_PERCENT):
                mouseApp.mouseList.applyUPower(upower.UPowerMouse(PATH, "12ab34cd", "MX Master 3", hidpp.BatteryReading(percent, 0)))
        self.assertEqual(replies, [])
        refused = "Couldn't send the low battery notice for MX Master 3: org.freedesktop.DBus.Error.ServiceUnknown"
        self.assertEqual([line for line in errors.getvalue().splitlines() if "low battery" in line], [refused, "A low battery notice for MX Master 3 went through", refused])

    def testALowBatteryNoticeThatTimedOutIsLoggedOnce(self):
        mouseApp = self.makeApp(True)
        sent = []

        def send(summary, body, actions=(), onAction=None, onSent=None):
            sent.append(body)
            onSent(None, notify.NO_REPLY)

        errors = io.StringIO()
        with mock.patch.object(mouseApp.notifier, "send", send), contextlib.redirect_stderr(errors):
            # the critical warning is a second notice for the same mouse
            for percent in (9, 8, lowBattery.CRITICAL_PERCENT):
                mouseApp.mouseList.applyUPower(upower.UPowerMouse(PATH, "12ab34cd", "MX Master 3", hidpp.BatteryReading(percent, 0)))
        self.assertEqual(sent, ["MX Master 3 has 9% left.", "MX Master 3 has 5% left."])
        self.assertEqual([line for line in errors.getvalue().splitlines() if "low battery" in line], ["The low battery notice for MX Master 3 got no answer in 5 s, so it may not have shown"])

    def testALeftClickOpensOneHistoryWindow(self):
        mouseApp = self.makeApp(True)
        mouseApp.onActivated(QSystemTrayIcon.ActivationReason.Trigger)
        first = mouseApp.historyWindow
        self.assertTrue(first.isVisible())
        mouseApp.onActivated(QSystemTrayIcon.ActivationReason.Trigger)
        self.assertIs(mouseApp.historyWindow, first)

    def testTheMenuHasBatteryHealth(self):
        mouseApp = self.makeApp(True)
        action = next(action for action in mouseApp.menu.actions() if action.text() == "Battery Health")
        action.trigger()
        self.assertTrue(mouseApp.historyWindow.isVisible())

    def testAChosenSleepCheckIsSavedAndApplied(self):
        mouseApp = self.makeApp(True)
        mouseApp.showHistory()
        mouseApp.historyWindow.popup.pick(60)
        self.assertEqual((settings.loadSleepCheck(self.temp.name), mouseApp.mouseList.sleepCheckSeconds), (60, 60))

    def testAPickedRangeIsSavedAndTheNextWindowOpensOnIt(self):
        mouseApp = self.makeApp(True)
        mouseApp.showHistory()
        mouseApp.historyWindow.pickRange("month")
        self.assertEqual(settings.loadLevelRange(self.temp.name), "month")
        mouseApp.historyWindow.close()
        again = self.makeApp(True)
        again.showHistory()
        self.assertEqual(again.historyWindow.levelRange, "month")

    def testAFailedSleepCheckSaveSaysSoAndStillAppliesTheChoice(self):
        mouseApp = self.makeApp(True)
        mouseApp.showHistory()
        errors = io.StringIO()
        with mock.patch.object(settings, "saveSleepCheck", return_value=False), contextlib.redirect_stderr(errors):
            mouseApp.historyWindow.popup.pick(60)
        self.assertEqual(errors.getvalue(), "Couldn't save the sleep check setting to " + settings.settingsPath(self.temp.name) + "\n")
        self.assertEqual((mouseApp.mouseList.sleepCheckSeconds, mouseApp.historyWindow.popup.seconds), (60, 60))

    def testAFailedRangeSaveSaysSoAndKeepsThePickedRange(self):
        mouseApp = self.makeApp(True)
        mouseApp.showHistory()
        errors = io.StringIO()
        with mock.patch.object(settings, "saveLevelRange", return_value=False), contextlib.redirect_stderr(errors):
            mouseApp.historyWindow.pickRange("month")
        self.assertEqual(errors.getvalue(), "Couldn't save the chart's range to " + settings.settingsPath(self.temp.name) + "\n")
        self.assertEqual((mouseApp.historyWindow.levelRange, mouseApp.historyWindow.rangeControl.index), ("month", historyWindow.RANGE_NAMES.index("month")))

    def testAnUpdateKeepsAnOpenWindowOpen(self):
        mouseApp = self.makeApp(True)
        self.assertEqual(mouseApp.installWatcher.extraArguments(), [])
        mouseApp.showHistory()
        self.assertEqual(mouseApp.installWatcher.extraArguments(), [tray.OPEN_WINDOW_ARGUMENT])
        mouseApp.historyWindow.close()
        self.assertEqual(mouseApp.installWatcher.extraArguments(), [])

    def testTheOpenWindowArgumentOpensTheWindowAtStart(self):
        mouseApp = self.makeApp(True)
        mouseApp.applyArguments(["tray.py"])
        self.assertIsNone(mouseApp.historyWindow)
        mouseApp.applyArguments(["tray.py", tray.OPEN_WINDOW_ARGUMENT])
        self.assertTrue(mouseApp.historyWindow.isVisible())

    def testTheMenuALeftClickAndTheTimerEachAskTheServiceToRead(self):
        with mock.patch.object(serviceClient.ServiceWatcher, "readAll") as readAll:
            mouseApp = self.makeApp(True)
            mouseApp.onMenuShown()
            mouseApp.onActivated(QSystemTrayIcon.ActivationReason.Trigger)
            self.assertEqual(readAll.call_args_list, [mock.call(True)] * 2)
            mouseApp.mouseList.readTimer.start(10)
            QTest.qWait(100)
            mouseApp.mouseList.readTimer.stop()
        # only a person's read may start the service, so the timer's read can't start a failing one again and again
        self.assertGreaterEqual(readAll.call_count, 3)
        self.assertEqual(readAll.call_args_list[2:], [mock.call(False)] * (readAll.call_count - 2))


class ConfigFolderTests(unittest.TestCase):
    def testAnAbsoluteConfigHomeIsUsed(self):
        self.assertEqual(tray.configFolder({"XDG_CONFIG_HOME": "/cfg"}), "/cfg")

    def testARelativeOrMissingConfigHomeFallsBackToDotConfig(self):
        expected = os.path.join(os.path.expanduser("~"), ".config")
        for env in ({"XDG_CONFIG_HOME": "cfg"}, {"XDG_CONFIG_HOME": ""}, {}):
            self.assertEqual(tray.configFolder(env), expected)


if (__name__ == "__main__"):
    unittest.main()
