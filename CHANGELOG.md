# Changelog

All notable changes to sssh are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- SSM tab: a **Skip checks before connecting** option under Shell, like the one on the SSH tab.
  When ticked, **Start shell** skips the AWS credentials and instance-online checks and opens
  the shell straight away.
- **Minimize after connecting**: the window is now restored when the PuTTY window or SSM shell
  window is closed.

### Changed

- Both tabs: the **AWS profile** dropdown is now pick-only, like Region, so a profile name can
  no longer be typed or edited by hand.
- **Save to PuTTY** now saves the session with PuTTY's "Warn before closing window" option
  turned off.

## [0.1.2] - 2026-12-06

### Changed

- SSH tab: the **Connect** and **Copy PuTTY command** buttons now sit above the Options section.
  The window can no longer be made short enough to hide them; when space runs out, Options is
  cut off first. The bottom bar always stays visible too.
- SSH tab: the port forwarding table grows with the window's height, like the tunnels table on
  the SSM tab.

### Fixed

- Port forwarding tables were clipped on high-DPI screens (rows cut off, column headers
  truncated). Row heights now follow the font and column widths scale with the screen.

## [0.1.1] - 2026-12-06

### Changed

- Port forwarding: typing a listen port now fills in `:<port>` as the destination instead of
  `localhost:<port>`, with the cursor placed in front of it so a pasted host name lands before
  the port.

## [0.1.0] - 2026-12-05

### Added

- First release.
