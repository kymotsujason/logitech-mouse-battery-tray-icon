import math
import time

from PyQt6.QtCore import QPointF, QRectF, Qt, QVariantAnimation
from PyQt6.QtGui import QBrush, QColor, QFont, QFontMetricsF, QLinearGradient, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import QWidget

import glass
import hidpp
import icon
import mice

RANGE_TITLES = {"day": "Battery Level, Last 24 Hours", "week": "Battery Level, Last 7 Days", "month": "Battery Level, Last 30 Days", "halfYear": "Battery Level, Last 6 Months", "year": "Battery Level, Last Year", "all": "Battery Level, All Time"}
RANGE_EMPTY = {"day": "No readings in the last 24 hours", "week": "No readings in the last 7 days", "month": "No readings in the last 30 days", "halfYear": "No readings in the last 6 months", "year": "No readings in the last year", "all": "No readings yet"}
# a bar is the level at its slot's end, or on the month range the peak of a charge in its slot, so a range whose readings each end in a gap with no charge to peak has readings but no bar
RANGE_UNKNOWN = {"day": "No level known in the last 24 hours, since the readings end in a gap", "week": "No level known in the last 7 days, since the readings end in a gap", "month": "No level known in the last 30 days, since the readings end in a gap", "halfYear": "No level known in the last 6 months, since the readings end in a gap", "year": "No level known in the last year, since the readings end in a gap", "all": "No level known yet, since the readings end in a gap"}
# the same slot lengths as history.LEVEL_RANGES, where None is a calendar month
RANGE_SECONDS = {"day": 30 * 60, "week": 2 * 60 * 60, "month": 12 * 60 * 60, "halfYear": 7 * 24 * 60 * 60, "year": 7 * 24 * 60 * 60, "all": None}
SPAN_RANGES = ("halfYear", "year", "all")
LABEL_SPACING = {"day": 40, "week": 40, "month": 64, "halfYear": 36, "year": 36, "all": 36}
LEVEL_EMPTY = RANGE_EMPTY["week"]
MAX_BAR_WIDTH = 24
BAR_RADIUS = 4
BAR_BOTTOM_ALPHA = 0.55
# a bar filled in across a stretch nothing watched is drawn this much fainter than a measured one
ESTIMATED_ALPHA = 0.35
DOT_RADIUS = 4
DOT_RING = 2
DOT_RISE = 8
MAX_TICKS = 5
TICK_ROOM = 1.1
TICK_STEPS = (1, 2, 2.5, 5)
# the ring around a dot is the panel's own color, which the glass only approximates
PANEL_COLORS = {True: "#1C1F22", False: "#F2F3F5"}
MIN_BAR_HEIGHT = 3
BAR_GAP = 2.0
RANGE_ROOM = 10
HOURS_EMPTY = "No measured drain yet"
CHARGING_EMPTY = "No measured charges yet"
LEVEL_HEIGHTS = hidpp.LEVEL_HEIGHTS
LABEL_SIZE = 10
TITLE_SIZE = 12
AXIS_WIDTH = 44
TOP = 30
BOTTOM = 24
MONTH_LABEL_WIDTH = 40


def niceTicks(top):
    # the smallest round step that covers the top with room to spare in five ticks or fewer, counting the zero
    limit = (top if top > 0 else 1) * TICK_ROOM
    for exponent in range(-9, 10):
        for factor in TICK_STEPS:
            step = factor * 10 ** exponent
            count = math.ceil(round(limit / step, 9))
            if (count + 1 <= MAX_TICKS):
                return [round(index * step, 9) for index in range(count + 1)]
    return [0, limit]


def tickText(value):
    return str(int(value)) if value == int(value) else str(value)


def font(size, weight=QFont.Weight.Normal):
    chosen = QFont()
    chosen.setPixelSize(size)
    chosen.setWeight(weight)
    return chosen


def labeledMonths(places):
    # walked from the latest month, so the newest one always has its name
    picked = []
    for index in reversed(range(len(places))):
        if (not picked or places[picked[-1]] - places[index] >= MONTH_LABEL_WIDTH):
            picked.append(index)
    return list(reversed(picked))


