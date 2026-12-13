import errno
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import hidpp
from tests.fakes.descriptors import BOLT_KEYBOARD_DESCRIPTOR, C54F_DESCRIPTOR, FF00_HIDPP_DESCRIPTOR, GENERIC_DESKTOP_DESCRIPTOR
from tests.fakes.fakeDevice import NAME, FakeDevice, deviceError, mouseHandler, receiverError, reply


class FindNodeTests(unittest.TestCase):
    def makeNode(self, root, name, hidId, descriptor, driver="hid-generic"):
        base = os.path.join(root, name, "device")
        os.makedirs(base)
        with open(os.path.join(base, "uevent"), "w") as f:
            f.write("DRIVER=" + driver + "\nHID_ID=" + hidId + "\nHID_NAME=Test\n")
        with open(os.path.join(base, "report_descriptor"), "wb") as f:
            f.write(bytes(descriptor))

    def testReadUevent(self):
        fields = hidpp.readUevent("DRIVER=hid-generic\nHID_ID=0003:0000046D:0000C54F\nnoise\n")
        self.assertEqual(fields, {"DRIVER": "hid-generic", "HID_ID": "0003:0000046D:0000C54F"})

    def testALaterLineCannotOverrideTheKernelsOwn(self):
        # HID_NAME holds the device's own product string, so a newline in it would otherwise add lines the kernel never wrote
        fields = hidpp.readUevent("DRIVER=hid-logitech-hidpp\nHID_ID=0003:00001234:00005678\nHID_NAME=x\nHID_ID=0003:0000046D:0000C54F\nDRIVER=hid-generic\n")
        self.assertEqual(fields["HID_ID"], "0003:00001234:00005678")
        self.assertEqual(fields["DRIVER"], "hid-logitech-hidpp")

    def testAForgedUeventDoesNotPassTheNodeCheck(self):
        forged = "DRIVER=hid-logitech-hidpp\nHID_ID=0003:00001234:00005678\nHID_NAME=x\nHID_ID=0003:0000046D:0000C54F\nDRIVER=hid-generic\n"
        self.assertFalse(hidpp.isHidppNode(forged, C54F_DESCRIPTOR))

    def testFindsEveryUsbLogitechHidppNodeOnHidGeneric(self):
        with tempfile.TemporaryDirectory() as root:
            self.makeNode(root, "hidraw2", "0003:0000046D:0000C54F", GENERIC_DESKTOP_DESCRIPTOR)
            self.makeNode(root, "hidraw4", "0003:0000046D:0000C54F", C54F_DESCRIPTOR)
            self.makeNode(root, "hidraw5", "0003:0000046D:0000C0A9", C54F_DESCRIPTOR)
            self.makeNode(root, "hidraw6", "0003:00001CA3:00000701", C54F_DESCRIPTOR)
            self.makeNode(root, "hidraw7", "0003:0000046D:0000C52B", C54F_DESCRIPTOR, driver="logitech-djreceiver")
            self.makeNode(root, "hidraw9", "0005:0000046D:0000B034", C54F_DESCRIPTOR)
            self.makeNode(root, "hidraw11", "0003:0000046D:0000C547", FF00_HIDPP_DESCRIPTOR)
            self.makeNode(root, "hidraw14", "0003:0000046D:0000C548", BOLT_KEYBOARD_DESCRIPTOR)
            self.makeNode(root, "hidraw16", "0003:0000046D:0000C548", FF00_HIDPP_DESCRIPTOR)
            self.assertEqual(hidpp.findHidppNodes(root, "/dev"), ["/dev/hidraw11", "/dev/hidraw16", "/dev/hidraw4", "/dev/hidraw5"])

    def testMissingDirectoryGivesNoNodes(self):
        self.assertEqual(hidpp.findHidppNodes("/nonexistent/hidraw", "/dev"), [])

    def findFailing(self, root, failures, unreadable):
        # each failure names a node and one of its sysfs files, so the read fails there and nowhere else
        realOpen = open

        def failingOpen(path, *args, **kwargs):
            parts = path.split(os.sep)
            error = failures.get((parts[-3], parts[-1]))
            if (error is not None):
                raise error
            return realOpen(path, *args, **kwargs)

        with mock.patch.object(hidpp, "open", failingOpen, create=True):
            return hidpp.findHidppNodes(root, "/dev", unreadable)

    def testAnEntryThatCantBeReadIsHandedBackApartFromTheNodes(self):
        with tempfile.TemporaryDirectory() as root:
            for name in ("hidraw4", "hidraw5", "hidraw6"):
                self.makeNode(root, name, "0003:0000046D:0000C54F", C54F_DESCRIPTOR)
            unreadable = {}
            failures = {("hidraw5", "report_descriptor"): OSError(errno.EMFILE, "Too many open files"), ("hidraw6", "uevent"): PermissionError(errno.EACCES, "Permission denied")}
            self.assertEqual(self.findFailing(root, failures, unreadable), ["/dev/hidraw4"])
        self.assertEqual({path: error.errno for path, error in unreadable.items()}, {"/dev/hidraw5": errno.EMFILE, "/dev/hidraw6": errno.EACCES})

    def testAnEntryThatWentAwayIsSkipped(self):
        # measured on kernfs, which sysfs is, by removing a cgroup: an open of a removed entry gives ENOENT, and a read of one opened before gives ENODEV
        with tempfile.TemporaryDirectory() as root:
            for name in ("hidraw4", "hidraw5", "hidraw6"):
                self.makeNode(root, name, "0003:0000046D:0000C54F", C54F_DESCRIPTOR)
            unreadable = {}
            failures = {("hidraw5", "uevent"): FileNotFoundError(errno.ENOENT, "No such file or directory"), ("hidraw6", "report_descriptor"): OSError(errno.ENODEV, "No such device")}
            self.assertEqual(self.findFailing(root, failures, unreadable), ["/dev/hidraw4"])
        self.assertEqual(unreadable, {})

    def testAnotherVendorsUnreadableDescriptorIsntRead(self):
        # a hardened setup may keep another device's descriptor from this account, which must not hold up the Logitech receiver beside it
        with tempfile.TemporaryDirectory() as root:
            self.makeNode(root, "hidraw4", "0003:0000046D:0000C54F", C54F_DESCRIPTOR)
            self.makeNode(root, "hidraw6", "0003:00001CA3:00000701", C54F_DESCRIPTOR)
            self.makeNode(root, "hidraw7", "0003:0000046D:0000C52B", C54F_DESCRIPTOR, driver="logitech-djreceiver")
            unreadable = {}
            failures = {("hidraw6", "report_descriptor"): PermissionError(errno.EACCES, "Permission denied"), ("hidraw7", "report_descriptor"): PermissionError(errno.EACCES, "Permission denied")}
            self.assertEqual(self.findFailing(root, failures, unreadable), ["/dev/hidraw4"])
        self.assertEqual(unreadable, {})

    def testACallerThatDoesntAskStillGetsTheNodesThatRead(self):
        with tempfile.TemporaryDirectory() as root:
            self.makeNode(root, "hidraw4", "0003:0000046D:0000C54F", C54F_DESCRIPTOR)
            self.makeNode(root, "hidraw5", "0003:0000046D:0000C54F", C54F_DESCRIPTOR)
            failures = {("hidraw5", "report_descriptor"): OSError(errno.EMFILE, "Too many open files")}
            self.assertEqual(self.findFailing(root, failures, None), ["/dev/hidraw4"])

    def testUeventWithABadByteStillMatches(self):
        with tempfile.TemporaryDirectory() as root:
            base = os.path.join(root, "hidraw4", "device")
            os.makedirs(base)
            with open(os.path.join(base, "uevent"), "wb") as f:
                f.write(b"DRIVER=hid-generic\nHID_ID=0003:0000046D:0000C54F\nHID_NAME=Test\xe9\n")
            with open(os.path.join(base, "report_descriptor"), "wb") as f:
                f.write(bytes(C54F_DESCRIPTOR))
            self.assertEqual(hidpp.findHidppNodes(root, "/dev"), ["/dev/hidraw4"])


