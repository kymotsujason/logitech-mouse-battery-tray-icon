# Changelog

This file lists the changes in each release of Mouse Battery, newest first.

## 1.2.7, 2026-12-13

### Changed

- The 30 day level chart draws each half day as a bar at the level it ended on, the same as the 24 hour and 7 day charts, and a half day with a charge stands at the highest level read in it, so a charge reaches its real height.

### Fixed

- A mouse whose readings move between Mouse Battery's own service and UPower, such as a PRO X Wireless after a kernel or driver change, keeps getting a history from whichever of them reads it. Before, its history stopped once its readings came from UPower. Charges, battery steps, and the wear check never compare a reading from one with a reading from the other.
- When the history can't be saved for a while, such as on a full disk, the battery service keeps the changes it couldn't save in memory and saves them in order once it can, up to 1000 changes per mouse, and the system journal says what was left out.
- The 7 and 30 day charts of a mouse that reports its battery in millivolts are drawn in millivolts even before the mouse's first live reading comes in.

## 1.2.6, 2026-12-08

### Added

- For a mouse that reports its level in steps of 5%, such as the MX Master 3S, the battery window now works out how long a full charge lasts, the time left, the time to full, and the wear check from whole steps and whole charges, and the health box says these figures are estimates. The hours of a charge, the time left, and the wear check count only the time the mouse spends on battery, and they start with the first discharge that begins once the mouse has been seen waking up, while the time to full comes from the charging rates seen.
- When an update changes how charges are worked out, the battery service checks the saved charges against the new rules at its next start, takes out the ones the saved history shows those rules wouldn't save, and keeps every charge it can't check. The history from before is kept beside it as `history.sqlite3.before-rebuild-1`.

### Changed

- The level chart of a mouse that reports in steps of 5% falls smoothly over the time the mouse was in use, instead of in flat steps.
- The level chart fills the stretches when nothing was watching the mouse, such as while the computer was off, with faded bars from the level before to the level after, and their readout says they're estimated.

### Fixed

- A mouse that reads a few points higher after a rest, such as the PRO X Wireless or the MX Master 3S, no longer shows a charge in the battery window when its level falls back within 30 minutes while the service watches it. A charge 1.2.5 saved across a rest is taken out only when it was a single step of 5 on a mouse that only reports in steps of 5, or when the next discharge's saved steps show it falling back by half within 30 minutes, and every other charge stays.

## 1.2.5, 2026-12-08

### Added

- "Save History for a Bug Report" in the tray icon's menu, and `logitech-mouse-battery export` in a terminal, save a copy of the battery history to your Downloads folder to send along with a bug report.
- The battery health box gives a first look at battery wear after about 12 charges instead of waiting for 42. It warns only at a larger change (25% instead of 15%) and says the figures are early, and the full check takes over once it's ready.

### Changed

- The battery health box shows the figures it already has, such as how long a full charge lasts, ahead of how many charges the wear check still needs.

## 1.2.4, 2026-10-17

### Fixed

- The close button in the battery window no longer stays red when the window opens again after you closed it with that button.
- The level chart no longer shows the readout for the bar the cursor was on when the window closed.

## 1.2.3, 2026-10-17

### Changed

- The battery window draws its own title bar, with minimize, maximize, and close buttons at its top right, in place of the one the desktop draws.
- Drag the window from any empty space to move it, double click empty space to maximize or restore it, and drag its edges or corners to resize it.
- On KDE Plasma the window has rounded corners, with the blur behind it and its shadow shaped to match, and it goes square while maximized.
- In the light theme, the mouse picture in the battery window is a soft gray instead of near black.

## 1.2.2, 2026-10-14

### Fixed

- The number on the tray icon sits in the middle of the mouse, where 10% to 99% used to sit up to a pixel to the right.
- A mouse read through UPower, such as the G703 LIGHTSPEED, no longer shows a charge in the battery window when its level creeps up without charging. Charges it already saved stay in the history.
- The battery health text for a mouse read through UPower says tracking has started while drain waits to see the mouse sleep and wake.

## 1.2.1, 2026-10-11

### Added

- A script in `diagnostics/` walks you through using the mouse wirelessly, letting it sleep if you like, and plugging in its cable, and saves a report of what the computer sees to attach to an issue.

### Fixed

- A mouse the kernel drives, such as the G703 LIGHTSPEED, no longer disappears while it's on its cable.
- A mouse read through UPower gets drain figures once it has been seen falling asleep.
- A mouse read through UPower shows as asleep while it sleeps, instead of an unknown state.
- A mouse on its cable that shows up before the system has finished describing it appears once it's ready, instead of staying hidden until it's replugged.
- The tray shows the right level and sleep state for a mouse that both Mouse Battery's service and UPower read.