def latestText(value, unit, month, now):
    # the service groups the figures by UTC month, so this month is the UTC one too
    if (month == time.strftime("%Y-%m", time.gmtime(now))):
        return str(round(value)) + " " + unit + ", this month"
    named = time.strptime(month, "%Y-%m")
    return str(round(value)) + " " + unit + ", " + mice.MONTH_NAMES[named.tm_mon - 1] + " " + str(named.tm_year)


def slotValue(slot):
    endAt, percent, level, millivolts, charged = slot
    if (percent is not None):
        return percent
    if (level is not None):
        return LEVEL_HEIGHTS.get(level)
    return millivolts


class Chart(QWidget):
    def __init__(self, title, parent=None):
        super().__init__(parent)
        self.title = title
        # the chart is painted, so its title is its name for a screen reader
        self.setAccessibleName(title)
        self.theme = glass.DARK
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

    def setTheme(self, theme):
        self.theme = theme
        self.update()

    def describe(self):
        # the bars, the lines, and their messages are painted, so a screen reader gets what the chart shows from here
        self.setAccessibleDescription(self.summary())

    def area(self):
        return QRectF(16, TOP, self.width() - 32 - self.axisWidth(), self.height() - TOP - BOTTOM)

    def axisWidth(self):
        return AXIS_WIDTH

    def paintDot(self, painter, center, color):
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(PANEL_COLORS[self.theme.dark]))
        painter.drawEllipse(center, DOT_RADIUS + DOT_RING, DOT_RADIUS + DOT_RING)
        painter.setBrush(color)
        painter.drawEllipse(center, DOT_RADIUS, DOT_RADIUS)

    def paintTitle(self, painter):
        painter.setFont(font(TITLE_SIZE, QFont.Weight.Medium))
        painter.setPen(QColor(self.theme.secondary))
        painter.drawText(QRectF(16, 6, self.width() - 32, 20), int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), self.title)

    def paintEmpty(self, painter, text):
        painter.setFont(font(13))
        painter.setPen(QColor(self.theme.secondary))
        painter.drawText(QRectF(0, 0, self.width(), self.height()), int(Qt.AlignmentFlag.AlignCenter), text)

    def paintGrid(self, painter, area, labels):
        for index, label in enumerate(labels):
            y = area.y() + area.height() * index / max(1, len(labels) - 1)
            painter.setPen(QPen(glass.rgba(self.theme.grid), 1))
            painter.drawLine(QPointF(area.x(), y), QPointF(area.right(), y))
            painter.setFont(font(LABEL_SIZE))
            painter.setPen(QColor(self.theme.secondary))
            painter.drawText(QRectF(area.right() + 8, y - 8, self.axisWidth(), 16), int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), label)


