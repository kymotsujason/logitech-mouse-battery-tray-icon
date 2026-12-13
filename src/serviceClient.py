import json
import os
import time

from PyQt6.QtCore import QObject, QStandardPaths, QTimer, QVariant, pyqtSignal, pyqtSlot
from PyQt6.QtDBus import QDBusConnection, QDBusError, QDBusMessage, QDBusServiceWatcher, QDBusUnixFileDescriptor

import dbusCalls
import history
import serviceState
from exceptionHooks import printLine

# the first call can start the service through D-Bus activation, which takes longer than a blocking call may wait at login
CALL_TIMEOUT_MS = 25 * 1000
RETRY_MS = 5 * 1000
RETRY_MAX_MS = 60 * 1000
# a retry doesn't start the service, so its NameHasNoOwner says the same as the first call's ServiceUnknown
ABSENT_ERRORS = ("org.freedesktop.DBus.Error.ServiceUnknown", "org.freedesktop.DBus.Error.NameHasNoOwner")
# a big history takes the service a moment to put together, while a window waiting longer than this is better told it failed
HISTORY_TIMEOUT_MS = 10 * 1000
READ_ALL = "ReadAll"
# the export can start the service and copies the whole history, which on a slow disk takes a while
EXPORT_TIMEOUT_MS = 60 * 1000
EXPORT_NAME = "mouse-battery-history-%Y-%m-%d-%H%M%S"
EXPORT_ATTEMPTS = 100
EXPORT_ERRORS = {
    serviceState.HISTORY_UNAVAILABLE: "The battery service has no history to save right now.",
    serviceState.READ_ALL_LIMITED: "A copy was saved a moment ago. Wait a minute before saving another.",
    serviceState.EXPORT_FAILED: "The battery service couldn't write the file. Check that the disk has room.",
    # a service or a bus policy from before the export answers with these until the update's restart
    serviceState.UNKNOWN_METHOD: "The battery service doesn't save its history yet. Try again once the update finishes, or after a restart.",
    serviceState.ACCESS_DENIED: "The battery service doesn't save its history yet. Try again once the update finishes, or after a restart.",
}
READ_SILENT = "ReadSilent"
UNDECODABLE = "undecodable"


def decodeFrom(reply, key, version):
    arguments = reply.arguments()
    if (not arguments or not isinstance(arguments[0], str)):
        return None
    try:
        decoded = json.loads(arguments[0])
    except ValueError:
        return None
    if (not isinstance(decoded, dict) or decoded.get("version") != version or decoded.get("key") != key):
        return None
    return decoded