class EstimateTests(unittest.TestCase):
    def testAPercentIsKept(self):
        self.assertEqual(hidpp.estimatedPercent(hidpp.BatteryReading(42, 0)), 42)

    def testALowOrCriticalLevelSitsAtItsWarning(self):
        self.assertEqual([hidpp.estimatedPercent(hidpp.BatteryReading(None, 0, level=level)) for level in ("critical", "low", "good", "full")], [5, 10, 70, 100])

    def testAVoltageFollowsTheKernelsCurve(self):
        # hid-logitech-hidpp's hidpp20_map_battery_capacity table, read from the kernel source on 2026-10-09
        self.assertEqual([hidpp.estimatedPercent(hidpp.BatteryReading(None, 0, millivolts=mv)) for mv in (4200, 4186, 4185, 3700, 3537, 3536, 3300)], [100, 100, 99, 15, 1, 0, 0])

    def testNothingToGoOnGivesNone(self):
        self.assertIsNone(hidpp.estimatedPercent(hidpp.BatteryReading(None, 0)))
        self.assertIsNone(hidpp.estimatedPercent(hidpp.BatteryReading(None, 0, level="unknown level")))


class RequestTests(unittest.TestCase):
    def setUp(self):
        self.device = None

    def tearDown(self):
        if (self.device is not None):
            self.device.close()

    def testRequestSendsLongReportAndReturnsParams(self):
        self.device = FakeDevice(mouseHandler())
        params = self.device.node().request(1, 0x00, 1, bytes([0, 0, 0xAA]))
        self.assertEqual(params[2], 0xAA)
        sent = self.device.requests[0]
        self.assertEqual(len(sent), 20)
        self.assertEqual(sent[:3], bytes([0x11, 1, 0x00]))
        self.assertEqual(sent[3] >> 4, 1)
        self.assertIn(sent[3] & 0x0F, range(0x08, 0x10))
        self.assertEqual(sent[4:], bytes([0, 0, 0xAA]).ljust(16, b"\x00"))

    def testLateReplyDoesNotAnswerTheNextRequest(self):
        # the first request times out, and its reply shows up during the second one
        def handle(request):
            if (len(self.device.requests) == 1):
                return []
            first = self.device.requests[0]
            return [reply(first, [99]), reply(request, [7])]

        self.device = FakeDevice(handle)
        node = self.device.node()
        self.assertIsNone(node.request(1, 0x00, 0, bytes([0x10, 0x04]), timeout=0.05))
        self.assertEqual(node.request(1, 0x00, 0, bytes([0x10, 0x04]))[0], 7)
        self.assertNotEqual(self.device.requests[0][3], self.device.requests[1][3])

    def testReceiverErrorReturnsNoneQuickly(self):
        self.device = FakeDevice(lambda request: [receiverError(request)])
        start = time.monotonic()
        self.assertIsNone(self.device.node().request(1, 0x00, 1))
        self.assertLess(time.monotonic() - start, 0.5)

    def testDeviceErrorReturnsNone(self):
        self.device = FakeDevice(lambda request: [deviceError(request)])
        self.assertIsNone(self.device.node().request(1, 0x05, 1))

    def testTimeoutReturnsNone(self):
        self.device = FakeDevice(lambda request: [])
        start = time.monotonic()
        self.assertIsNone(self.device.node().request(1, 0x00, 1, timeout=0.1))
        self.assertGreaterEqual(time.monotonic() - start, 0.09)

    def testReportDuringRequestGoesToEventHandler(self):
        event = bytes([0x11, 1, 5, 0x00, 42, 0x04, 0, 0]).ljust(20, b"\x00")
        self.device = FakeDevice(lambda request: [event, reply(request, [7])])
        events = []
        params = self.device.node(events.append).request(1, 0x03, 2)
        self.assertEqual(params[0], 7)
        self.assertEqual(events, [event])

    def testReadReportWithoutDataReturnsNone(self):
        self.device = FakeDevice(lambda request: [])
        os.set_blocking(self.device.appSide.fileno(), False)
        self.assertIsNone(self.device.node().readReport())

    def testAShortReportIsDropped(self):
        self.device = FakeDevice(lambda request: [bytes([0x11, 1, 0, request[3], 7]), reply(request, [9])])
        self.assertEqual(self.device.node().request(1, 0x00, 0, bytes([0x10, 0x04]))[0], 9)

    def testAReportWithAnUnknownIdIsDropped(self):
        self.device = FakeDevice(lambda request: [])
        os.set_blocking(self.device.appSide.fileno(), False)
        self.device.send(bytes([0x20, 1, 0, 0, 0, 0, 0]).ljust(15, b"\x00"))
        time.sleep(0.05)
        self.assertIsNone(self.device.node().readReport())

    def testALateErrorForAnEarlierRequestDoesntEndTheCurrentOne(self):
        # guards the featureIndex and funcSw match on errors in requestOutcome
        def handle(request):
            if (len(self.device.requests) == 1):
                return []
            first = self.device.requests[0]
            return [receiverError(first), reply(request, [7])]

        self.device = FakeDevice(handle)
        node = self.device.node()
        self.assertIsNone(node.request(1, 0x00, 0, bytes([0x10, 0x04]), timeout=0.05))
        self.assertEqual(node.request(1, 0x00, 0, bytes([0x10, 0x04]))[0], 7)

    def testTheSoftwareIdStartsAtARandomPoint(self):
        with mock.patch.object(hidpp.random, "randrange", return_value=5) as randrange:
            node = hidpp.HidppNode(-1)
        self.assertEqual((randrange.call_args.args, node.nextSwId()), ((len(hidpp.SW_IDS),), hidpp.SW_IDS[5]))


