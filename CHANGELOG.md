# Changelog

All notable changes to snahost are recorded here. Versions are calendar
based: `YYYY.MM.DD-N`, where `N` counts the releases made that day.

## Unreleased

### Added

- **`--news-headlines`**: NEWS without the WIRE, the screen that types
  out one story at a time.
- **A launcher page**, `tools/launcher.html`: pick a ready-made setup or
  tick options, and copy the commands to start snahost, connect c3270 and
  log on. It lists every option too, and works without a server.
- **CHAT**, with `--chat`: one chat room for every terminal,
  `LOGON APPLID(CHAT)` (or `DATA(name)` to skip the question about a
  name). On a PS/2 the screen is live with the keyboard locked, and
  Attn hands it over to type a line; on TN3270 you can type at any
  time. `/ME`, `/NICK`, `/WHO`, PF7/PF8 to look back, PF3 to leave. The
  last 500 messages are kept in memory only.
- **The operator console** lists every terminal on one card when two or
  more are connected, and the display station's AUTO stays on the first
  one. EMERGENCY PULL moved to the header.
- **Bluesky and Mastodon posts in NEWS**, with no account or login:
  `"social": ["@name.example", "@name@server"]` in `news.json`. The
  headlines pane takes turns between the headlines and the posts each
  time the dashboard comes back. A post takes as many lines as it
  needs, up to `"post_lines"` (6); its number shows all of it.
  Reposts, boosts and replies are left out, a content warning shows
  instead of its post, and Bluesky posts labelled adult or graphic are
  skipped.
- **NEWS's boxes go round the screen**, so no part of a screen left on
  LIVE keeps the same picture. Each time the dashboard comes back, the
  weather, markets and third panel move one place clockwise: top, right
  (stacked, with the headlines two lines each beside them), bottom,
  left. The title bar and crawl go to the bottom, and the status line to
  the right, for the second half of the round. `"orbit": false` keeps
  them at the top. At the side, the world clocks go below the markets,
  on 80 columns too when there's room.

- **SDLC, tested:** OS/2 1.3 EE Communications Manager on a PS/2 Model
  55SX with an IBM Multiprotocol Adapter/A reaches snahost over SDLC,
  through a Cisco AS2511-RJ's DLSw+ local switching. snahost needed no
  changes; the router presents the PC as a PU 2.0. The README has the
  router and CM settings, and a cabling fix for a CAB-232FC that gave
  no receive clock. The full router configuration is in
  `examples/cisco-2511-sdlc-dlsw.cfg`.
- **NEWS moves, so a CRT doesn't burn in.** In LIVE mode the headlines
  crawl across the dashboard, and the dashboard takes turns with the
  WIRE, which types out a story a few characters at a time, and a big
  clock. After 20 minutes untouched a screen saver takes over: a small
  clock, the weather and a headline that move every 15 seconds; Attn
  wakes it. Attn on the WIRE opens that story. All of it is set in
  `news.json`'s `"display"`.
- **Full stories in NEWS:** each story's web page is fetched in the
  background and its paragraphs kept, for the WIRE and the story view
  (PF19/PF20 page through a long one). Pages with nothing usable fall
  back to the feed's summary. A site that answers 403 (a paywall or bot
  wall), or 401 three times in a row, is then left alone, with one log
  line; its headlines and summaries still show. `"articles": false` turns
  page fetching off.
- **`tools/sdlcprob.bas`:** a QBasic program for DOS that checks an SDLC
  line from a Multiprotocol Adapter/A. It raises DTR and RTS, then
  reports the clocks, received data, CTS and DCD.
- **NEWS on wide screens:** at 120 columns or more a third panel takes
  turns between WORLD CLOCKS (the weather's place and the `"clocks"`
  cities, day or night by colour, with today's sunrise, sunset and
  daylight) and NETWORK (PUs, LUs in session, TN3270 connections, and
  frame and PIU counts).

### Changed

- **No screen saver while NEWS's boxes go round**: moving them is enough
  to keep the screen from burning in. With `"orbit": false` the screen
  saver works as before.