def isNumber(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def earlyFiguresValid(entry):
    # a service from before the early check sends neither field, and the current one sends a number or None and a list of numbers or None
    if (not isinstance(entry, dict)):
        return True
    first = entry.get("earlyFirst")
    last = entry.get("earlyLast")
    if (first is not None and not isNumber(first)):
        return False
    return last is None or (isinstance(last, list) and all(isNumber(value) for value in last))


def historyFrom(reply, key):
    decoded = decodeFrom(reply, key, history.HISTORY_VERSION)
    if (decoded is None):
        return None
    groups = []
    drain = decoded.get("drain")
    if (isinstance(drain, dict)):
        groups.append(drain.get("buckets"))
    charge = decoded.get("charge")
    if (isinstance(charge, list)):
        groups.extend(entry.get("buckets") for entry in charge if isinstance(entry, dict))
    for buckets in groups:
        if (isinstance(buckets, list) and not all(earlyFiguresValid(entry) for entry in buckets)):
            return None
    return decoded


def levelsFrom(reply, key, rangeName):
    levels = decodeFrom(reply, key, history.LEVELS_VERSION)
    if (levels is None or levels.get("range") != rangeName or not isinstance(levels.get("slots"), list)):
        return None
    # a span range's slots hold a low, a high, and a charge count, while the others hold a percent, a level, a voltage, and a charge flag
    length = 4 if rangeName in history.SPAN_RANGES else 5
    if (rangeName == "month" and levels["slots"] and isinstance(levels["slots"][0], list) and len(levels["slots"][0]) == 4):
        # a service from before the month's floor bars still sends its spans until it restarts
        length = 4
    if (any(not isinstance(slot, list) or len(slot) != length for slot in levels["slots"])):
        return None
    return levels


def downloadsFolder():
    # the desktop's Downloads folder, or the home folder when it names none or the folder can't be made
    home = os.path.expanduser("~")
    folder = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
    if (not folder):
        return home
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError:
        return home
    return folder


def openExport(folder, now):
    # a new file each time, so a second copy in the same second never writes over the first
    base = time.strftime(EXPORT_NAME, time.localtime(now))
    for attempt in range(EXPORT_ATTEMPTS):
        path = os.path.join(folder, base + ("" if attempt == 0 else "-" + str(attempt + 1)) + ".sqlite3")
        try:
            handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        try:
            found = os.fstat(handle)
        except OSError:
            os.close(handle)
            raise
        return (path, handle, (found.st_dev, found.st_ino))
    raise FileExistsError("every name for the copy is taken")


def exportMessage(handle):
    # the message holds a copy of the handle, so the caller can close its own once this returns
    message = QDBusMessage.createMethodCall(serviceState.SERVICE_NAME, serviceState.OBJECT_PATH, serviceState.INTERFACE, "ExportHistory")
    dbusCalls.registerTypes()
    message.setArguments([QVariant(QDBusUnixFileDescriptor(handle))])
    return message


def exportErrorText(error):
    return EXPORT_ERRORS.get(error, "Couldn't reach the battery service (" + error + ").")


UNFINISHED_LEFT = "left"
UNFINISHED_UNCHECKED = "unchecked"


def removeQuietly(path, identity):
    # the file can be moved and another put under its name before the answer comes, and that one isn't the copy's to remove
    # gives back UNFINISHED_LEFT when the copy is still there because it couldn't be removed, UNFINISHED_UNCHECKED when the path couldn't be inspected so the copy may still be there, and None when there's nothing to report
    try:
        found = os.stat(path, follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        return UNFINISHED_UNCHECKED
    if ((found.st_dev, found.st_ino) != identity):
        return None
    try:
        os.unlink(path)
    except FileNotFoundError:
        return None
    except OSError:
        return UNFINISHED_LEFT
    return None


def leftBehindText(path, reason=UNFINISHED_LEFT):
    if (reason == UNFINISHED_UNCHECKED):
        return "The unfinished file " + path + " may still be there, since its folder couldn't be checked, so look for it and delete it yourself."
    return "The unfinished file " + path + " is still there, so delete it yourself."


def stateFrom(message):
    arguments = message.arguments()
    if (not arguments or not isinstance(arguments[0], str)):
        return None
    return serviceState.decodeState(arguments[0])


class ServiceWatcher(QObject):
    stateChanged = pyqtSignal(object)
    # a new owner is a service that started again, whose history revisions start over
    serviceRestarted = pyqtSignal()

    def __init__(self, bus=None):
        super().__init__()
        self.bus = bus if bus is not None else QDBusConnection.systemBus()
        self.retryMs = RETRY_MS
        self.retryTimer = QTimer(self)
        self.retryTimer.setSingleShot(True)
        self.retryTimer.timeout.connect(self.getState)
        self.readRetryTimer = QTimer(self)
        self.readRetryTimer.setSingleShot(True)
        self.readRetryTimer.timeout.connect(self.retryRead)
        # a refused read is asked again with the method that was refused, and a refused ReadAll covers a refused ReadSilent
        self.retryMethod = READ_ALL
        self.ownerWatcher = None
        self.readSent = False
        # each kind of trouble is printed once until the service answers again, so a retry loop stays quiet in the journal
        self.problems = set()
        # a ReadAll can fail while GetState answers, so its trouble is printed once until a ReadAll goes through instead of once per GetState
        self.readProblems = set()
        # the error each failing history or levels request last printed, by method and range, until one of that kind answers
        self.requestProblems = {}

    def start(self):
        # subscribing by the service's name before the first call keeps a forged signal out and a change in between in
        self.bus.connect(serviceState.SERVICE_NAME, serviceState.OBJECT_PATH, serviceState.INTERFACE, "StateChanged", self.onStateChanged)
        self.ownerWatcher = QDBusServiceWatcher(serviceState.SERVICE_NAME, self.bus, QDBusServiceWatcher.WatchModeFlag.WatchForOwnerChange, self)
        self.ownerWatcher.serviceOwnerChanged.connect(self.onOwnerChanged)
        self.getState(True)

    def stop(self):
        self.retryTimer.stop()
        self.readRetryTimer.stop()

    def callService(self, member, replySlot, errorSlot, activate=True):
        message = QDBusMessage.createMethodCall(serviceState.SERVICE_NAME, serviceState.OBJECT_PATH, serviceState.INTERFACE, member)
        message.setAutoStartService(activate)
        return self.bus.callWithCallback(message, replySlot, errorSlot, CALL_TIMEOUT_MS)

    def getState(self, activate=False):
        # only the first GetState starts the service, since systemd already restarts a failed start up to the unit's limit, and the owner watch asks again once it's up
        # Qt returns False without calling either slot when the connection is down
        if (not self.callService("GetState", self.onReply, self.onError, activate)):
            self.reportProblem("noConnection", "Couldn't reach the battery service: the system bus connection is down")
            self.fail()

    def reportProblem(self, kind, line):
        if (kind in self.problems):
            return
        self.problems.add(kind)
        printLine(line)

    def readAll(self, activate=True):
        # a read the tray sends on its own doesn't start the service, or each tray's 300 s read would start a service that fails at start again past the unit's start limit, while a person's read still tries once more each time they ask and the timed read tries once an hour
        if (not self.callService("ReadAll", self.onReadAllDone, self.onReadAllFailed, activate)):
            self.getState()

    def readOnItsOwn(self):
        self.readAll(False)

    def readSilent(self, activate=False):
        if (not self.callService(READ_SILENT, self.onReadSilentDone, self.onReadSilentFailed, activate)):
            self.getState()

    def retryRead(self):
        if (self.retryMethod == READ_SILENT):
            self.readSilent(False)
        else:
            self.readAll(False)

    def scheduleRetry(self, method):
        # every refusal before the refill folds into the one read asked for then
        if (method == READ_ALL):
            self.retryMethod = READ_ALL
        elif (not self.readRetryTimer.isActive()):
            self.retryMethod = READ_SILENT
        if (not self.readRetryTimer.isActive()):
            self.readRetryTimer.start(int(serviceState.READ_ALL_REFILL_SECONDS * 1000))

    def reportRequest(self, kind, label, error):
        if (self.requestProblems.get(kind) == error):
            return
        self.requestProblems[kind] = error
        printLine("Couldn't get " + label + " from the battery service: " + " ".join(kind) + ": " + error)

    def requestWorks(self, kind, label):
        if (self.requestProblems.pop(kind, None) is not None):
            printLine("Got " + label + " from the battery service again: " + " ".join(kind))

    def getHistory(self, key, onAnswer):
        # onAnswer gets the summary and None, or None and the error name, from the event loop
        message = QDBusMessage.createMethodCall(serviceState.SERVICE_NAME, serviceState.OBJECT_PATH, serviceState.INTERFACE, "GetHistory")
        message.setArguments([key])
        message.setAutoStartService(False)

        def onReply(reply):
            error = dbusCalls.failure(reply)
            if (error is not None):
                self.reportRequest(("GetHistory",), "a history", error)
                onAnswer(None, error)
                return
            summary = historyFrom(reply, key)
            if (summary is None):
                self.reportRequest(("GetHistory",), "a history", UNDECODABLE)
            else:
                self.requestWorks(("GetHistory",), "a history")
            onAnswer(summary, None if summary is not None else UNDECODABLE)

        dbusCalls.callLater(self.bus, message, onReply, self, HISTORY_TIMEOUT_MS)

    def getLevels(self, key, rangeName, onAnswer):
        # onAnswer gets the levels and None, or None and the error name, from the event loop
        message = QDBusMessage.createMethodCall(serviceState.SERVICE_NAME, serviceState.OBJECT_PATH, serviceState.INTERFACE, "GetLevels")
        message.setArguments([key, rangeName])
        message.setAutoStartService(False)

        def onReply(reply):
            error = dbusCalls.failure(reply)
            if (error is not None):
                self.reportRequest(("GetLevels", rangeName), "levels", error)
                onAnswer(None, error)
                return
            levels = levelsFrom(reply, key, rangeName)
            if (levels is None):
                self.reportRequest(("GetLevels", rangeName), "levels", UNDECODABLE)
            else:
                self.requestWorks(("GetLevels", rangeName), "levels")
            onAnswer(levels, None if levels is not None else UNDECODABLE)

        dbusCalls.callLater(self.bus, message, onReply, self, HISTORY_TIMEOUT_MS)

    def exportHistory(self, onAnswer, folder=None, now=None):
        # onAnswer gets the saved file's path and None, or None and the text to show, from the event loop
        try:
            path, handle, identity = openExport(downloadsFolder() if folder is None else folder, time.time() if now is None else now)
        except OSError as error:
            text = "Couldn't make the file to save the history in. " + (error.strerror or str(error)) + "."
            QTimer.singleShot(0, lambda: onAnswer(None, text))
            return
        try:
            message = exportMessage(handle)
        finally:
            os.close(handle)

        def onReply(reply):
            error = dbusCalls.failure(reply)
            if (error is not None):
                printLine("Couldn't save the history: " + error)
                text = exportErrorText(error)
                left = removeQuietly(path, identity)
                if (left is not None):
                    text += " " + leftBehindText(path, left)
                onAnswer(None, text)
                return
            onAnswer(path, None)

        dbusCalls.callLater(self.bus, message, onReply, self, EXPORT_TIMEOUT_MS)

    def fail(self):
        self.stateChanged.emit(None)
        if (not self.retryTimer.isActive()):
            self.retryTimer.start(self.retryMs)
            self.retryMs = min(self.retryMs * 2, RETRY_MAX_MS)

    @pyqtSlot(QDBusMessage)
    def onReply(self, message):
        state = stateFrom(message)
        if (state is None):
            self.reportProblem("undecodable", "The battery service sent a state this version can't read")
            self.fail()
            return
        if (self.problems):
            self.problems.clear()
            printLine("Reached the battery service again")
        self.retryMs = RETRY_MS
        self.stateChanged.emit(state)
        if (not self.readSent):
            # a service that udev started at boot can hold readings from then, as the tray read every mouse when it started in 1.0.1
            self.readSent = True
            self.readOnItsOwn()

    @pyqtSlot(QDBusError, QDBusMessage)
    def onError(self, error, message):
        self.reportProblem("absent" if error.name() in ABSENT_ERRORS else error.name(), "Couldn't reach the battery service: " + error.name() + ": " + error.message())
        self.fail()

    @pyqtSlot(QDBusMessage)
    def onReadAllDone(self, message):
        self.readRetryTimer.stop()
        self.readWorks()

    @pyqtSlot(QDBusMessage)
    def onReadSilentDone(self, message):
        # a ReadAll still waiting to be asked again reads more than this one did, so only its own retry ends here
        if (self.retryMethod == READ_SILENT):
            self.readRetryTimer.stop()
        self.readWorks()

    def readWorks(self):
        # a printed read failure gets a line when it's over too, so the journal shows how long reads were turned away
        if (self.readProblems):
            self.readProblems.clear()
            printLine("Asked the battery service for a fresh reading again")

    @pyqtSlot(QDBusError, QDBusMessage)
    def onReadSilentFailed(self, error, message):
        # a 1.1.1 service doesn't have it, and a bus still on 1.1.1's policy turns it away, so the read goes out as a ReadAll
        if (error.name() in (serviceState.UNKNOWN_METHOD, serviceState.ACCESS_DENIED)):
            self.readAll(False)
            return
        if (error.name() == serviceState.READ_ALL_LIMITED):
            self.scheduleRetry(READ_SILENT)
            return
        self.reportReadProblem(error)

    @pyqtSlot(QDBusError, QDBusMessage)
    def onReadAllFailed(self, error, message):
        if (error.name() == serviceState.READ_ALL_LIMITED):
            # the account has a read again by the refill time
            self.scheduleRetry(READ_ALL)
            return
        self.reportReadProblem(error)

    def reportReadProblem(self, error):
        if (error.name() not in self.readProblems):
            self.readProblems.add(error.name())
            printLine("Couldn't ask the battery service for a fresh reading: " + error.name() + ": " + error.message())
        # a service that holds its name but doesn't answer shows only here, so GetState finds out and fails the same way when it doesn't answer either
        self.getState()

    @pyqtSlot(QDBusMessage)
    def onStateChanged(self, message):
        state = stateFrom(message)
        if (state is None):
            self.reportProblem("undecodable", "The battery service sent a state this version can't read")
            self.fail()
            return
        self.stateChanged.emit(state)

    def onOwnerChanged(self, name, oldOwner, newOwner):
        if (not newOwner):
            # a read waiting out the refill has no service to go to now, and would only fail and print a line about it
            self.readRetryTimer.stop()
            self.reportProblem("gone", "The battery service went away")
            self.stateChanged.emit(None)
            return
        self.retryTimer.stop()
        self.retryMs = RETRY_MS
        self.serviceRestarted.emit()
        self.getState()