class DeviceTests(unittest.TestCase):
    def setUp(self):
        self.device = None

    def tearDown(self):
        if (self.device is not None):
            self.device.close()

    def testFeatureLookup(self):
        self.device = FakeDevice(mouseHandler())
        node = self.device.node()
        self.assertEqual(hidpp.getFeatureIndex(node, 1, hidpp.FEATURE_UNIFIED_BATTERY), 5)
        self.assertIsNone(hidpp.getFeatureIndex(node, 1, hidpp.FEATURE_BATTERY_VOLTAGE))

    def testNameIsReadInTwoChunks(self):
        self.device = FakeDevice(mouseHandler())
        self.assertEqual(hidpp.readName(self.device.node(), 1), "PRO X3 SUPERSTRIKE")
        chunkStarts = [r[4] for r in self.device.requests if r[2] == 2 and (r[3] >> 4) == 1]
        self.assertEqual(chunkStarts, [0, 16])

    def testADeviceDrippingNameChunksRunsOutOfChunksInsteadOfRequests(self):
        # a device that declares a long name and answers each chunk with a short report would otherwise drive one request per 3 bytes
        def dripping(request):
            if (request[2] == 2 and (request[3] >> 4) == 0):
                return [reply(request, [255])]
            if (request[2] == 2 and (request[3] >> 4) == 1):
                return [bytes([hidpp.SHORT_REPORT, request[1], request[2], request[3], 0x41, 0x42, 0x43])]
            return mouseHandler()(request)
        self.device = FakeDevice(dripping)
        hidpp.readName(self.device.node(), 1)
        chunks = [r for r in self.device.requests if r[2] == 2 and (r[3] >> 4) == 1]
        self.assertEqual(len(chunks), hidpp.NAME_CHUNKS)

    def testAnIdentifyGivesUpOnceItsBudgetIsSpent(self):
        self.device = FakeDevice(mouseHandler())
        spent = time.monotonic() - 1
        self.assertEqual(hidpp.identifySlot(self.device.node(), 1, spent), (hidpp.UNKNOWN, "the device type request got no answer in time"))

    def testASlowNameLeavesTheIdentifyItsBatteryReading(self):
        answer = mouseHandler()

        def slowName(request):
            if (request[2] == 2 and (request[3] >> 4) == 1):
                time.sleep(0.25)
            return answer(request)
        self.device = FakeDevice(slowName)
        outcome, found = hidpp.identifySlot(self.device.node(), 1, time.monotonic() + 0.4)
        self.assertEqual((outcome, found.reading, found.outcome), (hidpp.FOUND, hidpp.BatteryReading(81, 0, power=0), hidpp.ANSWER))

    def testAnIdentifyFindsTheWirelessStatusFeature(self):
        self.device = FakeDevice(mouseHandler(features={0x0003: 3, 0x0005: 2, 0x1004: 5, 0x1D4B: 23}))
        outcome, found = hidpp.identifySlot(self.device.node(), 1)
        self.assertEqual((outcome, found.wakeIndex, found.wakeAnswered), (hidpp.FOUND, 23, True))

    def testAMouseWithoutTheWirelessStatusFeatureHasNoWakeIndex(self):
        self.device = FakeDevice(mouseHandler())
        outcome, found = hidpp.identifySlot(self.device.node(), 1)
        self.assertEqual((outcome, found.wakeIndex, found.wakeAnswered), (hidpp.FOUND, None, True))

    def testAFailedWirelessStatusLookupStillFindsTheMouse(self):
        answer = mouseHandler(features={0x0003: 3, 0x0005: 2, 0x1004: 5, 0x1D4B: 23})

        def failWirelessLookup(request):
            if (request[2] == 0 and (request[3] >> 4) == 0 and ((request[4] << 8) | request[5]) == 0x1D4B):
                return [deviceError(request)]
            return answer(request)
        self.device = FakeDevice(failWirelessLookup)
        outcome, found = hidpp.identifySlot(self.device.node(), 1)
        self.assertEqual((outcome, found.wakeIndex, found.wakeAnswered, found.wakeAsked, found.name), (hidpp.FOUND, None, False, True, NAME.decode()))

    def testAWirelessStatusLookupWithNoAnswerIsNotAnAnswer(self):
        answer = mouseHandler(features={0x0003: 3, 0x0005: 2, 0x1004: 5, 0x1D4B: 23})

        def dropWirelessLookup(request):
            if (request[2] == 0 and (request[3] >> 4) == 0 and ((request[4] << 8) | request[5]) == 0x1D4B):
                return []
            return answer(request)
        self.device = FakeDevice(dropWirelessLookup)
        with mock.patch.object(hidpp, "REQUEST_TIMEOUT", 0.1):
            outcome, found = hidpp.identifySlot(self.device.node(), 1)
        self.assertEqual((outcome, found.wakeIndex, found.wakeAnswered, found.wakeAsked), (hidpp.FOUND, None, False, True))

    def testAnIdentifyOutOfBudgetAfterItsBatteryReadHasNoWakeAnswer(self):
        answer = mouseHandler(features={0x0003: 3, 0x0005: 2, 0x1004: 5, 0x1D4B: 23})

        def dropBatteryRead(request):
            if (request[2] == 5 and (request[3] >> 4) == 1):
                return []
            return answer(request)
        self.device = FakeDevice(dropBatteryRead)
        outcome, found = hidpp.identifySlot(self.device.node(), 1, time.monotonic() + 0.3)
        self.assertEqual((outcome, found.outcome, found.wakeIndex, found.wakeAnswered, found.wakeAsked), (hidpp.FOUND, hidpp.ERROR, None, False, False))

    def testAUnifiedReadingKeepsItsPowerByte(self):
        self.device = FakeDevice(mouseHandler(answers={(5, 0): [0x0F, 0x02], (5, 1): [22, 0x02, 1, 2]}))
        feature = hidpp.BatteryFeature(1, hidpp.FEATURE_UNIFIED_BATTERY, 5, True)
        self.assertEqual(hidpp.readBattery(self.device.node(), feature), (hidpp.ANSWER, hidpp.BatteryReading(22, 1, power=2)))

    def testASearchWithItsBudgetSpentLeavesAnsweringSlotsUnknown(self):
        self.device = FakeDevice(mouseHandler())
        result = hidpp.searchNode(self.device.node(), pingTimeout=0.05, deadline=time.monotonic() - 1)
        self.assertEqual((result.mice, result.unknown), ((), frozenset({1})))
        self.assertEqual([request for request in self.device.requests if request[2] != 0 or (request[3] >> 4) != 1], [])

    def testAnIdentifyWhoseBudgetRunsOutAtTheBatteryFindsTheMouseWithoutAReading(self):
        answer = mouseHandler()

        def slowInfoAndBattery(request):
            if ((request[2], request[3] >> 4) in ((3, 0), (5, 1))):
                time.sleep(0.3)
            return answer(request)
        self.device = FakeDevice(slowInfoAndBattery)
        # the unit id takes most of the budget, so the battery read times out on the budget instead of the mouse going quiet
        outcome, found = hidpp.identifySlot(self.device.node(), 1, time.monotonic() + 0.45)
        self.assertEqual((outcome, found.unitId, found.reading, found.outcome), (hidpp.FOUND, "02bc524c", None, hidpp.ERROR))

    def testARequestWithItsBudgetSpentSendsNothing(self):
        self.device = FakeDevice(mouseHandler())
        self.assertEqual(self.device.node().requestOutcome(1, 0, 0, bytes([0x10, 0x04]), timeout=-0.5), (hidpp.TIMEOUT, None))
        time.sleep(0.05)
        self.assertEqual(self.device.requests, [])

    def testAShortDeviceInfoReplyGivesNoUnitIdInsteadOfATruncatedOne(self):
        def shortInfo(request):
            if (request[2] == 3 and (request[3] >> 4) == 0):
                return [bytes([hidpp.SHORT_REPORT, request[1], request[2], request[3], 0x07, 0xAB, 0xCD])]
            return mouseHandler()(request)
        self.device = FakeDevice(shortInfo)
        self.assertEqual(hidpp.readUnitId(self.device.node(), 1), (hidpp.ANSWER, None))

    def testFindsUnifiedBatteryOnReceiverSlot(self):
        self.device = FakeDevice(mouseHandler())
        self.assertEqual(hidpp.findBattery(self.device.node(), 1), (hidpp.ANSWER, hidpp.BatteryFeature(1, hidpp.FEATURE_UNIFIED_BATTERY, 5, True)))

    def testFindsMouseOnCable(self):
        self.device = FakeDevice(mouseHandler(slot=0xFF))
        self.assertEqual(hidpp.searchNode(self.device.node(), pingTimeout=0.02).mice[0].slot, 0xFF)

    def testNothingAnsweringGivesNone(self):
        self.device = FakeDevice(lambda request: [])
        self.assertEqual(hidpp.searchNode(self.device.node(), pingTimeout=0.02).mice, ())

    def testUnifiedBatteryReading(self):
        self.device = FakeDevice(mouseHandler())
        feature = hidpp.BatteryFeature(1, hidpp.FEATURE_UNIFIED_BATTERY, 5, True)
        self.assertEqual(hidpp.readBattery(self.device.node(), feature), (hidpp.ANSWER, hidpp.BatteryReading(81, 0, power=0)))

    def testUnifiedBatteryWithoutPercent(self):
        answers = {(5, 0): [0x0F, 0x00], (5, 1): [0, 0x04, 1, 1]}
        self.device = FakeDevice(mouseHandler(answers=answers))
        node = self.device.node()
        kind, feature = hidpp.findBattery(node, 1)
        self.assertFalse(feature.hasPercent)
        self.assertEqual(hidpp.readBattery(node, feature), (hidpp.ANSWER, hidpp.BatteryReading(None, 1, level="good", power=1)))

    def testBatteryStatusFeature(self):
        self.device = FakeDevice(mouseHandler(features={0x0005: 2, 0x1000: 6}, answers={(6, 0): [55, 50, 1]}))
        node = self.device.node()
        kind, feature = hidpp.findBattery(node, 1)
        self.assertEqual(feature, hidpp.BatteryFeature(1, hidpp.FEATURE_BATTERY_STATUS, 6, True))
        self.assertEqual(hidpp.readBattery(node, feature), (hidpp.ANSWER, hidpp.BatteryReading(55, 1)))

    def testBatteryStatusLevelZeroIsOnlyAReadingWhileDischarging(self):
        answers = {}
        self.device = FakeDevice(mouseHandler(features={0x0005: 2, 0x1000: 6}, answers=answers))
        node = self.device.node()
        feature = hidpp.BatteryFeature(1, hidpp.FEATURE_BATTERY_STATUS, 6, True)
        for status, expected in ((1, hidpp.BatteryReading(None, 1)), (3, hidpp.BatteryReading(100, 3)), (0, hidpp.BatteryReading(0, 0))):
            with self.subTest(status=status):
                answers[(6, 0)] = [0, 0, status]
                self.assertEqual(hidpp.readBattery(node, feature), (hidpp.ANSWER, expected))

    def testAReceiverErrorMeansTheDeviceIsUnreachable(self):
        self.device = FakeDevice(lambda request: [receiverError(request)])
        feature = hidpp.BatteryFeature(1, hidpp.FEATURE_UNIFIED_BATTERY, 5, True)
        self.assertEqual(hidpp.readBattery(self.device.node(), feature), (hidpp.UNREACHABLE, None))

    def testABusyReceiverIsAnErrorFromAnAwakeDevice(self):
        self.device = FakeDevice(lambda request: [receiverError(request, code=hidpp.BUSY_ERROR)])
        feature = hidpp.BatteryFeature(1, hidpp.FEATURE_UNIFIED_BATTERY, 5, True)
        self.assertEqual(hidpp.readBattery(self.device.node(), feature), (hidpp.ERROR, None))

    def testAControlCharacterNameReadsClean(self):
        self.device = FakeDevice(mouseHandler(name=b"A\x1b[2J&<B\x07"))
        self.assertEqual(hidpp.readName(self.device.node(), 1), "A[2J&<B")


