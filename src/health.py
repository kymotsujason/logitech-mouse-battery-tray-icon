import math
import statistics
import time
from dataclasses import dataclass, field

import hidpp
import history
import mice

DRAIN_LINE = 0.85
CHARGE_LINE = 1.15
# the early check rests on medians of 5 charges instead of 20, so only a larger change counts
EARLY_DRAIN_LINE = 0.75
EARLY_CHARGE_LINE = 1.25
READY_BUCKETS = 3
ERROR_DAYS = 7
SLOW_READINGS = 5
TIME_LEFT_DROPS = 5
TIME_TO_FULL_RISES = 3
DISCHARGE = 0
CHARGE = 1

ALERT = "alert"
DRAIN = "drain"
CHARGE_LINE_KIND = "charge"
GOOD = "good"
LEARNING = "learning"
INFO = "info"
SYMBOL_CHECK = "check"
SYMBOL_WARNING = "warning"
SYMBOL_CLOCK = "clock"

CHARGING_ERROR_TEXT = "The mouse reported a charging error recently."
CHARGING_SLOW_TEXT = "The mouse reported charging slowly during its last charge. Try another cable or charger."
GOOD_TEXT = "The battery is doing as well as when tracking began."
EARLY_GOOD_TEXT = "So far the battery is doing about as well as when tracking began."
EARLY_LEAD = "Early figures suggest "
ROUGH_TEXT = "This mouse reports only rough levels, so drain and charge speed can't be measured."
VOLTAGE_TEXT = "This mouse reports only its voltage, so drain and charge speed can't be measured."
NO_WAKES_TEXT = "This mouse doesn't say when it wakes, so drain can't be measured. Charging speed still can."
UPOWER_NO_SLEEP_TEXT = "Tracking has started. Drain is measured once this mouse has been seen falling asleep and waking up, and charging speed already is."
# a mouse that reports in large steps has its figures worked out from whole steps and whole charges, so its learning line says so in place of "Still learning."
LARGE_STEPS_LEAD = "This mouse reports its level in large steps, so its figures are estimates. "
WAKES_UNSEEN_TEXT = "This mouse's wakes aren't visible yet, so drain isn't being measured."
FIRST_FIGURES_TEXT = "Still learning. The first figures come after a few charges."
WEAR_STARTS_TEXT = "Still learning. The wear check starts after a few more charges."
WEAR_DEPTH_TEXT = "Still learning. The wear check needs charges that run the battery down to about 55%."
CAPABILITY_TEXTS = (ROUGH_TEXT, VOLTAGE_TEXT, NO_WAKES_TEXT, UPOWER_NO_SLEEP_TEXT, WAKES_UNSEEN_TEXT)
USE_FRESH_DAYS = 7
READY_SESSIONS = history.BASELINE_SESSIONS + history.WINDOW_SESSIONS + history.WINDOWS - 1
EARLY_READY_SESSIONS = history.EARLY_BASELINE_SESSIONS + history.EARLY_WINDOW_SESSIONS + history.WINDOWS - 1


@dataclass(frozen=True)
class Line:
    kind: str
    text: str


@dataclass
class Health:
    lines: list = field(default_factory=list)
    symbol: str | None = None
    readyRanges: int = 0
    timeLeft: float | None = None
    timeToFull: float | None = None
    cycles: int = 0
    lastCharged: str | None = None
    chargingSpeed: str | None = None
    hoursPerCharge: list = field(default_factory=list)
    chargingByPower: dict = field(default_factory=dict)


def powerLabel(power):
    # the X3 sent 2 on Jason's wireless pad and 1 on its cable (measured 2026-10-09), while other values are named by their number
    if (power == 2):
        return "wireless charger"
    if (power == 1):
        return "cable"
    if (power):
        return "charger " + str(power)
    return "charger"


def bucketRatios(entry, early=False):
    # a summary from a service older than the early check has no early fields, so it gets no early figures
    first = entry.get("earlyFirst" if early else "first")
    last = entry.get("earlyLast" if early else "last")
    if (not first or not last):
        return None
    return [value / first for value in last]


def comparison(buckets, early=False):
    # a figure only ever compares a stretch of the battery with the same stretch, and three ready stretches make a comparison
    ready = [ratios for ratios in (bucketRatios(entry, early) for entry in buckets) if ratios is not None]
    if (len(ready) < READY_BUCKETS):
        return None
    return [statistics.median(ratios[index] for ratios in ready) for index in range(len(ready[0]))]