class LevelChart(Chart):
    def __init__(self, parent=None):
        super().__init__(RANGE_TITLES["week"], parent)
        self.slots = []
        self.estimated = set()
        self.voltage = False
        self.rough = False
        self.rangeName = "week"
        self.message = None
        self.readings = False
        self.hover = None
        self.morphMs = 0
        self.fromRects = None
        self.morphProgress = 1.0
        self.morph = QVariantAnimation(self)
        self.morph.setEasingCurve(glass.easeOut())
        self.morph.setStartValue(0.0)
        self.morph.setEndValue(1.0)
        self.morph.valueChanged.connect(self.onMorphStep)
        self.setMouseTracking(True)
        self.describe()

    def onMorphStep(self, value):
        self.morphProgress = value
        self.update()

    def shownRect(self, index):
        target = self.barRect(index)
        if (target is None or self.fromRects is None or self.morphProgress >= 1.0):
            return target
        start = self.fromRects[index]
        if (start is None):
            start = QRectF(target.x(), target.bottom(), target.width(), 0.0)
        p = self.morphProgress
        return QRectF(start.x() + (target.x() - start.x()) * p, start.y() + (target.y() - start.y()) * p, start.width() + (target.width() - start.width()) * p, start.height() + (target.height() - start.height()) * p)

    def setSlots(self, slots, voltage=False, rangeName="week", message=None, rough=False, growMs=0, estimated=(), readings=False):
        # a mouse found with no live reading says nothing about its unit, so floor bars that hold only millivolts are drawn on a voltage axis
        if (not voltage and not rough and rangeName not in SPAN_RANGES and all(len(slot) == 5 and slot[1] is None and slot[2] is None for slot in slots) and any(slot[3] is not None for slot in slots)):
            voltage = True
        estimated = {index for index in estimated if isinstance(index, int) and 0 <= index < len(slots)}
        # every state change sets the slots again, so the bar under the pointer keeps its readout until the range changes, a message takes the bars' place, or the bar is gone
        if (rangeName != self.rangeName or message is not None or (self.hover is not None and self.hover >= len(slots))):
            self.hover = None
        if (self.isVisible() and rangeName == self.rangeName and message is None and self.message is None and slots == self.slots and voltage == self.voltage and rough == self.rough):
            # nothing else changed, so a morph still running carries on
            self.estimated = estimated
            self.readings = readings
            self.describe()
            self.update()
            return
        # every slot edge follows the reply's own moment, so once they've moved half a slot each bar would morph towards its neighbor's old height
        shifted = len(slots) > 1 and len(self.slots) > 1 and abs(slots[-1][0] - self.slots[-1][0]) * 2 >= self.slots[-1][0] - self.slots[-2][0]
        grows = growMs > 0 and self.isVisible() and message is None
        morphs = not grows and self.morphMs > 0 and self.isVisible() and rangeName == self.rangeName and message is None and self.message is None and len(slots) == len(self.slots) and slots != self.slots and not shifted
        # taken before the slots change, so a morph in progress carries on from what's drawn, while a bar with no start grows from its bottom
        rects = [None] * len(slots) if grows else [self.shownRect(index) for index in range(len(self.slots))] if morphs else None
        self.morph.stop()
        self.slots = slots
        self.estimated = estimated
        self.voltage = voltage
        self.rough = rough
        self.rangeName = rangeName
        self.title = RANGE_TITLES[rangeName]
        self.setAccessibleName(self.title)
        # message stands in for the bars while a range loads or can't be read
        self.message = message
        # whether the range holds readings when no bar is known, which a service from before it doesn't say
        self.readings = readings
        self.describe()
        self.fromRects = rects
        self.morphProgress = 0.0 if (morphs or grows) else 1.0
        if (morphs or grows):
            self.morph.setDuration(growMs if grows else self.morphMs)
            self.morph.start()
        self.update()

    def isSpan(self):
        # a service from before the month's floor bars still sends its spans until it restarts
        return self.rangeName in SPAN_RANGES or (self.rangeName == "month" and bool(self.slots) and len(self.slots[0]) == 4)

    def emptyText(self):
        if (self.message):
            return self.message
        return RANGE_UNKNOWN[self.rangeName] if self.readings else RANGE_EMPTY[self.rangeName]

    def summary(self):
        shown = [index for index, slot in enumerate(self.slots) if self.values(slot)]
        if (self.message is not None or not shown):
            return self.emptyText()
        return self.title + ", latest " + self.hoverText(shown[-1])

    def area(self):
        # the range control sits in the top right corner, so the bars start below it
        return QRectF(16, TOP + RANGE_ROOM, self.width() - 32 - self.axisWidth(), self.height() - TOP - RANGE_ROOM - BOTTOM)

    def values(self, slot):
        if (self.isSpan()):
            return [] if slot[1] is None else [slot[1], slot[2]]
        value = slotValue(slot)
        return [] if value is None else [value]

    def scale(self):
        if (not self.voltage):
            return (0, 100, ["100%", "50%", "0%"])
        values = [value for slot in self.slots for value in self.values(slot)]
        low, high = (min(values), max(values)) if values else (0, 1)
        if (high == low):
            high = low + 1
        return (low, high, [str(high) + " mV", str((low + high) // 2) + " mV", str(low) + " mV"])

    def heightOf(self, value, low, high):
        share = (value - low) / (high - low) if self.voltage else value / 100
        return self.area().height() * min(1.0, max(0.0, share))

    def barRect(self, index):
        values = self.values(self.slots[index])
        if (not values):
            return None
        area = self.area()
        low, high, labels = self.scale()
        slotWidth = area.width() / len(self.slots)
        width = min(MAX_BAR_WIDTH, slotWidth - BAR_GAP if len(self.slots) > 1 else slotWidth)
        x = area.x() + index * slotWidth + (slotWidth - width) / 2
        top = area.bottom() - self.heightOf(max(values), low, high)
        bottom = area.bottom() - (self.heightOf(min(values), low, high) if self.isSpan() else 0)
        if (bottom - top < MIN_BAR_HEIGHT):
            # a level that held all slot long is a thin bar instead of nothing
            middle = (top + bottom) / 2
            top, bottom = middle - MIN_BAR_HEIGHT / 2, middle + MIN_BAR_HEIGHT / 2
            if (not self.isSpan()):
                top, bottom = area.bottom() - MIN_BAR_HEIGHT / 3, area.bottom()
        return QRectF(x, top, width, bottom - top)

    def isCharged(self, slot):
        return slot[3] > 0 if self.isSpan() else bool(slot[4])

    def barColor(self, index):
        slot = self.slots[index]
        if (self.voltage):
            return QColor(self.theme.blue)
        if (self.isCharged(slot)):
            return QColor(self.theme.green)
        value = slot[2] if self.isSpan() else slotValue(slot)
        if (self.rough and value is not None):
            # a rough level's bar holds the height it's drawn at, and the icon judges the level itself
            name = next((name for name, height in LEVEL_HEIGHTS.items() if height == value), None)
            value = hidpp.ROUGH_WARNING_PERCENTS.get(name, value)
        if (value is not None and value <= icon.RED_PERCENT):
            return QColor(self.theme.red)
        return QColor(self.theme.blue)

    def barPath(self, rect):
        # a span floats between two levels, so both its ends are round, while a level bar stands on the baseline
        path = QPainterPath()
        radius = min(BAR_RADIUS, rect.width() / 2, rect.height() / 2 if self.isSpan() else rect.height())
        if (self.isSpan()):
            path.addRoundedRect(rect, radius, radius)
            return path
        diameter = radius * 2
        path.moveTo(rect.left(), rect.bottom())
        path.lineTo(rect.left(), rect.top() + radius)
        path.arcTo(QRectF(rect.left(), rect.top(), diameter, diameter), 180, -90)
        path.lineTo(rect.right() - radius, rect.top())
        path.arcTo(QRectF(rect.right() - diameter, rect.top(), diameter, diameter), 90, -90)
        path.lineTo(rect.right(), rect.bottom())
        path.closeSubpath()
        return path

    def barAt(self, x):
        area = self.area()
        if (not self.slots or x < area.x() or x > area.right()):
            return None
        return min(len(self.slots) - 1, int((x - area.x()) / area.width() * len(self.slots)))

    def mouseMoveEvent(self, event):
        index = self.barAt(event.position().x())
        if (index != self.hover):
            self.hover = index
            self.update()

    def leaveEvent(self, event):
        self.hover = None
        self.update()

    def hideEvent(self, event):
        # a window that hides under the cursor sends no leave, so the readout would come back on the old bar
        self.hover = None
        super().hideEvent(event)

    def slotStart(self, index):
        end = self.slots[index][0]
        seconds = RANGE_SECONDS[self.rangeName]
        # a month slot starts on the 1st, so a moment just before its end names its month
        return end - 1 if seconds is None else end - seconds

    def axisLabels(self):
        labels = []
        lastKey = None
        lastX = None
        area = self.area()
        byYear = self.rangeName == "all" and len(self.slots) > 24
        for index in range(len(self.slots)):
            moment = time.localtime(self.slotStart(index))
            if (self.rangeName == "day"):
                key, label = (moment.tm_yday, moment.tm_hour // 6), "%02d:00" % (moment.tm_hour // 6 * 6)
            elif (self.rangeName == "week"):
                key, label = moment.tm_yday, mice.DAY_NAMES[moment.tm_wday]
            elif (self.rangeName == "month"):
                key, label = moment.tm_yday, mice.MONTH_NAMES[moment.tm_mon - 1] + " " + str(moment.tm_mday)
            elif (byYear):
                key, label = moment.tm_year, str(moment.tm_year)
            else:
                # January is named by its year, so a chart over a year apart shows which October is which
                key, label = (moment.tm_year, moment.tm_mon), str(moment.tm_year) if moment.tm_mon == 1 else mice.MONTH_NAMES[moment.tm_mon - 1]
            x = self.labelCenter(index) if self.centersLabels() else area.x() + area.width() * index / len(self.slots)
            # a slot of its own month is named whole, while any other first slot starts partway through its day or month, so its name waits for the next one
            first = lastKey is None and not self.centersLabels()
            if (not first and key != lastKey and (lastX is None or x - lastX >= LABEL_SPACING[self.rangeName])):
                labels.append((index, label))
                lastX = x
            lastKey = key
        return labels

    def centersLabels(self):
        # each month of All is one bar, so its name sits under that bar
        return self.rangeName == "all" and len(self.slots) <= 24

    def labelCenter(self, index):
        area = self.area()
        slotWidth = area.width() / len(self.slots)
        return area.x() + (index + 0.5) * slotWidth

    def valueText(self, value):
        if (self.voltage):
            return str(value) + " mV"
        if (self.rough):
            # a rough level's slot holds the heights it was drawn at, so they're named again
            return next((name for name, height in LEVEL_HEIGHTS.items() if height == value), str(value))
        return str(value) + "%"

    def hoverText(self, index):
        slot = self.slots[index]
        start = self.slotStart(index)
        if (not self.isSpan()):
            moment = time.localtime(slot[0])
            # a month can hold a percent one source saved and millivolts from another, so each slot is named by the value it holds
            if (slot[1] is None and slot[2] is None and slot[3] is not None):
                value = str(slot[3]) + " mV"
            elif (slot[1] is None):
                value = str(slot[2])
            else:
                value = str(slot[1]) + "%"
            if (self.rangeName != "month"):
                when = mice.DAY_NAMES[moment.tm_wday] + time.strftime(" %H:%M", moment)
            elif (slot[4] and index not in self.estimated):
                # a charged month slot stands at its peak, which came somewhere in its half day
                begin = time.localtime(start)
                return mice.MONTH_NAMES[begin.tm_mon - 1] + " " + str(begin.tm_mday) + time.strftime(", %H:%M to ", begin) + time.strftime("%H:%M", moment) + ", charged to " + value
            else:
                when = mice.MONTH_NAMES[moment.tm_mon - 1] + " " + str(moment.tm_mday) + time.strftime(" %H:%M", moment)
            charging = ", charging" if slot[4] else ""
            if (index in self.estimated):
                charging = ", estimated"
            return when + ", " + value + charging
        begin = time.localtime(start)
        if (index in self.estimated):
            return self.spanText(slot, begin) + ", estimated"
        return self.spanText(slot, begin)

    def spanText(self, slot, begin):
        if (self.rangeName == "month"):
            when = mice.MONTH_NAMES[begin.tm_mon - 1] + " " + str(begin.tm_mday) + time.strftime(", %H:%M to ", begin) + time.strftime("%H:%M", time.localtime(slot[0]))
        elif (self.rangeName == "all"):
            when = mice.FULL_MONTH_NAMES[begin.tm_mon - 1] + " " + str(begin.tm_year)
        else:
            when = "Week of " + mice.MONTH_NAMES[begin.tm_mon - 1] + " " + str(begin.tm_mday)
        if (slot[1] is None):
            return when + ", no readings"
        levels = self.valueText(slot[1]) if slot[1] == slot[2] else self.valueText(slot[1]) + " to " + self.valueText(slot[2])
        charges = "" if slot[3] == 0 else (", charged" if slot[3] == 1 else ", charged " + str(slot[3]) + " times")
        return when + ", " + levels + charges

    def paintTitle(self, painter):
        # the hovered bar's text takes the title's place, since the range control holds the top right corner
        if (self.hover is None or not self.values(self.slots[self.hover])):
            super().paintTitle(painter)
            return
        painter.setFont(font(TITLE_SIZE, QFont.Weight.Medium))
        painter.setPen(QColor(self.theme.text))
        painter.drawText(QRectF(16, 6, self.width() - 32, 20), int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), self.hoverText(self.hover))

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.paintTitle(painter)
        if (self.message is not None or not any(self.values(slot) for slot in self.slots)):
            self.paintEmpty(painter, self.emptyText())
            return
        area = self.area()
        low, high, labels = self.scale()
        self.paintGrid(painter, area, labels)
        dots = []
        charging = False
        for index, slot in enumerate(self.slots):
            rect = self.shownRect(index)
            if (rect is None):
                charging = False
                continue
            color = self.barColor(index)
            fade = ESTIMATED_ALPHA if index in self.estimated else 1.0
            top = QColor(color)
            top.setAlphaF(fade)
            bottom = QColor(color)
            bottom.setAlphaF(BAR_BOTTOM_ALPHA * fade)
            if (index == self.hover):
                bottom.setAlphaF(min(1.0, BAR_BOTTOM_ALPHA * 2) * fade)
            fill = QLinearGradient(rect.topLeft(), rect.bottomLeft())
            fill.setColorAt(0, top)
            fill.setColorAt(1, bottom)
            painter.fillPath(self.barPath(rect), QBrush(fill))
            # color alone can't carry a charge, so the first bar of each run of them wears a dot
            if (self.isCharged(slot) and not charging):
                dots.append(QPointF(rect.center().x(), rect.top() - DOT_RISE))
            charging = self.isCharged(slot)
        for center in dots:
            self.paintDot(painter, center, QColor(self.theme.green))
        self.paintLabels(painter, area)

    def paintLabels(self, painter, area):
        painter.setFont(font(LABEL_SIZE))
        painter.setPen(QColor(self.theme.secondary))
        for index, label in self.axisLabels():
            if (self.centersLabels()):
                painter.drawText(QRectF(self.labelCenter(index) - 30, area.bottom() + 6, 60, 16), int(Qt.AlignmentFlag.AlignCenter), label)
                continue
            x = area.x() + area.width() * index / len(self.slots)
            painter.drawText(QRectF(x, area.bottom() + 6, 60, 16), int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), label)


class LineChart(Chart):
    def __init__(self, title, unit, empty, tickUnit=None, parent=None, byCharger=False):
        # these charts plot every month the mouse has, so the title says so
        super().__init__(title + ", All Time", parent)
        self.unit = unit
        self.tickUnit = unit if tickUnit is None else tickUnit
        self.empty = empty
        self.byCharger = byCharger
        self.series = {}
        self.describe()

    def setSeries(self, series):
        self.series = {label: points for label, points in series.items() if points}
        self.describe()
        self.update()

    def summary(self):
        if (not self.series):
            return self.empty
        latestMonth, latest = self.headline()
        return latestText(latest, self.unit, latestMonth, time.time())

    def months(self):
        return sorted({month for points in self.series.values() for month, value in points})

    def headline(self):
        # the newest month across every series, and the first series in name order when two share it
        newest = None
        for label in sorted(self.series):
            month, value = self.series[label][-1]
            if (newest is None or month > newest[0]):
                newest = (month, value)
        return newest

    def ticks(self):
        if (not self.series):
            return [0, 1]
        return niceTicks(max(value for points in self.series.values() for month, value in points))

    def tickLabels(self):
        return [tickText(tick) + " " + self.tickUnit for tick in reversed(self.ticks())]

    def axisWidth(self):
        metrics = QFontMetricsF(font(LABEL_SIZE))
        return max(AXIS_WIDTH, math.ceil(max(metrics.horizontalAdvance(label) for label in self.tickLabels())) + 8)

    def seriesColors(self):
        if (self.byCharger):
            return [QColor(self.theme.chargeSeries[0]), QColor(self.theme.chargeSeries[1]), QColor(self.theme.secondary)]
        return [QColor(self.theme.blue)]

    def area(self):
        return super().area().adjusted(0, 30, 0, 0)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.paintTitle(painter)
        if (not self.series):
            self.paintEmpty(painter, self.empty)
            return
        months = self.months()
        ticks = self.ticks()
        top = ticks[-1]
        area = self.area()
        self.paintGrid(painter, area, self.tickLabels())
        colors = self.seriesColors()
        legend = []
        for index, (label, points) in enumerate(sorted(self.series.items())):
            color = colors[index % len(colors)]
            positions = [QPointF(area.x() + area.width() * (months.index(month) / max(1, len(months) - 1) if len(months) > 1 else 0.5), area.bottom() - value / top * area.height()) for month, value in points]
            self.paintLine(painter, area, positions, color, fade=len(self.series) == 1)
            legend.append((label, color))
        latestMonth, latest = self.headline()
        painter.setFont(font(22, QFont.Weight.Bold))
        painter.setPen(QColor(self.theme.text))
        painter.drawText(QRectF(16, TOP - 2, self.width() - 32 - self.axisWidth(), 26), int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), latestText(latest, self.unit, latestMonth, time.time()))
        if (len(legend) > 1):
            self.paintLegend(painter, legend)
        self.paintMonths(painter, area, months)

    def paintLine(self, painter, area, positions, color, fade):
        path = QPainterPath()
        path.moveTo(positions[0])
        for start, end in zip(positions, positions[1:]):
            middle = (start.x() + end.x()) / 2
            path.cubicTo(QPointF(middle, start.y()), QPointF(middle, end.y()), end)
        if (fade and len(positions) > 1):
            fill = QPainterPath(path)
            fill.lineTo(positions[-1].x(), area.bottom())
            fill.lineTo(positions[0].x(), area.bottom())
            gradient = QLinearGradient(0, area.y(), 0, area.bottom())
            top = QColor(color)
            top.setAlphaF(0.18)
            bottom = QColor(color)
            bottom.setAlphaF(0.0)
            gradient.setColorAt(0, top)
            gradient.setColorAt(1, bottom)
            painter.fillPath(fill, QBrush(gradient))
        painter.setPen(QPen(color, 2, cap=Qt.PenCapStyle.RoundCap, join=Qt.PenJoinStyle.RoundJoin))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)
        # a long history packs the points closer than a dot is wide, so only the newest keeps its dot
        crowded = any(end.x() - start.x() < 2 * (DOT_RADIUS + DOT_RING) for start, end in zip(positions, positions[1:]))
        for position in positions[-1:] if crowded else positions:
            self.paintDot(painter, position, color)

    def paintLegend(self, painter, legend):
        painter.setFont(font(LABEL_SIZE))
        x = self.width() - 16 - self.axisWidth()
        for label, color in reversed(legend):
            width = painter.fontMetrics().horizontalAdvance(label) + 18
            x -= width
            painter.setBrush(color)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(QPointF(x + 5, 16), 4, 4)
            painter.setPen(QColor(self.theme.secondary))
            painter.drawText(QRectF(x + 12, 8, width, 16), int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), label)

    def paintMonths(self, painter, area, months):
        painter.setFont(font(LABEL_SIZE))
        painter.setPen(QColor(self.theme.secondary))
        places = [area.x() + area.width() * (index / max(1, len(months) - 1) if len(months) > 1 else 0.5) for index in range(len(months))]
        for index in labeledMonths(places):
            name = mice.MONTH_NAMES[time.strptime(months[index], "%Y-%m").tm_mon - 1]
            painter.drawText(QRectF(places[index] - MONTH_LABEL_WIDTH / 2, area.bottom() + 6, MONTH_LABEL_WIDTH, 16), int(Qt.AlignmentFlag.AlignCenter), name)