def pingOnly(slot=1):
    def handle(request):
        if (request[1] == slot and request[2] == 0 and (request[3] >> 4) == 1):
            return [reply(request, [4, 2, request[6]])]
        return []

    return handle


class SearchTests(unittest.TestCase):
    def setUp(self):
        self.device = None
        self.patch = mock.patch.object(hidpp, "REQUEST_TIMEOUT", 0.05)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        if (self.device is not None):
            self.device.close()

    def testRequestOutcomeKinds(self):
        self.device = FakeDevice(mouseHandler())
        node = self.device.node()
        self.assertEqual(node.requestOutcome(1, 0x00, 0, bytes([0x10, 0x04]))[0], hidpp.ANSWER)
        self.assertEqual(node.requestOutcome(1, 0x09, 1), (hidpp.ERROR, None))
        self.assertEqual(node.requestOutcome(2, 0x00, 0), (hidpp.TIMEOUT, None))
        unreachable = FakeDevice(lambda request: [receiverError(request)])
        self.addCleanup(unreachable.close)
        self.assertEqual(unreachable.node().requestOutcome(1, 0x00, 0), (hidpp.UNREACHABLE, None))

    def testAStoppedNodeSendsNothing(self):
        self.device = FakeDevice(mouseHandler())
        node = self.device.node()
        node.stopEvent = threading.Event()
        node.stopEvent.set()
        self.assertEqual((node.requestOutcome(1, 0x00, 0, bytes([0x10, 0x04])), hidpp.pingSlots(node)), ((hidpp.TIMEOUT, None), []))
        self.assertEqual(self.device.requests, [])

    def testLookupFeatureOutcomes(self):
        self.device = FakeDevice(mouseHandler())
        node = self.device.node()
        self.assertEqual(hidpp.lookupFeature(node, 1, hidpp.FEATURE_UNIFIED_BATTERY), (hidpp.ANSWER, 5))
        self.assertEqual(hidpp.lookupFeature(node, 1, hidpp.FEATURE_BATTERY_VOLTAGE), (hidpp.ANSWER, 0))
        self.assertEqual(hidpp.lookupFeature(node, 3, hidpp.FEATURE_NAME), (hidpp.TIMEOUT, None))

    def testPingSlotsCollectsAnswers(self):
        self.device = FakeDevice(mouseHandler())
        self.assertEqual(hidpp.pingSlots(self.device.node(), timeout=0.05), [1])

    def testPingSlotsSendsEveryPingBeforeWaiting(self):
        # answers arrive only once the seventh ping is in, which a ping at a time loop never sees
        mouse = mouseHandler()

        def handle(request):
            if (len(self.device.requests) < 7):
                return []
            return [answer for sent in self.device.requests for answer in mouse(sent)]

        self.device = FakeDevice(handle)
        self.assertEqual(hidpp.pingSlots(self.device.node(), timeout=0.3), [1])

    def testErrorRepliesMeanNoDevice(self):
        self.device = FakeDevice(lambda request: [receiverError(request)])
        start = time.monotonic()
        self.assertEqual(hidpp.pingSlots(self.device.node(), timeout=1.0), [])
        self.assertLess(time.monotonic() - start, 0.5)

    def testABusySlotIsLeftUnknownForTheFollowUpSearch(self):
        self.device = FakeDevice(lambda request: [receiverError(request, code=hidpp.BUSY_ERROR if request[1] == 1 else 0x09)])
        result = hidpp.searchNode(self.device.node(), pingTimeout=0.05)
        self.assertEqual((result.mice, result.unknown, result.busy, result.reasons), ((), frozenset({1}), frozenset({1}), ((1, "the receiver was busy when it was pinged"),)))

    def testSearchFindsTheMouse(self):
        self.device = FakeDevice(mouseHandler())
        before = time.monotonic()
        result = hidpp.searchNode(self.device.node(), pingTimeout=0.05)
        feature = hidpp.BatteryFeature(1, hidpp.FEATURE_UNIFIED_BATTERY, 5, True)
        self.assertEqual(result.mice, (hidpp.FoundMouse(1, "02bc524c", NAME.decode(), feature, hidpp.BatteryReading(81, 0, power=0), readAt=mock.ANY, wakeAnswered=True, wakeAsked=True),))
        self.assertTrue(before < result.mice[0].readAt < time.monotonic())
        self.assertEqual((result.skipped, result.unknown), (frozenset(), frozenset()))

    def testSearchSkipsAKeyboard(self):
        self.device = FakeDevice(mouseHandler(kind=0))
        result = hidpp.searchNode(self.device.node(), pingTimeout=0.05)
        self.assertEqual((result.mice, result.skipped), ((), frozenset({1})))

    def testSearchSkipsADeviceWithoutBattery(self):
        self.device = FakeDevice(mouseHandler(features={0x0003: 3, 0x0005: 2}))
        self.assertEqual(hidpp.searchNode(self.device.node(), pingTimeout=0.05).skipped, frozenset({1}))

    def testSkippedSlotsAreNotPinged(self):
        self.device = FakeDevice(mouseHandler())
        result = hidpp.searchNode(self.device.node(), skipped=frozenset({1}), pingTimeout=0.05)
        self.assertEqual(result.mice, ())
        self.assertFalse(any(sent[1] == 1 for sent in self.device.requests))

    def testTimeoutLeavesTheSlotUnknown(self):
        self.device = FakeDevice(pingOnly())
        result = hidpp.searchNode(self.device.node(), pingTimeout=0.05)
        self.assertEqual((result.mice, result.skipped, result.unknown), ((), frozenset(), frozenset({1})))

    def testErrorReplyLeavesTheSlotUnknown(self):
        answers = {}

        def handle(request):
            if (request[2] == 0 and (request[3] >> 4) == 0):
                return [deviceError(request)]
            return mouseHandler(answers=answers)(request)

        self.device = FakeDevice(handle)
        result = hidpp.searchNode(self.device.node(), pingTimeout=0.05)
        self.assertEqual((result.unknown, result.reasons), (frozenset({1}), ((1, "the device type request answered with error 0x05"),)))

    def testAnUnknownSlotSaysWhichRequestFailedAndHow(self):
        # each case fails one feature lookup, so the identify gets that far and stops there
        cases = [
            (hidpp.FEATURE_UNIFIED_BATTERY, lambda request: [receiverError(request)], "the receiver couldn't reach the device for the battery feature request (error 0x09)"),
            (hidpp.FEATURE_DEVICE_INFO, lambda request: [], "the unit id request got no answer in time"),
        ]
        for featureId, answer, text in cases:
            mouse = mouseHandler()

            def handle(request, featureId=featureId, answer=answer):
                if (request[2] == 0 and (request[3] >> 4) == 0 and ((request[4] << 8) | request[5]) == featureId):
                    return answer(request)
                return mouse(request)

            device = FakeDevice(handle)
            self.addCleanup(device.close)
            self.assertEqual(hidpp.identifySlot(device.node(), 1), (hidpp.UNKNOWN, text))

    def testMissingDeviceInformationGivesNoUnitId(self):
        self.device = FakeDevice(mouseHandler(features={0x0005: 2, 0x1004: 5}))
        self.assertIsNone(hidpp.searchNode(self.device.node(), pingTimeout=0.05).mice[0].unitId)

    def testZeroUnitIdIsNone(self):
        self.device = FakeDevice(mouseHandler(unitId=bytes(4)))
        self.assertIsNone(hidpp.searchNode(self.device.node(), pingTimeout=0.05).mice[0].unitId)

    def testReportDuringASearchGoesToTheEventHandler(self):
        event = bytes([0x11, 2, 9, 0x00, 1, 2, 3]).ljust(20, b"\x00")
        mouse = mouseHandler()
        self.device = FakeDevice(lambda request: [event] + mouse(request) if request[1] == 1 and request[2] == 0 else mouse(request))
        events = []
        hidpp.searchNode(self.device.node(events.append), pingTimeout=0.05)
        self.assertIn(event, events)