- **NEWS's third panel is the world clocks only**; the NETWORK box is
  not much use on a news screen. `"side": ["clocks", "network"]` brings
  back the two taking turns.
- **NEWS live updates are paced:** each frame sends only the rows that
  changed and asks for a definite response, and the next waits for it,
  so a slow SDLC line is never sent more than it can carry. The `===>`
  prompt is hidden while the keyboard is locked.
- **NEWS paces each terminal by its own speed:** after a live frame it
  waits as long again as the terminal took to answer, so a 386 running
  PCOMM isn't kept drawing all the time and stays usable, and a quick
  terminal keeps the full frame rate. `"rest"` in `"display"` sets how
  long again (default 1.0; 0 turns it off). The log says when a
  terminal is slow enough for it to matter.

### Fixed

- **The bottom of a big screen arriving up to 30 s late.** When a
  terminal said it was busy (LLC2 RNR) part way through a long chain,
  such as a 48x80 NEWS screen, and didn't say RR by itself afterwards,
  the rest waited for the 30-second inactivity poll. A busy partner is
  now polled every second, and the log says when it goes busy and ready
  again.

## 2026.11.30-1

snahost now works with OS/2 2.11 as well as 1.3. Communications
Manager/2 1.11 connects over 802.2 just as OS/2 1.3 EE's Communications
Manager does, with SNAHOST, the SSH gateway, NEWS and IND$FILE. The
tn3270 and PMANT clients in IBM TCP/IP 2.0 for OS/2 connect over
TN3270. The README now lists every tested client, and has setup notes
and download sources for OS/2 2.11.

### Added

- **`--tn3270-channel`:** sends the channel form of the 3270 commands
  (`05` for Erase/Write, not `F5`). The tn3270 and PMANT clients in IBM
  TCP/IP 2.0 for OS/2 need it and showed a blank screen without it.
  Tested on OS/2 2.11.

### Changed

- **Plain TN3270 models:** a terminal type without `-E`, such as
  IBM-3278-2, no longer gets Set Attribute (colour and highlighting)
  orders, which older emulators reject. SNA sessions are unchanged.
- **NEWS over TN3270** no longer shows PF13=Live: it is always live there.

### Fixed

- **SSH gateway:** a reverse-video row that filled the screen, such as
  tmux's status bar, left the status line and `===>` below it in reverse
  video after a full redraw. Each row now ends with its attributes reset.
  Seen with OS/2 2.11 and Communications Manager/2 1.11.

## 2026.11.29-1

The PS/2 can now reach a Unix shell through the mainframe. This release
adds an SSH gateway with IND$FILE file transfer, IBM Personal
Communications 4.0 support, bigger screens, a live NEWS application, a
TN3270 server for ordinary emulators, and an operator console styled
after the System/360. It was tested on an IBM PS/2 Model 70 with
OS/2 1.3 EE Communications Manager and with PCOMM 4.0 under Windows for
Workgroups 3.11.

### Added

- **IND$FILE with IBM PCOMM 4.0:** PCOMM refuses the FT:MSG Close that
  OS/2 1.3 CM needs (sense 1003) and kept its transfer message up until
  ENTER. snahost now sends no Close to a PU 2.0 such as PCOMM, and the
  terminal comes back at once. `--xfer-msg-close auto|nocd|cd|skip`
  overrides the choice, and a refused Close ends the transfer cleanly.
- **`--query` capability probe.** The BIND asks for the extended data
  stream, a Read Partition Query follows SDT, and the decoded Query Reply
  (colours, highlighting, character sets, screen sizes, DFT file
  transfer) is logged. `WHO` shows a summary. snahost falls back to the
  plain BIND, or carries on without the reply, if CM refuses or stays
  silent.
- **The real OS/2 1.3 EE Query Reply** as a test fixture, and what it
  shows in the README.