def readyCount(buckets):
    return sum(1 for entry in buckets if bucketRatios(entry) is not None)


def alertLine(summary, now):
    lastError = summary.get("lastError")
    if (lastError is not None and now - lastError <= ERROR_DAYS * 24 * 60 * 60):
        return Line(ALERT, CHARGING_ERROR_TEXT)
    lastCharge = summary.get("lastCharge")
    if (lastCharge is not None and lastCharge["readingCount"] >= SLOW_READINGS and lastCharge["slowCount"] > lastCharge["readingCount"] / 2):
        return Line(ALERT, CHARGING_SLOW_TEXT)
    return None


def staged(buckets):
    # the full check replaces the early one once it's ready, and None means neither is
    figures = comparison(buckets)
    if (figures is not None):
        return (figures, False)
    figures = comparison(buckets, early=True)
    return None if figures is None else (figures, True)


def opening(text, early):
    return EARLY_LEAD + text[0].lower() + text[1:] if early else text


def drainLine(stage):
    # every figure has to cross the line, so a verdict holds for three sessions in a row
    if (stage is None):
        return None
    figures, early = stage
    if (not all(figure <= (EARLY_DRAIN_LINE if early else DRAIN_LINE) for figure in figures)):
        return None
    n = round(100 * (1 - figures[0]))
    return Line(DRAIN, opening("A charge lasts about " + str(n) + "% less than when tracking began.", early) + " If the mouse's report rate, lighting, and how you use it haven't changed, the battery may be wearing.")


def chargeLine(stages):
    ready = {power: stage for power, stage in stages.items() if stage is not None}
    slower = [power for power, (figures, early) in ready.items() if all(figure >= (EARLY_CHARGE_LINE if early else CHARGE_LINE) for figure in figures)]
    if (not slower):
        return None
    n = min(round(100 * (ready[power][0][0] - 1)) for power in slower)
    # a verdict that rests on any early figure says so
    early = any(ready[power][1] for power in slower)
    if (len(ready) == 1):
        return Line(CHARGE_LINE_KIND, opening("Charging takes about " + str(n) + "% longer than it used to.", early) + " Try another cable or charger, and if that doesn't help, the battery may be wearing.")
    if (len(slower) < len(ready)):
        names = " and the ".join(powerLabel(power) for power in slower)
        return Line(CHARGE_LINE_KIND, opening("Charging on the " + names + " takes about " + str(n) + "% longer than it used to.", early) + " Try another cable or charger.")
    return Line(CHARGE_LINE_KIND, opening("Charging takes about " + str(n) + "% longer than it used to, so the battery may be wearing.", early))


def capabilityMessage(summary, reading):
    if (reading is not None and reading.percent is None and reading.level is not None):
        return Line(LEARNING, ROUGH_TEXT)
    if (reading is not None and reading.percent is None and reading.millivolts is not None):
        return Line(LEARNING, VOLTAGE_TEXT)
    # a lookup that hasn't answered leaves wakeSupport at its saved or default value, which nobody has confirmed, and a summary from a service older than the field says nothing either way
    wakesVisible = summary.get("wakesVisible", True)
    if (wakesVisible and not summary.get("wakeSupport")):
        # a UPower mouse gets wake support once the service sees its link drop for a sleep, so it isn't the mouse's fault yet
        if (summary.get("source") == history.SOURCE_UPOWER):
            return Line(LEARNING, UPOWER_NO_SLEEP_TEXT)
        return Line(LEARNING, NO_WAKES_TEXT)
    if (not wakesVisible):
        return Line(LEARNING, WAKES_UNSEEN_TEXT)
    return None


def drainMessage(summary, reading, hasUse):
    line = capabilityMessage(summary, reading)
    if (line is not None):
        return line
    line = learningLine(summary, hasUse)
    if (wearLargeSteps(summary)):
        return Line(LEARNING, LARGE_STEPS_LEAD + line.text.removeprefix("Still learning. "))
    return line


def wearLargeSteps(summary):
    # an older service's summary has no flag scoped to the saved source, so the unscoped one stands in
    drain = summary["drain"]
    return drain.get("wearLargeSteps", drain.get("largeSteps"))