class EventTests(unittest.TestCase):
    feature = hidpp.BatteryFeature(1, hidpp.FEATURE_UNIFIED_BATTERY, 5, True)

    def testAShortBatteryEventHasNoPowerByte(self):
        # a short report is 7 bytes, so its three parameter bytes stop before byte 3
        report = bytes([0x10, 1, 5, 0x00, 64, 0x04, 1])
        self.assertEqual(hidpp.parseEvent(report, self.feature), (hidpp.EVENT_BATTERY, hidpp.BatteryReading(64, 1, power=None)))

    def testAWirelessStatusEventIsAWake(self):
        report = bytes([0x11, 1, 23, 0x00, 1, 1, 1]).ljust(20, b"\x00")
        self.assertEqual(hidpp.parseEvent(report, self.feature, 23), (hidpp.EVENT_WAKE, None))

    def testAWirelessStatusEventWithoutAKnownIndexIsAnotherEvent(self):
        report = bytes([0x11, 1, 23, 0x00, 1, 1, 1]).ljust(20, b"\x00")
        self.assertEqual(hidpp.parseEvent(report, self.feature), (hidpp.EVENT_OTHER, None))

    def testAReplyOnTheWirelessStatusIndexIsntAWake(self):
        report = bytes([0x11, 1, 23, 0x09, 1, 1, 1]).ljust(20, b"\x00")
        self.assertEqual(hidpp.parseEvent(report, self.feature, 23), (hidpp.EVENT_NONE, None))

    def testBatteryEvent(self):
        report = bytes([0x11, 1, 5, 0x00, 64, 0x04, 1, 1]).ljust(20, b"\x00")
        self.assertEqual(hidpp.parseEvent(report, self.feature), (hidpp.EVENT_BATTERY, hidpp.BatteryReading(64, 1, power=1)))

    def testVoltageEvent(self):
        feature = hidpp.BatteryFeature(1, hidpp.FEATURE_BATTERY_VOLTAGE, 7, False)
        report = bytes([0x11, 1, 7, 0x00, 0x0F, 0x3C, 0x80]).ljust(20, b"\x00")
        self.assertEqual(hidpp.parseEvent(report, feature), (hidpp.EVENT_BATTERY, hidpp.BatteryReading(None, hidpp.CHARGING_CHARGING, 3900)))

    def testLinkDownAndUp(self):
        down = bytes([0x10, 1, 0x41, 0x10, 0x40, 0x00, 0x00])
        up = bytes([0x10, 1, 0x41, 0x10, 0x00, 0x00, 0x00])
        self.assertEqual(hidpp.parseEvent(down, self.feature), (hidpp.EVENT_LINK_DOWN, None))
        self.assertEqual(hidpp.parseEvent(up, self.feature), (hidpp.EVENT_LINK_UP, None))

    def testOtherSlotIsIgnored(self):
        report = bytes([0x11, 2, 5, 0x00, 64, 0x04, 1, 1]).ljust(20, b"\x00")
        self.assertEqual(hidpp.parseEvent(report, self.feature), (hidpp.EVENT_NONE, None))

    def testRepliesAndErrorsAreIgnored(self):
        lateReply = bytes([0x11, 1, 5, 0x1B, 81, 0x04, 0, 0]).ljust(20, b"\x00")
        otherProgramReply = bytes([0x11, 1, 5, 0x1C, 81, 0x04, 0, 0]).ljust(20, b"\x00")
        lateError = bytes([0x10, 1, 0x8F, 5, 0x1B, 0x09, 0x00])
        self.assertEqual(hidpp.parseEvent(lateReply, self.feature), (hidpp.EVENT_NONE, None))
        self.assertEqual(hidpp.parseEvent(otherProgramReply, self.feature), (hidpp.EVENT_NONE, None))
        self.assertEqual(hidpp.parseEvent(lateError, self.feature), (hidpp.EVENT_NONE, None))

    def testIsReply(self):
        self.assertTrue(hidpp.isReply(bytes([0x11, 1, 5, 0x1B, 81, 0x04, 0, 0])))
        self.assertTrue(hidpp.isReply(bytes([0x10, 0xFF, 0x8F, 0, 0x1A, 0x09, 0x00])))
        self.assertFalse(hidpp.isReply(bytes([0x11, 1, 5, 0x00, 64, 0x04, 1, 1])))
        self.assertFalse(hidpp.isReply(bytes([0x10, 1, 0x41, 0x1C, 0x40, 0x00, 0x00])))
        self.assertFalse(hidpp.isReply(bytes([0x10, 1])))

    def testRegisterRepliesAndTheirErrorsAreRepliesWhateverTheAddress(self):
        # HID++ 1.0 register access has no software id, so byte 3 is the register address, and 0x00 or 0xF0 would look like an event's
        for subId in (0x80, 0x81, 0x82, 0x83):
            for address in (0x00, 0xF0, 0x02):
                with self.subTest(subId=subId, address=address):
                    self.assertTrue(hidpp.isReply(bytes([0x10, 0xFF, subId, address, 0x00, 0x00, 0x00])))
                    self.assertTrue(hidpp.isReply(bytes([0x10, 0xFF, 0x8F, subId, address, 0x02, 0x00])))
        self.assertTrue(hidpp.isReply(bytes([0x11, 0xFF, 0x83, 0xB5, 0x20, 0x00, 0x00]).ljust(20, b"\x00")))
        # a feature event from an index outside the register sub ids is still an event
        self.assertFalse(hidpp.isReply(bytes([0x11, 0xFF, 0x7F, 0x00, 1, 2, 3]).ljust(20, b"\x00")))
        self.assertFalse(hidpp.isReply(bytes([0x11, 0xFF, 0x84, 0x00, 1, 2, 3]).ljust(20, b"\x00")))

    def testBatteryStatusEvent(self):
        feature = hidpp.BatteryFeature(1, hidpp.FEATURE_BATTERY_STATUS, 6, True)
        report = bytes([0x11, 1, 6, 0x00, 55, 50, 1]).ljust(20, b"\x00")
        self.assertEqual(hidpp.parseEvent(report, feature), (hidpp.EVENT_BATTERY, hidpp.BatteryReading(55, 1)))

    def testBatteryStatusEventWithLevelZero(self):
        feature = hidpp.BatteryFeature(1, hidpp.FEATURE_BATTERY_STATUS, 6, True)
        for status, expected in ((1, hidpp.BatteryReading(None, 1)), (3, hidpp.BatteryReading(100, 3)), (0, hidpp.BatteryReading(0, 0))):
            with self.subTest(status=status):
                report = bytes([0x11, 1, 6, 0x00, 0, 0, status]).ljust(20, b"\x00")
                self.assertEqual(hidpp.parseEvent(report, feature), (hidpp.EVENT_BATTERY, expected))

    def testUnknownReportFromMouseIsOther(self):
        report = bytes([0x11, 1, 9, 0x10, 1, 2, 3]).ljust(20, b"\x00")
        self.assertEqual(hidpp.parseEvent(report, self.feature), (hidpp.EVENT_OTHER, None))