- **Terminal gateway (`--ssh`):** a 3270-to-VT100 protocol converter
  offered as a second application, `LOGON APPLID(SSH) DATA(user@host)`.
  - `--term-flow free` (writes while the keyboard is unlocked) is refused
    by OS/2 1.3 CM with sense 081B, receiver in transmit mode; snahost
    falls back to the normal behaviour when it sees that.
  - **IND$FILE file transfer, GET (CM's RECEIVE), CUT mode.** The
    gateway catches the IND$FILE command CM types, reads the file through
    the gateway's own ssh connection (a shared ControlMaster socket, so
    no second login), and sends it as CUT frames. Frame layout, tables
    and checksum follow x3270's ft_cut.c; the screen layout (a response
    field at 1914 with the cursor, a non-display skip attribute at 1919,
    WCC C2, TRANS03/TRANS00 messages) follows real hosts: the VM/370
    trace in x3270's tests and the MVS 3.8 IND$FILE. A Read Partition
    Query goes first, as real hosts send. `--xfer-mode dft` does the same
    GET with DFT structured fields (Open FT:DATA, Insert, Close, then
    TRANS03 on FT:MSG), as x3270's TSO trace shows. **Works with OS/2 1.3 CM in DFT mode** (the default): CM
    ignores CUT frames, and its Query Reply lists no DDM, but it answers
    DFT structured fields. The FT:MSG message goes in ASCII.
  - Ending a session always ends its program: SIGHUP to the program's
    whole process group, SIGKILL after a second if anything ignores it,
    and the child is reaped (no zombies while snahost keeps running).
    This happens on logoff, UNBIND, link loss, Ctrl-C, `kill` (SIGTERM),
    a closed terminal window (SIGHUP), and if snahost itself fails.
  - Box drawing and blocks through Graphic Escape into the APL set (code
    page 310, codes checked against x3270 and the CP310 chart), used when
    the Query Reply shows GE; `--term-ge auto|on|off`. Without GE, big
    blocks are drawn as solid reverse-video cells, so Claude Code's logo
    no longer shows as `|?###?|`.
  - **IND$FILE SEND (CM's SEND, PC to host), DFT mode:** Open FT:DATA for
    input, Set Cursor + Get until CM reports end of file, then the file
    is written through the gateway's ssh connection (`cat >`, or `cat >>`
    for APPEND). ASCII transfers arrive in code page 437 and are stored as
    UTF-8; with CRLF, line ends become Unix ones. Open and Get match
    x3270's TSO trace byte for byte. Tested on the PS/2 with CM.
  - **Scrollback:** PF19/PF20 page back and forward through the last
    2000 lines that scrolled off the top; any other key returns. PF1 now
    cycles through two pages of key help and the session details.
  - PF13 is a watch key: like ENTER, but the screen keeps updating
    (`top`, a long build) until Attn. PF13 to PF24 now have names in the
    log. PF2 is no longer listed on the status line, to make room.
  - PF12 sends the typed letters as Control keys (`x` then PF12 is
    Ctrl-X, for nano), and the key help on the status line lists it.
  - Attn on OS/2 1.3 CM sends an SNA SIGNAL (code 00010000), and the
    gateway answers it by unlocking the keyboard: tested on the real
    PS/2.
  - Anything typed while the program has echo off (a password prompt)
    is kept out of the log, in both the text line and the RU trace.
  - It runs `ssh` (or `--term-cmd`) on a pseudo-terminal, as the user who
    ran sudo, never as root.
  - A VT100/xterm emulator (`vt.py`) draws a 22x80 screen.
  - Colours, bold, reverse and underline are mapped onto the 3270's seven
    colours and its highlighting.
  - PF and PA keys stand in for Esc, Tab, the arrows, Ctrl-C and so on.
  - The input line becomes non-display at password prompts.
  - Output is sent while the host holds the half-duplex direction, and
    the keyboard unlocks when the program goes quiet. Attn (SIGNAL)
    unlocks it at once.
- **The USS logon** lists the available applications and takes
  `APPLID(...)` and `DATA(...)`. An unknown APPLID gets a message instead
  of a BIND.
- **`ds3270.ScreenBuffer`:** applies Write and Erase/Write streams,
  including Set Attribute and Repeat to Address, onto a presentation
  space.
