#!/usr/bin/env python3
import os
import signal
import sys
import time

from PyQt6.QtCore import QCoreApplication
from PyQt6.QtDBus import QDBusConnection

import dbusCalls
import serviceClient


def exportHistory(bus, folder, now):
    # gives back the exit code, printing the saved path or what went wrong
    try:
        path, handle, identity = serviceClient.openExport(folder, now)
    except OSError as error:
        print("Couldn't make the file to save the history in. " + (error.strerror or str(error)) + ".", file=sys.stderr)
        return 1
    try:
        message = serviceClient.exportMessage(handle)
    finally:
        os.close(handle)
    reply = dbusCalls.call(bus, message, serviceClient.EXPORT_TIMEOUT_MS)
    error = dbusCalls.failure(reply)
    if (error is not None):
        left = serviceClient.removeQuietly(path, identity)
        print(serviceClient.exportErrorText(error), file=sys.stderr)
        if (left is not None):
            print(serviceClient.leftBehindText(path, left), file=sys.stderr)
        return 1
    print("Saved the history to " + path)
    print("It shows when each mouse was used and charged, so send it only to someone you trust.")
    return 0


def main():
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    app = QCoreApplication.instance() or QCoreApplication(sys.argv[:1])
    return exportHistory(QDBusConnection.systemBus(), serviceClient.downloadsFolder(), time.time())


if (__name__ == "__main__"):
    sys.exit(main())