class TextTests(unittest.TestCase):
    def testUnifiedLevelNames(self):
        names = {flags: hidpp.unifiedLevelName(flags) for flags in (0x01, 0x02, 0x04, 0x08, 0x0C, 0x00)}
        self.assertEqual(names, {0x01: "critical", 0x02: "low", 0x04: "good", 0x08: "full", 0x0C: "full", 0x00: None})

    def testCleanText(self):
        self.assertEqual(hidpp.cleanText(" PRO\x00 X3\x1b[31m\n"), "PRO X3[31m")
        self.assertIsNone(hidpp.cleanText(None))

    def testCleanTextDropsLineAndParagraphSeparators(self):
        # a host that breaks lines at these would show a fake line in the tooltip or a notice
        self.assertEqual(hidpp.cleanText("MX\u2028PRO X3, 100%\u2029"), "MXPRO X3, 100%")

    def testVoltageChargeStatesFollowTheKernel(self):
        states = {flags: hidpp.voltageCharging(flags) for flags in (0x00, 0x80, 0x81, 0x82, 0x83, 0x87)}
        self.assertEqual(states, {0x00: hidpp.CHARGING_DISCHARGING, 0x80: hidpp.CHARGING_CHARGING, 0x81: hidpp.CHARGING_FULL, 0x82: hidpp.CHARGING_PENDING, 0x83: hidpp.CHARGING_UNKNOWN, 0x87: hidpp.CHARGING_UNKNOWN})

    def testDescribeReading(self):
        self.assertEqual(hidpp.describeReading(hidpp.BatteryReading(81, 0)), "81%, discharging")
        self.assertEqual(hidpp.describeReading(hidpp.BatteryReading(None, 1, 3900)), "3900 mV, charging")
        self.assertEqual(hidpp.levelText(hidpp.BatteryReading(None, 0)), "unknown level")
        self.assertEqual(hidpp.chargingName(9), "status 9")


if (__name__ == "__main__"):
    unittest.main()