- **`--screen` for bigger 3270 screens.** `--screen auto` sends the BIND
  with screen size X'03' (default 24x80, the alternate size taken from
  the Query Reply) and implies `--query`. A terminal that reports a bigger
  alternate size, for example PCOMM set to 32x80, 43x80 or 27x132, gets
  the SSH gateway laid out at that size with Erase/Write Alternate, and
  ssh's window size matches. `--screen ROWSxCOLS` sets a fixed alternate
  size (screen size X'7F'). If the terminal refuses that BIND, snahost
  sends a 24x80 BIND instead. Addresses past 4095 use 14-bit addressing,
  so 62x160 works. The default is still 24x80.

- **TN3270 (`--tn3270 [PORT]`):** the same applications (SNAHOST, the
  SSH gateway, NEWS) for any TN3270 emulator over TCP, default port 2323
  on 127.0.0.1 (`--tn3270-bind` to open it). It needs no root and no
  `-i`. It negotiates the terminal type, binary and end-of-record (RFC 1576),
  takes the screen size from the model, sends a Query to -E models, maps
  Telnet IP/BRK to Attn, and starts each connection at a 3270 USS screen.
  NEWS stays live while you type, since TCP has no half-duplex direction.
- **IPL on the operator console** really re-IPLs: UNBIND, DACTLU and
  DACTPU, then ACTPU, ACTLU and the logon again, with the LLC2 link kept
  up. Tested with OS/2 1.3 CM and PCOMM. It needs a per-run token from the page and a local Origin, and runs
  on the main loop.
- **ANIMATION switch** on the console: freezes the lamps, meters and
  counters; the screen mirror, printer and trace stay live.
- **NEWS application (`--news`):** `LOGON APPLID(NEWS)` shows a live
  world news screen: weather (Open-Meteo), delayed market quotes with a
  trend (Yahoo Finance chart data) and headlines from RSS or Atom feeds,
  all keyless, fetched in the background with curl as the sudo user. It
  starts live (the clock and data update while snahost holds the
  direction); Attn hands over the keyboard for paging, reading a story
  (its number and ENTER), refreshing (PF5) and going live again (PF13).
  Settings in `~/.config/snahost/news.json`.
- **Operator console (`--console`):** a live web page at
  `http://127.0.0.1:3270/` that makes the Mac look like the mainframe,
  styled after the System/360 and 370 (painted panels, incandescent
  lamps, drum counters, punched cards, a tape unit, printer paper and a
  "System MAC" nameplate).
  - A front panel whose lamps are driven by real frames and PIUs.
  - A mirror of each terminal's 3270 screen in 3279 colours, at any
    screen size, with non-display fields left blank.
  - The sessions, IND$FILE progress, the log with `SNH123I`-style
    message numbers, and the PIU trace.
  - A throughput meter (bits per second, logarithmic up to Token Ring's
    16 Mbit/s), a MIPS (messages in per second) readout, a KEYBOARD
    LOCKED count, an IPL button (see below) and an EMERGENCY PULL that
    changes nothing.
  - Its only action is IPL. It listens on 127.0.0.1, refuses other Host
    names, and masks MAC addresses, user@host, IPv4 addresses and home
    directories unless `--console-reveal` is given.
- The console's screen mirror uses the 3270 font (v3.0.1, BSD
  3-Clause, bundled in `snahost/fonts/` with its licence), in IBM green
  and pale blue.
- `ds3270.ScreenBuffer` now records field attributes and gives each cell's
  colour and highlighting (`cells()`); IND$FILE transfers report their
  progress (`progress()`).
- **A warning at startup when no `--cm-address` or `--mac` is given.**
  snahost then answers only on the interface's own address and doesn't
  listen promiscuously, so a PC calling another address is never seen.

### Fixed

- **The gateway could show "Session ended (exit ?)"** when the pty
  reached end of file a moment before the program had exited. It now
  waits up to half a second for the exit status.