def learningLine(summary, hasUse):
    counts = sorted((entry.get("sessions", 0) for entry in summary["drain"]["buckets"]), reverse=True)
    best = counts[READY_BUCKETS - 1] if len(counts) >= READY_BUCKETS else 0
    if (best < 1):
        # the monthly figure counts any unbroken step, so it can exist before a bucket has a session of three
        if (counts and counts[0] > 0):
            return Line(LEARNING, WEAR_DEPTH_TEXT)
        return Line(LEARNING, WEAR_STARTS_TEXT if hasUse else FIRST_FIGURES_TEXT)
    if (best < EARLY_READY_SESSIONS):
        left = EARLY_READY_SESSIONS - best
        return Line(LEARNING, "Still learning. The first wear check needs about " + str(left) + " more " + ("charge" if left == 1 else "charges") + ".")
    left = max(1, READY_SESSIONS - best)
    return Line(LEARNING, "Still learning. The full wear check needs about " + str(left) + " more " + ("charge" if left == 1 else "charges") + ".")


def useMinutes(summary, now):
    months = [month for month in summary["monthly"] if month["drain"] is not None]
    if (not months):
        return None
    chosen = months[-1]
    # the service groups months by UTC, and a month's first days can rest on one or two steps
    moment = time.gmtime(now)
    if (len(months) > 1 and chosen["month"] == "%04d-%02d" % (moment.tm_year, moment.tm_mon) and moment.tm_mday <= USE_FRESH_DAYS):
        chosen = months[-2]
    return chosen["drain"]


def useLine(summary, reading, now):
    if (reading is not None and reading.percent is None and (reading.level is not None or reading.millivolts is not None)):
        return None
    minutes = useMinutes(summary, now)
    if (minutes is None):
        return None
    return Line(INFO, "A full charge gives about " + duration(minutes * 100) + " of use.")


def chargeTimeText(minutes):
    if (round(minutes) < 60):
        return str(max(1, round(minutes))) + " min"
    total = round(minutes / 5) * 5
    hours, rest = divmod(total, 60)
    text = str(hours) + (" hour" if hours == 1 else " hours")
    return text if rest == 0 else text + " " + str(rest) + " min"


def chargeTimeLine(summary):
    lastCharge = summary.get("lastCharge")
    if (lastCharge is None):
        return None
    for month in reversed(summary["monthly"]):
        for power, minutes in month["charge"]:
            if (power == lastCharge["power"]):
                return Line(INFO, "Charging from 20% to 80% takes about " + chargeTimeText(minutes * 60) + " on the " + powerLabel(power) + ".")
    return None


def healthLines(summary, reading, now):
    drainStage = staged(summary["drain"]["buckets"])
    charges = {entry["power"]: staged(entry["buckets"]) for entry in summary["charge"]}
    readyRanges = readyCount(summary["drain"]["buckets"])
    lines = []
    for line in (alertLine(summary, now), drainLine(drainStage), chargeLine(charges)):
        if (line is not None):
            lines.append(line)
    stages = [stage for stage in [drainStage] + list(charges.values()) if stage is not None]
    if (not lines and any(not early for figures, early in stages)):
        lines.append(Line(GOOD, GOOD_TEXT))
    elif (not lines and stages):
        lines.append(Line(GOOD, EARLY_GOOD_TEXT))
    use = useLine(summary, reading, now)
    # the current figures depend on what the mouse reports now, so a ready wear check doesn't skip that check
    message = capabilityMessage(summary, reading)
    if (message is None and (drainStage is None or drainStage[1])):
        message = drainMessage(summary, reading, use is not None)
    capability = message is not None and message.text in CAPABILITY_TEXTS
    # a capability message explains the figures that are missing, so it comes before the ones that are there
    if (capability):
        lines.append(message)
    # a drain figure next to a message saying drain can't be measured would contradict it
    if (use is not None and not capability):
        lines.append(use)
    charge = chargeTimeLine(summary)
    if (charge is not None):
        lines.append(charge)
    # how long the wear check still needs matters less than the figures already measured, so it's the first to go when lines run out
    if (message is not None and not capability):
        lines.append(message)
    lines = lines[:3]
    # the estimate wording goes on after the lines are chosen, since an alert or the three line limit can drop the learning line that carries it
    # the use line's estimates follow the unscoped flag, so either one keeps the wording
    if ((wearLargeSteps(summary) or summary["drain"].get("largeSteps")) and not any(line.text.startswith(LARGE_STEPS_LEAD) or line.text in CAPABILITY_TEXTS for line in lines)):
        for index, line in enumerate(lines):
            if (line.kind != ALERT):
                lines[index] = Line(line.kind, LARGE_STEPS_LEAD + line.text)
                break
        else:
            lines.append(Line(INFO, LARGE_STEPS_LEAD.strip()))
    return lines, readyRanges, not capability