### Security

- The tray reads its settings file as plain text, so a settings file another account can write can't run code as you.

## 1.2.0, 2026-10-11

### Added

- A battery window opens when you click the tray icon or pick "Battery Health" from its menu. It shows each mouse's level, a level chart for the last day, week, or month, how long a charge lasts and how fast it charges month by month, and the number of charge cycles.
- A health check says when a charge lasts 15% less, or charging takes 15% longer, than when tracking began. Once it has measured enough, it also says how many hours a full charge gives and how long charging takes.
- The battery service keeps each mouse's charge history, even while the window is closed. Any account on the computer can read it, and removing the package leaves it in place.
- An optional "Check whether mice are asleep" setting turns the icon gray soon after a mouse sleeps.
- The window works from the keyboard and with a screen reader.

### Changed

- The number in the tray icon uses blocky digits that stay readable.
- The app icon is now a neutral mouse that suits light and dark themes.
- A mouse that reports its own battery is no longer read on a timer, while other mice are read every 5 minutes.

### Fixed

- A mouse that reports only a rough level or a voltage now gets an estimated level.
- A mouse seen through both UPower and the battery service no longer shows up twice.
- Notices keep working after the notification service restarts.

## 1.1.1, 2026-10-08

### Added

- Each release file comes with a signed record of how it was built, which `gh attestation verify` checks.
- The tray and `check` say when the battery service is gone or is turning your reads down.

### Changed

- The tray starts the battery service again when you open the menu, and tries on its own once an hour.
- Low battery notices are limited, so a flapping mouse can't flood you.
- The service stops cleanly, and its restarts are spaced out.

### Fixed

- Installing on Arch no longer waits 30 seconds and fails at the udev step.
- The tray no longer freezes when UPower, the desktop, or the notification service is slow to answer.
- The About box opens every time on KDE.
- "Open at Login" says why it didn't change when it can't.
- A receiver that was denied access shows in the menu, and a mouse recovers faster after a read error.
- Device names with angle brackets no longer break the tooltip.

### Security

- The service limits how much work a device or a local account can make it do.
- Open at Login no longer follows links into another account's folders.
- A device's answers are checked before they're used.
- Installing keeps the access that another rule, such as Solaar's, gives.

## 1.1.0, 2026-10-02

### Added

- A battery service now reads receivers and cables, as its own system user in a sandbox.
- The tray and `check` get their readings from the service, and say when they can't reach it.

### Changed

- The udev rule now gives receivers and cables to the service instead of to your account.

### Fixed

- A fresh install no longer reports a failure from the service.
- The tray keeps UPower's reading when UPower goes away.

### Security

- Programs you run can no longer open your receiver or cable, which also closes the chance of reaching a keyboard paired to the same receiver.
- Installing removes the access that earlier versions gave to receivers that are already plugged in.

## 1.0.1, 2026-10-01

### Added

- More receivers are covered, including the LIGHTSPEED `046d:c547` and the Logi Bolt `046d:c548`.
- Release files include a `SHA256SUMS` file.

### Changed

- The README says plainly what the udev rule allows, including that a program you run could send HID++ commands to a keyboard paired to the same receiver.

### Fixed

- Low battery warnings arm again after a charge, come again after a login or an update while the mouse is still low, and are tried again when they couldn't be delivered.
- Mice read through UPower no longer vanish from the menu when UPower is slow.
- Open at Login follows GNOME's own autostart setting.
- The first notification works on Qt 6.4.
- Mouse lines name a charging error, and a reading from an earlier day shows its date.
- The About box opens once, and Ctrl+C ends the app.
- Reading a mouse is more reliable.

### Security

- The packages install the app files with safer permissions.
- Device names have control characters removed before they're shown.

## 1.0.0, 2026-09-28

### Added

- A tray icon shows each connected Logitech mouse's battery, green while charging, red at 20% or below, and gray while asleep.
- The menu lists every mouse, and the app follows the one you're using.
- A warning arrives at 10% and again at 5% on each charge.
- Mice the kernel drives are read through UPower, and mice it leaves alone, such as the PRO X3 SUPERSTRIKE, are read over Logitech's HID++ protocol.
- A udev rule gives access only to HID++ interfaces that pass the app's own check.
- The app opens at login, and each account can turn that off from the menu.
- On GNOME, a notification offers to turn on the AppIndicator extension when there's no tray.
- `logitech-mouse-battery check` prints each mouse's battery in a terminal.
- Packages are available for Debian and Ubuntu (`.deb`), Fedora (`.rpm`), and Arch (`.pkg.tar.zst`).