- **A PU 2.0 waited 11 seconds for SABME.** IBM Personal Communications
  re-sends its XID every 54 ms until the host sends SABME, and each XID
  pushed snahost's one-second timer back. snahost now sends SABME as soon
  as it sees a format 0, node type 2 XID, the timer no longer moves, and
  repeated XIDs are logged only with `-v`.
- **IND$FILE ASCII transfers translated in the wrong place.** CM's SEND
  and RECEIVE pages say the host does the translating, so the PC sends
  and expects its own code page, not EBCDIC. snahost now converts between
  UTF-8 and code page 437, and adds or removes CR LF only with `CRLF`.
- **A second SEND or RECEIVE in the same session failed** with "abandoned
  (CM did not answer)". OS/2 1.3 CM never answers the last Close (of
  `FT:MSG`), so the first transfer was still waiting for it. It now ends
  when that Close is sent, and a stale transfer hands a new IND$FILE
  command on instead of dropping it.
- **The IND$FILE command stayed in the input line** after a transfer
  until the next key (and Enter would have run it again). The last Close
  now keeps the direction and the screen is redrawn straight away.

## 2026.11.25-2

### Added

- **License:** GNU GPL version 3 or later. The full text is in `LICENSE`,
  and every source file carries an `SPDX-License-Identifier:
  GPL-3.0-or-later` line.

## 2026.11.25-1

First release. snahost runs a complete native SNA session with OS/2 1.3
Extended Edition Communications Manager 3270 emulation on an IBM PS/2
Model 70, over Ethernet (802.2 LLC2), with no TCP/IP involved.

### Added

- **Raw Ethernet on macOS** through `/dev/bpf`, using only the standard
  library (needs root).
- **802.3 and DIX type 80D5 framing.** The 80D5 length byte order is
  detected automatically, and replies use whatever framing the PC uses.
- **IEEE 802.2 handling:** replies to TEST and XID, and an LLC2 link
  station (SABME/UA, numbered I-frames, RR/RNR/REJ, T1 polling and
  retransmission, inactivity polling, DISC/DM).
- **XID3 negotiation as a type 2.1 node,** the way OS/2 EE expects an SNA
  gateway to behave. The host answers the PC's null XID with a null XID
  and its XID3 with an XID3, wins the link-station role with a higher
  node ID, sends SABME as soon as the PC declares itself secondary, and
  caps its send window at the PC's receive window. Format 0 replies are
  available with `--xid`.
- **SSCP behaviour:**
  - ACTPU, then ACTLU for each configured LU.
  - The LU's state is read from the ACTLU response (control vector
    X'0C'), and the host waits for a NOTIFY if the LU reports disabled.
  - Optionally, `--reactlu` repeats DACTLU and ACTLU while an LU stays
    disabled.
- **USS logon** (`--uss`): a plain-text logon message on the SSCP-LU
  session, then `LOGON APPLID(...)` and INITSELF handling.
- **LU-LU sessions:**
  - The host sends a non-negotiable LU type 2 BIND (24x80, SNX32702
    style), followed by SDT.
  - The FID2 address used for the application can be set with
    `--plu-addr`, or found by probing when the PC refuses the BIND
    with an 80xx path error.
  - Brackets and change-direction are handled.
  - RU chains are used in both directions, with RUs of at most
    256 bytes.
  - UNBIND is supported from either side.
- **The SNAHOST demo application:** commands HELP, TIME, WHO, ECHO, CLEAR
  and LOGOFF, plus PF3 to log off.
- **Address matching for OS/2 setups:** `--cm-address` answers on every
  reading of an address typed into Communications Manager (as entered,
  bits reversed per byte, bits reversed per half-byte) and logs which one
  the PC actually uses.
- **Diagnostics:** `--sniff`, `-v`/`-vv` traces with decoded SNA headers,
  XID3 fields and sense codes, and `--screens` to print outbound screens.
- **Loopback test suite:** a simulated PS/2 replays the frames real OS/2
  1.3 EE sent (XID3, the ACTLU response, the 800F BIND rejections).
- **Version:** `--version` prints it.