def symbolFor(line):
    if (line is None):
        return None
    if (line.kind == GOOD):
        return SYMBOL_CHECK
    if (line.kind in (LEARNING, INFO)):
        return SYMBOL_CLOCK
    return SYMBOL_WARNING


def monthlySeries(summary):
    hours = []
    byPower = {}
    for month in summary["monthly"]:
        if (month["drain"] is not None):
            hours.append((month["month"], month["drain"] * 100 / 60))
        for power, minutes in month["charge"]:
            byPower.setdefault(powerLabel(power), []).append((month["month"], minutes * 10))
    return hours, byPower


def chargingSpeedText(summary):
    lastCharge = summary.get("lastCharge")
    if (lastCharge is None):
        return None
    for month in reversed(summary["monthly"]):
        for power, minutes in month["charge"]:
            if (power == lastCharge["power"]):
                return str(round(minutes * 10)) + " min per 10%"
    return None


def lastChargedText(summary):
    lastCharge = summary.get("lastCharge")
    if (lastCharge is None):
        return None
    moment = time.localtime(lastCharge["endAt"] if lastCharge["endAt"] is not None else lastCharge["startAt"])
    return mice.MONTH_NAMES[moment.tm_mon - 1] + " " + str(moment.tm_mday) + ", " + powerLabel(lastCharge["power"])


def profileMinutes(summary, power, percent):
    # a large step mouse's past pace in each range of 10, where a range it hasn't charged through takes its nearest one's, the higher on a tie since charging slows near full
    ranges = next((dict((start, minutes) for start, minutes in entries) for entryPower, entries in summary.get("chargeProfile") or [] if entryPower == power), None)
    if (not ranges):
        return None
    total = 0
    for point in range(percent, 100):
        start = point // 10 * 10
        nearest = min(ranges, key=lambda known: (abs(known - start), -known))
        total += ranges[nearest]
    return total


def openFigures(summary, reading, now, drainShown=True):
    opened = summary.get("open")
    if (reading is None or reading.percent is None):
        return (None, None)
    largeSteps = summary["drain"].get("largeSteps")
    charging = reading.charging in (hidpp.CHARGING_CHARGING, hidpp.CHARGING_SLOW)
    if (largeSteps and opened is not None and opened["kind"] == CHARGE and charging):
        profiled = profileMinutes(summary, opened.get("power"), reading.percent)
        if (profiled is not None):
            return (None, profiled)
    if (opened is not None and opened["median"] is not None):
        # a time left next to a message saying drain can't be measured would contradict it, the same as the use line
        if (opened["kind"] == DISCHARGE and drainShown and history.onBattery(reading.charging, reading.power) and opened["count"] >= TIME_LEFT_DROPS):
            return (opened["median"] * reading.percent, None)
        if (opened["kind"] == CHARGE and charging and opened["count"] >= TIME_TO_FULL_RISES):
            return (None, opened["median"] * (100 - reading.percent))
    # a large step mouse rarely gets five whole drops in one discharge, so its time left comes from its estimated hours of use, and it's hidden along with the use line when the box says drain can't be measured
    if (largeSteps and drainShown and (opened is None or opened["kind"] == DISCHARGE) and history.onBattery(reading.charging, reading.power)):
        minutes = useMinutes(summary, now)
        if (minutes is not None):
            return (minutes * reading.percent, None)
    return (None, None)


def assess(summary, reading=None, now=None):
    now = time.time() if now is None else now
    lines, readyRanges, drainShown = healthLines(summary, reading, now)
    timeLeft, timeToFull = openFigures(summary, reading, now, drainShown)
    hours, byPower = monthlySeries(summary)
    drained = sum(month["drained"] for month in summary["monthly"])
    return Health(lines, symbolFor(lines[0] if lines else None), readyRanges, timeLeft, timeToFull, math.floor(drained / 100), lastChargedText(summary), chargingSpeedText(summary), hours, byPower)


def duration(minutes):
    if (minutes < 60):
        return str(max(1, round(minutes))) + " min"
    hours = round(minutes / 60)
    return str(hours) + (" hour" if hours == 1 else " hours")


def statusSuffix(health):
    if (health.timeLeft is not None):
        return ", about " + duration(health.timeLeft) + " left"
    if (health.timeToFull is not None):
        return ", full in about " + duration(health.timeToFull)
    return ""
