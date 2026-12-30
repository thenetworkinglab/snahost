# snahost — a fake SNA host over Ethernet (802.2 LLC2)

A small stand-in for an SNA host: the role of an OS/2 SNA gateway plus
VTAM, and a 3270 application behind them. It's written in plain Python 3.9
using only the standard library. It talks native SNA over raw Ethernet
frames, with no TCP/IP, no DLSw and no tunnelling.

**Status:** complete sessions work on an IBM PS/2 Model 70: XID
negotiation, LLC2, ACTPU/ACTLU, a USS logon, BIND/SDT, 3270 screens in
both directions, IND$FILE, and logoff. See [CHANGELOG.md](CHANGELOG.md)
for versions. Tested with:

| System | Client | Connection |
|---|---|---|
| OS/2 1.3 EE | Communications Manager | SNA over 802.2 |
| DOS 6.22, Windows for Workgroups 3.11 | IBM Personal Communications 4.0 | SNA over 802.2, and TN3270 (Telnet3270) |
| OS/2 2.11 | Communications Manager/2 1.11 | SNA over 802.2 |
| OS/2 2.11 | IBM TCP/IP 2.0 `tn3270` and `PMANT` | TN3270, with `--tn3270-channel` |
| OS/2 1.3 EE | Communications Manager | SDLC, through a Cisco 2500's DLSw+ ([setup](#sdlc-through-a-cisco-router-dlsw)) |

x3270 and c3270 on the Mac are used for TN3270 too.

```
 PS/2 Model 70 (OS/2 1.3 EE)                       Mac (snahost)
 ───────────────────────────                       ─────────────
 3270 session A, LU 02     <── LU-LU session ───>  application "SNAHOST" (PLU)
 CM SNA services (T2.1)    <── SSCP-PU / SSCP-LU ─>  fake gateway / SSCP
 ETHERDD + LANDD (802.2)   <── LLC2, SAP 04 <-> 04 ─>  llc.LinkStation
 MACWD (NDIS)              <── DIX 80D5 frames ───>  /dev/bpf on a wired port
```

## Packet flow

Every arrow is one frame on the wire, all on a single LLC2 link. The
"gateway" and "application" columns are both snahost: they share the
PS/2's link and are told apart by the FID2 addresses in each PIU
(SSCP = `00`, application = `01`, LU = `02`).

```mermaid
sequenceDiagram
    autonumber
    participant PC as PS/2 Model 70<br/>OS/2 EE CM (T2.1 node, LU 02)
    participant GW as snahost link + SSCP<br/>(the "gateway")
    participant APP as SNAHOST application<br/>(PLU)

    Note over PC,GW: 802.2 type 1 (connectionless)
    PC->>GW: TEST cmd to SAP 00
    GW-->>PC: TEST rsp
    PC->>GW: XID cmd (null)
    GW-->>PC: XID rsp (null), which invites the PC's XID3
    PC->>GW: XID3 cmd: pre-negotiation, role negotiable, CP PS2M70, rw 1
    GW-->>PC: XID3 rsp: negotiation proceeding, higher node ID
    PC->>GW: XID3 cmd: role secondary
    GW-->>PC: XID3 rsp: role primary
    Note over PC,GW: 802.2 type 2 (LLC2): the primary brings the link up at once
    GW->>PC: SABME
    PC-->>GW: UA
    Note over PC,GW: SSCP sessions (expedited flow)
    GW->>PC: ACTPU (00 to 00)
    PC-->>GW: +RSP ACTPU
    GW->>PC: ACTLU (00 to 02)
    PC-->>GW: +RSP ACTLU, CV X'0C' = SLU enabled
    opt with --uss
        GW->>PC: USS logon message, plain EBCDIC text
        PC->>GW: LOGON APPLID(SNAHOST)
    end
    Note over PC,APP: LU-LU session (01 to 02)
    APP->>PC: BIND (LU type 2, 24x80, non-negotiable)
    PC-->>APP: +RSP BIND
    APP->>PC: SDT
    PC-->>APP: +RSP SDT
    APP->>PC: Erase/Write SNAHOST screen (RU chain, Begin Bracket + Change Direction)
    PC->>APP: ENTER + "TIME" (Change Direction)
    APP->>PC: Erase/Write with the answer
    PC->>APP: PF3
    APP->>PC: UNBIND
    PC-->>APP: +RSP UNBIND
    Note over PC,GW: back to the SSCP: USS message again with --uss.<br/>Ctrl-C on the host: DACTLU, DACTPU, then DISC
```

## Session states

How snahost moves through a connection, in the style of a TCP state
diagram. Each transition is labelled with the event that triggers it and,
after the slash, what snahost does.

```mermaid
stateDiagram-v2
    [*] --> Listening
    state "Listening" as Listening
    state "XID exchange" as XID
    state "Link setup (SABME sent)" as Setup
    state "LLC2 link up" as LinkUp
    state "SSCP-PU active" as PU
    state "LU disabled" as LUoff
    state "SSCP-LU active" as LU
    state "BIND sent" as Bind
    state "SDT sent" as SDT
    state "Data traffic" as Data

    Listening --> XID: TEST, null XID / answer both
    XID --> XID: XID3 negotiating / XID3 reply
    XID --> Setup: peer says secondary / SABME
    XID --> LinkUp: peer SABME / UA
    Setup --> LinkUp: UA / ACTPU
    Setup --> Listening: DM or no UA
    LinkUp --> PU: +RSP ACTPU / ACTLU
    PU --> LU: +RSP ACTLU, SLU enabled
    PU --> LUoff: +RSP ACTLU, SLU disabled
    LUoff --> LU: NOTIFY enabled, or re-ACTLU
    LU --> Bind: auto-BIND, or LOGON with --uss
    Bind --> LU: -RSP BIND
    Bind --> SDT: +RSP BIND / SDT
    SDT --> Data: +RSP SDT / first screen
    Data --> Data: 3270 input / screen
    Data --> LU: PF3, LOGOFF, UNBIND
    LinkUp --> Listening: DISC, DM, T1 retries exhausted
    Data --> Listening: link lost
```

## Running it

Run the self-test. It uses a simulated PS/2 that replays frames recorded
from real OS/2 1.3 EE, and needs no hardware or root:

```bash
python3 -m unittest discover -v -s tests
```

Find the wired Ethernet port. Wi-Fi will not carry 802.2 frames reliably,
and the host's made-up MAC address can't be used on Wi-Fi at all.

```bash
networksetup -listallhardwareports
```

Start the host. Root is needed for `/dev/bpf`. Pass the destination address
exactly as typed into Communications Manager:

```bash
sudo python3 -m snahost -i en5 --cm-address 4000ECA20080 --uss -v --log snahost.log
```

Without `--cm-address` or `--mac`, snahost answers only on the
interface's own address and warns at startup that a PC set up with any
other destination address won't be heard.

`--cm-address` answers on every way CM might convert the address it was
given (as entered, bits reversed per byte, bits reversed per half-byte)
and logs `*** ... is talking to ... ***` for the one it actually uses.
OS/2 1.3 EE reverses per byte, so `4000ECA20080` arrives at
`02:00:37:45:00:01`. `--mac` sets one explicit address instead.

There are a lot of options, so [tools/launcher.html](tools/launcher.html)
builds the command for you. Open it in a browser and pick a ready-made
setup, or tick what you want; it gives the command to start snahost, the
c3270 command to connect, and what to type to log on, each with a Copy
button. It also lists every option.

```bash
open tools/launcher.html
```

Other options:
- `--uss` shows a VTAM-style logon message; without it, the terminal is
  bound to SNAHOST straight away.
- `-v` adds an SNA trace, and `-vv` adds every LLC frame.
- `--query` probes the terminal: the BIND asks for the extended data
  stream (PSERVIC byte 1 = X'80', as in the NSX32702 logmode) and, after
  SDT, a Read Partition Query goes out. The log then shows the decoded
  Query Reply (colours, highlighting, character sets, screen sizes, and
  DFT file-transfer support) plus its raw hex, and `WHO` shows a summary.
  If CM refuses that BIND or the query, or doesn't answer within 5 s,
  snahost carries on without it.
- `--screen auto` uses a bigger screen when the terminal has one. The
  BIND leaves the alternate screen size to the terminal (screen size
  X'03'), the Query Reply says what it is, and the SSH gateway is laid
  out to fill it, for example 41 terminal rows on PCOMM's 43x80 or 132
  columns on 27x132. It implies `--query`. OS/2 1.3 CM reports the
  model set in its session: model 2 stays at 24x80, and model 3 (32x80)
  fills a VGA display without scrolling. `--screen 43x80` (any ROWSxCOLS) sets the
  alternate size without asking. The default is `24x80`.
- `--console` serves the operator console, a live web page, at
  `http://127.0.0.1:3270/` (see below). `--console 8080` picks another
  port.
- `--sniff` logs every 802.2 frame on the wire.
- `--screens` prints each screen as text.
- `--version` prints the version.
- Ctrl-C shuts down cleanly: UNBIND, DACTLU, DACTPU, then DISC.

## TN3270: the same applications over TCP

Not everyone has a PS/2 and an 802.2 network. `--tn3270` serves the same
applications (SNAHOST, the SSH gateway and NEWS) to any TN3270 emulator,
such as x3270, c3270, wc3270, Vista or Mocha. It needs no root and no
`-i`:

```bash
python3 -m snahost --tn3270 --ssh --news
```

```bash
c3270 127.0.0.1:2323
```

(`brew install x3270` installs c3270 and x3270 on a Mac.)

- **Protocol:** plain TN3270 (RFC 1576): Telnet terminal type, then binary
  and end-of-record both ways.
- **Screen size:** from the terminal model. IBM-3278-2 is 24x80, -3 is
  32x80, -4 is 43x80 and -5 is 27x132. An `-E` (extended) model also gets a
  Read Partition Query, for colours and box drawing.
- **Plain models:** a type without `-E` gets no colour or highlighting
  orders, and box drawing falls back to `-`, `|` and `+`. Older
  emulators show a blank screen for orders they don't know.
- **Logon:** each connection starts at a 3270 USS screen: `LOGON
  APPLID(...)`, and `LOGOFF` disconnects.
- **Attn:** Telnet Interrupt Process (or Break) is the 3270's Attn key.
- **No half-duplex:** snahost can write at any time, so NEWS stays live
  while you type, and has no PF13=Live key.
- **The operator console** shows TN3270 connections next to the SNA ones,
  screen mirror included.

`--tn3270 PORT` picks another port (the default is 2323; clients such as
PCOMM's Telnet3270, which can't be given a port, need `--tn3270 23`, which
needs root). `--tn3270-bind` lets other machines in: give the Mac's
address on that network, or an interface name such as `en6` for its
current address (`0.0.0.0` opens every network). There is no password: anyone
who can reach the port can use the applications, including the SSH
gateway with your ssh keys and agent. snahost warns about this at startup.
Keep it on 127.0.0.1 unless you trust the network.

`-i` and `--tn3270` work together: the PS/2 over SNA and emulators over
TCP, at the same time.

### Older emulators: IBM TCP/IP 2.0 for OS/2

The `tn3270` and `PMANT` clients in IBM TCP/IP 2.0 for OS/2 were written
for VM and MVS TCP/IP, which send the channel form of the 3270 commands
(`05` for Erase/Write) rather than the SNA form (`F5`). They show a blank
screen for the SNA form. `--tn3270-channel` sends the channel form; x3270
and most later emulators take either, so it is safe to leave on:

```bash
sudo python3 -m snahost --tn3270 23 --tn3270-bind en6 --tn3270-channel --news
```

They announce IBM-3278-2, so the screens are plain (see above). CM and
PCOMM sessions over 802.2 are not affected by either change.

## NEWS: weather, markets and headlines

`--news` offers a third application at the USS logon,
`LOGON APPLID(NEWS)`: a live world news screen in the style of `btop`,
written as a real 3270 application with colour, the APL box-drawing
characters, and the whole screen on a bigger terminal (43x80 on PCOMM).

```bash
sudo python3 -m snahost -i en6 --cm-address 4000ECA20080 --uss --news
```

- **Weather:** now, wind, and the next few days, from
  [Open-Meteo](https://open-meteo.com/).
- **Markets:** price, change and a one-week trend for each ticker,
  delayed, from Yahoo Finance's chart data. That source is unofficial and
  could change; the panel then shows STALE.
- **Headlines:** from any RSS or Atom feeds, newest first. Each feed
  gives at most its 15 newest (`"per_feed"`), so a busy feed doesn't
  crowd out the rest. (Reuters has had no public feed since 2020; The
  Globe and Mail's are at
  `https://www.theglobeandmail.com/arc/outboundfeeds/rss/category/<section>/`.)
  Other English-language world news feeds that work (checked December
  2026; The Asahi Shimbun and Kyodo have no English feed):

  | Name | Feed |
  |---|---|
  | Al Jazeera | `https://www.aljazeera.com/xml/rss/all.xml` |
  | The Japan Times | `https://www.japantimes.co.jp/feed/` |
  | The Mainichi | `https://mainichi.jp/rss/etc/english_latest.rss` |
  | Nikkei Asia | `https://asia.nikkei.com/rss/feed/nar` |
  | South China Morning Post | `https://www.scmp.com/rss/91/feed` |
  | CNA (Singapore) | `https://www.channelnewsasia.com/rssfeeds/8395986` |
  | Times of India | `https://timesofindia.indiatimes.com/rssfeedstopstories.cms` |
  | ABC News (Australia) | `https://www.abc.net.au/news/feed/51120/rss.xml` |
  | DW | `https://rss.dw.com/rdf/rss-en-all` |
  | France 24 | `https://www.france24.com/en/rss` |

- **On a wide screen** (120 columns or more, such as 27x132), a third
  panel: **WORLD CLOCKS**, the weather's own place first (in its own
  time zone), then the `"clocks"` cities, with times in yellow by day
  and blue by night, and today's sunrise, sunset and daylight there.
  When the boxes are at the side, it goes below the markets, on 80
  columns too if there's room. `"side": ["clocks", "network"]` has it
  take turns every 20 seconds (`"side_secs"`) with **NETWORK**: each PU
  and the LUs in session (with their application and screen size), the
  TN3270 port and its connections, and the frame and PIU counts.
- **Bluesky and Mastodon posts** from the accounts in `"social"`:
  `@name.example` for Bluesky, `@name@server` for Mastodon. No account
  or login is needed: both have public APIs for public posts. Each
  account gives its own posts (not reposts, boosts or replies) and at
  most its 15 newest, and the headlines pane takes turns between
  **HEADLINES** and **POSTS** each time the dashboard comes back. A post
  takes as many lines as its text needs, up to 6 (`"post_lines"` in
  `"display"`), and a page holds as many as fit. Posts are numbered after the headlines, so typing a
  post's number shows the whole post. A Mastodon post behind a content
  warning shows only the warning, and Bluesky posts labelled as adult
  or graphic are left out. With the keyboard, PF8 pages from the
  headlines on to the posts.

None of the sources needs an API key. A background thread fetches each one
on its own schedule (weather every 15 minutes, markets every 5, news and
posts every 10) with `curl`, run as the user who ran sudo, never as root. The SNA
side never waits for the internet. A source that fails keeps showing its
last data, marked STALE.

The screen starts **LIVE**: snahost keeps the half-duplex direction, so the
keyboard stays locked, the clock ticks every second and new data appears
by itself. LIVE mode keeps moving, so a screen left on it doesn't burn
in:

- **The headlines crawl** across the dashboard, under the title.
- **The boxes go round the screen.** Each time the dashboard comes back,
  the weather, markets and third panel move one place clockwise: across
  the top, then stacked down the right side (the headlines beside them,
  two lines each), across the bottom, then down the left. For the second
  half of the round the title bar and the crawl are at the bottom, and
  the status line moves to the right. Attn, or a story, brings them back
  to the top. On 80 columns the markets drop their change and sparkline
  at the side, and there is no third panel.
- **The screens take turns:** the dashboard, then the **WIRE**, which
  picks a story and types it out a few characters at a time, up to three
  pages, then a **big clock** with the date and weather.
- **The screen saver:** left on LIVE for 20 minutes, the screen goes dark
  but for a small clock, the weather and one headline, which move every
  15 seconds. Attn wakes it, back to LIVE.

The WIRE and the story view show the **full story** where they can.
snahost fetches each story's web page in the background, one every few
seconds, and keeps the paragraphs that read like the story, leaving out
menus, captions and adverts. When a page gives nothing usable (a paywall,
a page built by scripts, a video), the feed's summary is shown instead.

Each live frame sends only the rows that changed and asks the terminal
for a definite response; the next frame waits for it. So the screen goes
as fast as the line allows: a crawl step is about 120 bytes, which a
9600 bit/s SDLC line carries in a tenth of a second. And as fast as the
terminal allows: after each frame snahost waits as long again as the
terminal took to answer it, so a 386 drawing a 32x80 screen in PCOMM
spends about half its time on NEWS and stays usable, while a quick
terminal keeps the full frame rate. `"rest"` sets how long again: 2.0
leaves a slow terminal two thirds of its time, 0 turns this off.

**Attn** (Esc on OS/2 CM) hands the keyboard over. On the WIRE it opens
the story being typed. Then:

| Key | Does |
|---|---|
| a number, then ENTER | shows that story: title, full text or summary, and link |
| PF7 / PF8 | previous / next page of headlines (or story) |
| PF19 / PF20 | previous / next page of a long story |
| PF5 | fetches everything again now |
| PF13 | back to LIVE |
| PF3 | back from a story; from the headlines, logs off |

Settings live in `~/.config/snahost/news.json` in your home directory
(`--news-config FILE` reads another file). Anything left out keeps its
default; the defaults are BBC World, The Guardian (World), NPR and
Hacker News, IBM, Apple,
Microsoft and three US indices, and the weather for Poughkeepsie, NY,
home of the IBM mainframe:

```json
{
  "location": {"name": "Toronto", "lat": 43.65, "lon": -79.38},
  "tickers": ["IBM", "AAPL", "^GSPC", "^GSPTSE"],
  "names": {"^GSPTSE": "TSX"},
  "feeds": [["BBC", "https://feeds.bbci.co.uk/news/world/rss.xml"],
            ["NPR", "https://feeds.npr.org/1001/rss.xml"]],
  "social": ["@bsky.app", "@Mastodon@mastodon.social"],
  "refresh": {"weather": 900, "markets": 300, "news": 600, "social": 600},
  "clocks": [["LONDON", "Europe/London"], ["TOKYO", "Asia/Tokyo"]]
}
```

`--news-headlines` leaves out the WIRE, so LIVE shows only the headlines
and the clock. A story still opens when you type its number.

LIVE mode's settings go in `"display"`; these are the defaults. A
`"rotation"` of just `["dash"]` keeps the dashboard up (moving the boxes
every `"dash_secs"`), `"crawl_cps": 0` stops the crawl, `"orbit": false`
keeps the boxes at the top. The screen saver comes on only then: while
the boxes go round they keep the screen from burning in without it
going dark, as a display nobody types on (such as a
[kiosk3270](https://github.com/thenetworkinglab/kiosk3270) screen)
wants. With `"orbit": false`, `"saver_minutes": 0` turns it off too.
`"articles": false` (at the top level) fetches no story pages. A site
that turns its pages away is left alone for the rest of the run after
one 403 (as paywalled papers send) or three 401s in a row; its stories
keep the feed's summary.

```json
{
  "articles": true,
  "display": {"rotation": ["dash", "wire", "clock"],
              "dash_secs": 60, "clock_secs": 20,
              "type_cps": 60, "wire_pages": 3, "page_hold": 6,
              "crawl_cps": 6, "post_lines": 6,
              "side": ["clocks"], "side_secs": 20,
              "orbit": true,
              "saver_minutes": 20, "saver_move": 15,
              "frame": 0.25, "rest": 1.0}
}
```

Feed text is made plain for the 3270: tags and entities removed, curly
quotes and dashes straightened, and characters code page 037 lacks
reduced to their base letter or dropped.

## CHAT: the terminals talk to each other

`--chat` offers one more application at the USS logon,
`LOGON APPLID(CHAT)`: one chat room for every terminal on snahost, the
PS/2s over SNA and TN3270 emulators alike.

```bash
sudo python3 -m snahost -i en6 --cm-address 4000ECA20080 --uss --tn3270 --chat
```

- **Your name:** the first screen asks for one (up to 12 letters, digits,
  `-` and `_`); ENTER alone keeps the terminal's name, such as `LU02` or
  `TN1`. `LOGON APPLID(CHAT) DATA(name)` skips the question. A name
  someone else has gets a number on the end.
- **On a PS/2 (SNA)** the session is half-duplex, and CM refuses writes
  while it has the keyboard, so the screen is LIVE as NEWS's is: snahost
  keeps the direction, the keyboard is locked, and new messages appear
  as they arrive. **Attn** (Esc on OS/2 CM) hands the keyboard over:
  type a line and ENTER sends it, and the screen goes live again. ENTER
  alone goes back to live without sending anything.
- **On a TN3270 emulator** the keyboard is always free, and messages
  appear while you type.
- **Keys and commands:** PF7/PF8 look back and forward (ENTER goes back
  to the newest), PF3 leaves. `/ME waves`, `/NICK newname`, `/WHO`.
- **Memory only:** the room keeps the last 500 messages while snahost
  runs, so someone who joins sees the recent conversation. Nothing is
  written to disk, and it's all gone when snahost stops.

Each update asks for a definite response and the next waits for it, as
NEWS's live frames do, so the 55SX's 9600 bit/s SDLC line is never sent
more than it can carry. The operator console's APPL column shows
`CHAT`.

## Operator console

`--console` turns the Mac into something that looks like the mainframe
the PS/2 thinks it is talking to. Open `http://127.0.0.1:3270/` in a
browser while snahost runs. For a window with no browser toolbar, use
Chrome's app mode:

```bash
open -na "Google Chrome" --args --app=http://127.0.0.1:3270/
```

The page is styled after the System/360 and System/370: light gray
painted panels with Helvetica legends, and a "System MAC" nameplate with
the MAC in outline, as the 360's was. The outline is Rockwell, the macOS
font closest to City, which the IBM logo was drawn from. It is laid out for 1920x1080 and scales to fit the window. It
shows:

- **A front panel.** Its lamps are driven by real traffic:
  - SYSTEM is lit while a PU is attached.
  - WAIT is lit while no PIU has moved for a moment.
  - The four 16-lamp registers count frames and PIUs in and out, in
    binary. Bit 0 is on the left, as IBM numbers bits. As on the 360,
    the bulbs sit in the panel under dark roller strips that name each
    row and number its bits.
  - A row of lamps follows each LU through ACTLU, BIND, SDT and data
    traffic.
  - Mechanical counters show bytes in and out and the number of sessions.
  - The LOAD UNIT switches, drawn after the 360's (clear dials turning
    over a black index wedge), are set to the LU's address.
- **A throughput meter,** an analog panel meter showing the traffic in
  and out in bits per second, on a logarithmic scale from 100 bit/s to
  16 Mbit/s (Token Ring's top speed). The red zone is beyond 10 Mbit/s
  Ethernet. The needle is a damped spring, so it swings and settles like
  a real movement.
- **The terminal's screen, as a mirror.** It shows each 3270 screen
  snahost sends, in the colours a 3279 would use, including 43x80 and
  other alternate sizes. Text typed into the terminal shows up after
  ENTER. Non-display fields, such as passwords, stay blank. With more
  than one terminal, tabs switch between them; AUTO follows the one that
  changed last.
- **The status line** under the screen (the 3270's operator information
  area). It shows the keyboard-lock indicator (X SYSTEM
  while the host has the direction), WATCH for PF13, and FILE XFER
  during a transfer.
- **The sessions,** each typed on a punched card. Each one lists the
  node type from its XID, the application, the screen size and what the
  Query Reply said.
- **IND$FILE transfers,** shown as a tape unit whose reels wind across
  as the file goes, with direction, file, bytes, rate and result.
- **The log and the PIU trace,** printed on green-bar and blue-bar
  tractor-feed paper, with warnings in red ribbon. Log lines get
  era-style message numbers (`SNH123I`), which are the same for the same
  message on every run.
- **Drum counters:** time of day, a usage meter (snahost's uptime), MIPS
  ("messages in per second", PIUs from the PS/2) and a KEYBOARD LOCKED
  count, one for every AID key the terminal has sent.

**IPL** really re-IPLs: snahost ends the LU-LU sessions (UNBIND), sends
DACTLU for each LU and DACTPU for the PU, then activates everything again
from ACTPU, as if the host had just been loaded. The LLC2 link stays up.
The LOAD lamp stays lit until the LUs are active again. EMERGENCY PULL is
still just for fun: it asks if you're sure, and does nothing.

The **ANIMATION** switch, next to IPL, freezes the lamps, meters and
counters while the screen mirror, the printer and the trace stay live.
The page remembers the setting.

IPL is the console's only action. It listens on 127.0.0.1 only, and it
refuses requests that don't name the host as `127.0.0.1`, `localhost` or
`[::1]`, which protects against DNS rebinding. IPL also needs a random
token that snahost puts in the page at startup (another web site can't
read it), and a local Origin; the action is queued and carried out by
snahost's main loop. The page has no external assets.

Because the page is meant to be filmed, it masks MAC addresses (all but
the vendor part), `user@host`, IPv4 addresses and home-directory names.
PUs are shown as PU1, PU2 and so on. `--console-reveal` shows everything.
The screen mirror is not masked: it is whatever the PS/2 itself is
showing.

The screen mirror is drawn in the [3270 font](https://github.com/rbanffy/3270font)
by Ricardo Bánffy and others, derived from x3270's. It is included as
`snahost/fonts/3270-Regular.woff` under its own BSD 3-Clause licence,
in `snahost/fonts/LICENSE-3270.txt`.

## Terminal gateway (SSH over SNA)

With `--ssh`, snahost offers a second application, `SSH`, next to
`SNAHOST`. It is a 3270-to-VT100 protocol converter: it runs `ssh` on a
pseudo-terminal on the Mac and shows that terminal on the PS/2's 3270
session, with colour. That makes it possible to run a full-screen program
such as Claude Code on another machine from OS/2.

```bash
sudo --preserve-env=SSH_AUTH_SOCK python3 -m snahost -i en5 --cm-address 4000ECA20080 --uss --query --ssh -v --log ssh.log
```

On the PS/2, at the USS logon message, type:

```
LOGON APPLID(SSH) DATA(user@host)
```

Without `DATA(...)` the gateway asks for the destination. `--ssh-dest`
fixes it, and `--term-cmd` runs a different command, for example
`--term-cmd "ssh -t {dest} claude"` to go straight into Claude Code, or
`--term-cmd "zsh -l"` for a shell on the Mac itself.

**The screen:** rows 1–22 are the remote terminal (22x80), row 23 is a
status line, and row 24 is the `===>` input line. With `--screen auto` on
a bigger screen, the remote terminal gets every row but the last two.

**Keys.** A 3270 sends nothing until ENTER or a PF/PA key, so:

| 3270 key | Sends |
|---|---|
| ENTER | the typed text, then Return |
| PF2 | the typed text, without Return |
| PF3 | Esc (interrupts Claude Code) |
| PF4 / PF5 | Tab / Shift-Tab |
| PF6 | Ctrl-D |
| PF7 / PF8 | Up / Down |
| PF9 | Backspace |
| PF10 / PF11 | Left / Right |
| PF12 | the typed letters as Ctrl keys: `x` then PF12 is Ctrl-X |
| PF13 | like ENTER, then watch: keep updating until Attn |
| PF19 / PF20 | scrollback: a page back / forward (any other key returns) |
| PA1 | Ctrl-C |
| PA2, CLEAR | redraw the screen |
| PF1 | the status line: key help, more keys, session details |
| Attn | nothing sent; unlocks the keyboard while output is still coming |

On OS/2 1.3 CM's default keyboard, PA1 is Alt+Insert and Attn is Esc.

**Direction.** The 3270 session is half-duplex flip-flop: only the side
holding the direction may send. After each key, snahost holds it and
sends the program's output as it arrives, while the keyboard stays
locked (CM shows `X SYSTEM` in its bottom row). Once the program has
been quiet for half a second, the keyboard unlocks. Output that arrives
after that waits for your next key; PA2 shows it. The Attn key (CM sends
it as an SNA SIGNAL) unlocks the keyboard at once, so you can type, or
press PF3 for Esc, while a program is still busy. `--term-hold SECONDS`
unlocks it after that long even while output keeps coming.

**Scrollback (PF19/PF20).** Lines that scroll off the top of the
terminal are kept (the last 2000). PF19 (Shift+F7 on CM) looks back a
page of 20 lines and PF20 forward; the status line says where you are.
Output that arrives meanwhile doesn't move the view. Any other key goes
back to the live screen and does what it normally does. Full-screen
programs on the alternate screen (vim, top, less) add nothing to it.

**Watch (PF13).** Programs that redraw on a timer, such as `top`, pause
between frames for longer than that half second, so normally the
keyboard comes back between frames and later frames wait for a key. PF13
works like ENTER (with nothing typed it sends nothing) but keeps the
keyboard locked and the screen updating, however long the pauses, until
you press Attn. The status line says so while it lasts.
`--term-flow free` sends updates at any time, but OS/2 1.3 CM refuses
them with sense 081B (receiver in transmit mode): the session is
half-duplex, and while CM holds the direction it may not receive. snahost
then switches that session back to the normal behaviour and redraws at the
next key.

**Colour.** Terminal colours are matched to the 3270's seven: default text
is green, bold white, dim grey blue, and a coloured background becomes
reverse video in that colour.

**Box drawing.** When `--query` shows the terminal has Graphic Escape
(OS/2 1.3 CM does, with the APL set, code page 310), lines, corners, half
blocks and arrows are sent as GE characters from that set. Rounded and
heavy corners become plain ones, and the quarter blocks in Claude Code's
logo become the nearest half or full block. Without GE (`--term-ge off`,
or no `--query`), boxes are drawn with `+ - |` and big blocks as solid
reverse-video cells. Other characters EBCDIC lacks are drawn with what it
has, such as `*` for bullets.

**Security.**
- `ssh` runs as the account that ran `sudo`, never as root, with that
  account's keys, `~/.ssh/config` and `known_hosts`.
- `--preserve-env=SSH_AUTH_SOCK` lets it use your ssh-agent.
- When ssh asks for a password, the input line becomes non-display. But
  everything typed on the PS/2 crosses the LAN to the Mac as plain
  EBCDIC: SNA here has no encryption.

**When the session ends.** Logging off, an UNBIND, losing the link (within
about 40 seconds of the PS/2 going quiet), Ctrl-C, `kill`, or closing
snahost's terminal window all end the program: it gets SIGHUP, as when an
ssh window is closed, and SIGKILL a second later if it ignores that. The
remote side then ends as any dropped ssh session does. To be able to pick
up where you left off instead, run the remote program under tmux, for
example `--term-cmd "ssh -t {dest} tmux new -A -s main"`.

### File transfer (IND$FILE)

While logged on to the gateway, CM's `RECEIVE` command fetches a file from
the machine you are connected to. From an OS/2 command prompt:

```
RECEIVE C:\HELLOPM.EXE A:'~/os2_app/build/hellopm.exe' BINARY
```

`A:` is the 3270 session's letter. CM types the matching
`IND$FILE GET ...` command into the gateway's input line (TSO style, all
upper case). The gateway keeps it away from the program, reads the file
with `cat` through the gateway's own ssh connection (its ssh opens a
shared connection socket, `~/.ssh/snahost-%C`, so there is no second
login), and sends it in DFT mode: after a Read Partition Query, as real
hosts send, it opens `FT:DATA`, inserts the file 1 KB at a time, closes
it, then opens `FT:MSG` and inserts `TRANS03 File transfer complete` (in
ASCII), which CM shows as the result. TSO names are upper case, so the
lower-case path is tried first, then the name as typed. A 2 KB program
takes well under a second.

- `BINARY` sends the file as it is. With `ASCII` the host does the
  translating, as CM's SEND and RECEIVE pages say ("Causes the host
  program to translate"): snahost converts the UTF-8 text to the PC's
  code page 437, and `CRLF` adds CR LF line ends (untested so far).
- Without a destination (a `--term-cmd` with no `{dest}`), the file is
  read from the Mac, as the sudo user.
- `SEND` works the same way the other round:

  ```
  SEND C:\HELLO.C A:'~/os2_app/src/hello.c' ASCII CRLF
  ```

  snahost opens `FT:DATA` for input, asks CM for record after record
  (Set Cursor + Get) until CM reports end of file, then writes the file
  with `cat >` (or `cat >>` for `APPEND`) through the same ssh
  connection. With `ASCII`, the text arrives in code page 437 and is
  stored as UTF-8; with `CRLF` too, CR LF line ends become Unix ones and
  a trailing DOS end-of-file (^Z) is dropped. The lower-case
  path is used.
- Each screen is laid out as real hosts write it (the VM/370 host in
  x3270's test traces, and the MVS 3.8 IND$FILE): the frame from position
  0, a four-byte unprotected field at 1914 with the cursor in it, and a
  non-display skip attribute at 1919 that hides the frame. CM ignores a
  frame without that small field and cursor; x3270 doesn't mind.
- Before the first frame snahost sends a Read Partition Query, as the
  real hosts in x3270's traces do right after the IND$FILE command, and
  waits for CM's Query Reply.
- OS/2 1.3 CM uses DFT although its Query Reply lists no DDM, and it
  ignores CUT-mode frames (RECEIVE gives up with TRANS010).
  `--xfer-mode cut` still offers CUT, laid out as real hosts write it
  (the VM/370 host in x3270's traces, and the MVS 3.8 IND$FILE), for
  other clients.
- For experiments: `--xfer-delay`, `--xfer-write write` (plain Writes),
  `--xfer-pad 100` (null-pad frames as the VM/370 host does),
  `--xfer-eb` (end the SNA bracket after each frame) and
  `--xfer-no-query`.
- How the final FT:MSG channel ends depends on the terminal. OS/2 1.3
  CM never answers its Close, so snahost sends it keeping the direction
  and redraws at once (`nocd`). IBM PCOMM 4.0 refuses that Close with
  sense 1003 and keeps its transfer message up until ENTER, and with the
  standard Close (`cd`) it keeps the direction, leaving the IND$FILE
  command in the input line; it works with no Close at all (`skip`).
  `--xfer-msg-close auto`, the default, picks `skip` for a PU 2.0 (XID
  format 0, node type 2, as PCOMM sends) and `nocd` otherwise.
- If CM stops answering for 10 seconds (it answers each screen within a
  fraction of a second, and gives up itself with TRANS010), the next key
  on the 3270 abandons the transfer and brings the terminal back.
- CUT mode is the only method CM 1.3 offers here (its Query Reply has no
  DFT). Each screen carries about 1 to 1.5 KB of the file.

## OS/2 1.3 EE setup

1. **Adapter and protocol.** The stack is `PROTMAN` + an NDIS MAC driver
   (`MACWD` for an SMC/WD 8003E/A) + `ETHERDD` (ETHERAND) + `LANDD`
   (802.2), tied together by `RUN=…\NETBIND.EXE`. All of it, including
   `PROTOCOL.INI`, lives in `\CMLIB`. In `PROTOCOL.INI`, the
   `[ETHERAND]` block's `Bindings=` must name the adapter's section, and
   the WD driver's RAM address is a segment (`0xDC00` = `DC000h`).
2. **3270 profile.** In OS/2 1.3 EE, 3270 over Ethernet exists only as
   **"ETHERAND Network via gateway 3270"**; direct LAN 3270 is
   Token-Ring only. Set:
   - **Destination address:** in Token-Ring form, e.g. `4000ECA20080`.
   - **Session A:** LU local address `02`, the snahost default
     (`--lu 2,3` adds more).
3. **Start Communications Manager** with that configuration. In the 3270
   window, Enter is right Ctrl, Reset is left Ctrl, and PF1–12 are F1–12.

## OS/2 2.11 with Communications Manager/2 1.11

OS/2 1.3 EE's Communications Manager doesn't run on OS/2 2.x. CM/2 1.11
does, over the LAN Adapter and Protocol Support (LAPS) from Network
Transport Services/2 1.02. It negotiates as a T2.1 node, reverses each
byte of the destination address as CM 1.3 does, and works the same way:
the USS logon, SNAHOST, the SSH gateway, NEWS and IND$FILE (CUT mode; its
Query Reply has Graphic Escape but no DFT).

**Where to find the software:**

- **CM/2 1.11** and **NTS/2 1.02:** at
  [fsck.technology](https://fsck.technology/software/IBM/OS2%20Applications/IBM%20Communications%20Manager%202%201.11/),
  with NTS/2 in its
  [Network Transport Services 2 1.02](https://fsck.technology/software/IBM/OS2%20Applications/IBM%20Communications%20Manager%202%201.11/Network%20Transport%20Services%202%201.02/)
  folder. Its "Utilities" disk image is unreadable there, but it isn't
  needed.
- **IBM TCP/IP 2.0 for OS/2:** on
  [WinWorld](https://winworldpc.com/product/ibm-tcp-ip-for-os-2/2x). The
  3.5" set includes its own LAPS disk.

1. **LAPS.** Run `LAPS` from NTS/2 Disk 1, install, then configure: the
   adapter is **Standard Microsystems EtherCard PLUS Micro Channel
   Adapters** (for an SMC/WD 8003E/A), with its MCA slot number, and the
   protocol is **IBM IEEE 802.2**. The Micro Channel driver reads its RAM
   address from the card's POS settings, so there is none to set. Reboot
   and check `C:\IBMCOM\LANTRAN.LOG`. The NTS/2 "Utilities" disk is not
   needed.
2. **CM/2 setup:** 3270 emulation over a LAN (IEEE 802.2):
   - **Network ID** and **Local node name:** any names of up to 8
     letters and digits; snahost doesn't check them.
   - **Local Node ID:** keep `05D`, and any 5 hex digits after it.
   - **LAN destination address:** `4000ECA20080`.
   - **Terminal sessions:** 1 (LU `02`; `--lu 2,3` for two).
   - **Printer sessions:** 0.

TCP/IP 2.0 for OS/2 can share the same LAPS: its own LAPS disk adds the
**IBM TCP/IP** protocol to the adapter next to 802.2. It warns that a
newer LAPS is installed; replacing it worked here. See
[Older emulators](#older-emulators-ibm-tcpip-20-for-os2) for its TN3270
clients.

## IBM Personal Communications 4.0 for Windows 3.1x

PCOMM works too, as a PU 2.0 (XID format 0, node type 2), and with
`--screen auto` it can use its bigger screen sizes. Its Telnet3270
session works over TCP/IP with [`--tn3270 23`](#tn3270-the-same-applications-over-tcp).

**Where to find the software:**

- **PCOMM 4.0:** on the Internet Archive at
  <https://archive.org/details/pcomm-4.0>.
- **IBM LAN Support Program 1.38** (the DOS 802.2 drivers PCOMM needs)
  came as a separately installable disk in the IBM OS/2 LAN Server 3.0
  ServicePak IP07060 (1995). A copy is on the "OS/2 Shareware BBS" CD
  archived at discmaster.textfiles.com: the
  [ServicePak readme](https://discmaster.textfiles.com/view/21562/29-Fixes_o.zip/ip07060.inf)
  and the
  [ServicePak itself](https://discmaster.textfiles.com/browse/21562/29-Fixes_o.zip/ip07060a.zip).
  The LSP disk is
  [`LSP138B1.DSK`](https://discmaster.textfiles.com/browse/21562/29-Fixes_o.zip/ip07060a.zip/LSP138B1.DSK),
  a SaveDskF image (volume label `IBMA2305L1`, a 720 KB disk).
  LOADDSKF can write it to a floppy, or discmaster serves each file on
  it separately. It has `DXMA0MOD.SYS`, `DXME0MOD.SYS`, `PROTMAN.DOS`,
  `NETBIND.COM` and the `DXMAID` installer, but no NDIS driver for
  Ethernet cards: use the card's own (Windows for Workgroups 3.11 already
  has `SMCMAC.DOS` for the SMC/WD EtherCard Plus).

1. **802.2 under DOS.** PCOMM's `VSLAND.386` needs the IBM LAN Support
   Program (LSP 1.3x) loaded from `CONFIG.SYS`: `PROTMAN.DOS`, the card's
   NDIS2 driver (`SMCMAC.DOS` for an SMC/WD 8003E/A), `DXMA0MOD.SYS`,
   `DXME0MOD.SYS` (802.2 over Ethernet), then `NETBIND` in
   `AUTOEXEC.BAT`. Without it PCOMM reports VSLAND010 and PCSDLC010.
2. **Its own PROTOCOL.INI.** Keep LSP's files in their own directory
   (`PROTMAN.DOS /I:C:\LSP`), with `[DXME0_MOD] Bindings=` naming the
   card's section. On Windows for Workgroups 3.11, a separate boot-menu
   entry with LSP alone and Windows started as `WIN /N` keeps WfW's
   network out of the way.
3. **The card's shared RAM.** On Micro Channel the driver uses the
   card's POS settings, and warns if `PROTOCOL.INI` differs. Put the
   real address in `RAMADDRESS` (the boot message shows it), and keep
   EMM386 off it (for example `X=C000-C3FF`). If EMM386 maps upper memory
   over the card's buffer, PCOMM shows a communication check (686) and
   nothing goes out on the wire.
4. **Session.** LAN via IEEE 802.2, S/390, destination address
   `4000ECA20080`, remote and local SAP 04, LU number 2, host code page
   037, no data compression. PIU size 265, PU ID and Block ID can stay at
   their defaults.

## SDLC through a Cisco router (DLSw+)

A PC with a synchronous adapter can reach snahost over SDLC, with no
change to snahost. A Cisco router polls the PC as SDLC primary and
uses DLSw+ local switching to carry the PU onto Ethernet as LLC2:

```
 PS/2 55SX (OS/2 1.3 EE)        Cisco AS2511-RJ                Mac (snahost)
 Multiprotocol Adapter/A  ──SDLC──>  Serial0 (DCE)  ──LLC2──>  4000ECA20080
 SDLC secondary, C1     CAB-232FC    DLSw+ local switching     on Ethernet
```

Tested with a PS/2 Model 55SX running OS/2 1.3 EE Communications
Manager, an IBM Multiprotocol Adapter/A, and a Cisco AS2511-RJ on IOS
12.0(25) IP Plus (`c2500-is-l.120-25.bin`) at 9600 bit/s. The router
answers for the PC with a format 0 XID (PU 2.0, IDBLK `000`), so snahost
treats it as it does PCOMM. ACTPU to BIND takes under a second.

**Router.** Serial0 is the DCE end and supplies the clock. `sdlc vmac`
gives the PC a MAC whose last byte is its SDLC address, so
`4000.3174.00C1` here, which appears on Ethernet as `02:00:8c:2e:00:83`
(bits reversed per byte). `sdlc partner` is snahost's address in the
same Token-Ring form CM uses. The parts that matter are below; the
whole working configuration, with notes, is in
[`examples/cisco-2511-sdlc-dlsw.cfg`](examples/cisco-2511-sdlc-dlsw.cfg).

```
bridge 1 protocol ieee
dlsw local-peer
dlsw bridge-group 1
!
interface Ethernet0
 bridge-group 1
!
interface Serial0
 no ip address
 encapsulation sdlc
 no keepalive
 clockrate 9600
 sdlc role primary
 sdlc vmac 4000.3174.0000
 sdlc K 4
 sdlc address C1
 sdlc partner 4000.eca2.0080 C1
 sdlc dlsw C1
```

IOS 11.2 mainline images don't support the AS2511-RJ (no interfaces
show up). With only 8 MB of flash, 12.0 IP Plus is a good fit.

**OS/2 1.3 EE.**

1. **Files.** Unpack `SDLCDD.SYS` into `C:\CMLIB` and `ACSSDDLC.DLL`
   into `C:\CMLIB\DLL` from the CM install disks. `UNPACK` takes a
   target directory, not a file name.
2. **CONFIG.SYS.** Add
   `DEVICE=C:\CMLIB\SDLCDD.SYS S 0 CFG=C:\CMLIB\3270SDLC.CFG`, naming
   the configuration CM starts with. Without it CM reports ACS0121.
3. **Adapter number.** EE 1.3 numbers SDLC adapters by their reference
   disk setting: `SDLC_1` is adapter 0 and `SDLC_2` is adapter 1, even
   with only one card. (CM/2's documentation says a lone card is always
   adapter 0; that's not true for EE 1.3.) A Sound Blaster at `388h`
   conflicts with `SDLC_1`.
4. **Configuration.** Copy an existing one
   (`COPY 3270TEST.CFG 3270SDLC.CFG`) and change it under
   **Advanced → Configuration**:
   - **SDLC DLC profile** for that adapter: load DLC yes, non-switched,
     secondary, station address `C1`, NRZI no (on the router too), modem
     rate full speed, maximum RU 256, send and receive windows 4 (the
     router's `sdlc K 4`).
   - **3270 profile:** its link uses SDLC, session A on LU local address
     `02`.
   - Turn off or delete any LAN DLC profile for a card that isn't there.

**Cabling.** The CAB-232FC DCE cable and router used here drove the
transmit clock on DB25 pin 15 but held the receive clock, pin 17, low.
The adapter then receives nothing, and the router shows `0 packets
input` with no errors while it polls. A small adapter fixed it: pins 2–8,
15 and 20 straight through, and the PC-side pin 17 jumpered to pin 15,
not connected on the cable side. The router runs both directions at
the same rate, so one clock can serve both.

**Reading `show interface serial0`:**

- **Polling, `0 packets input`, no errors:** nothing arrives. Check the
  clocks on pins 15 and 17, and `DTR` (pin 20) in the signals line.
- **`Serial0 is down`, `DTR=down`:** the PC isn't raising DTR, or the
  cable doesn't carry it.
- **`state is USBUSY`, many RNRs sent:** the SDLC side is up, but DLSw
  can't reach the partner. Check that snahost is running and that
  `sdlc partner` matches `--cm-address`.

**Checking the line from the PC.** [`tools/sdlcprob.bas`](tools/sdlcprob.bas)
is a QBasic program for DOS that drives the Multiprotocol Adapter/A
directly. It raises DTR and RTS, then reports whether the receive clock,
transmit clock and received data are toggling, and whether CTS and DCD
are on. That's how the missing receive clock was found, without a
breakout box. Run it with `QBASIC /RUN SDLCPROB.BAS` while the router's
port is configured. On a working link every line reads YES, and the
router shows `DTR=up RTS=up`.

## What real OS/2 1.3 EE Communications Manager needed

Learned on the first night with a PS/2 Model 70, in this order:

1. **Address:** CM reverses the bits of each **byte** of the destination
   address. (The help screen's example, which seems to reverse each
   half-byte, is misleading.)
2. **Framing:** DIX type `80D5`, a big-endian 2-byte length, a `00` pad
   byte, then LLC. EE 1.3 has no 802.3 option.
3. **Adapter binding:** a basic configuration can bind `[ETHERAND]` to the
   wrong adapter and give the wrong RAM address. CM then says "LAN adapter
   00 not installed".
4. **CM is a type 2.1 node, and the XID exchange decides everything.**
   - Answer its null XID with a null XID, and its XID3 with an XID3.
   - Win the role negotiation with a higher node ID, declare yourself
     primary, and send SABME **immediately**. CM retries for only
     about 100 ms, then flags the role field with control vector X'22'
     `001302`.
   - If you answer with a format 0 XID instead, CM falls back to plain
     type 2.0 behaviour: every LU reports "SLU capability disabled",
     BINDs are refused with 800F, and the 3270 window shows `COMM 695`.
5. **After a proper negotiation,** ACTLU comes back "enabled" and a
   standard BIND (DAF' = LU, OAF' = `01`, ODAI = 0) is accepted.
6. **SSCP-LU data is plain text:** CM displays it as plain characters, so
   USS messages are EBCDIC text with each line padded to 80 columns. While
   the SSCP owns the session, the status line shows `2B♀`.

7. **What the 3270 emulator supports** (from `--query`, model 2 on VGA):
   - Screen: 24x80, with the alternate size also 24x80.
   - The 7 extended colours, and blink, reverse and underscore
     highlighting.
   - Graphic escape into a second character set, LCID `F1`: CGCSGID
     963/310, the APL character set, which includes box-drawing
     characters.
   - No DDM query reply. That turned out not to mean what it seemed: see
     the next item.
8. **File transfer is DFT, despite the Query Reply.** CM's `RECEIVE`
   ignores CUT-mode frames, even laid out exactly as real hosts write
   them, and gives up with TRANS010 ("host has not responded"). It does
   answer DFT structured fields (Open `FT:DATA`, Insert, Close), and
   shows the closing `FT:MSG` text as the result only if it is in ASCII;
   in EBCDIC it prints junk under TRANS124. CM never answers the Close of
   `FT:MSG` (x3270 does), so the transfer counts as finished once that
   Close is sent; waiting for the reply made the next SEND or RECEIVE
   look like CM had given up. That Close keeps the direction, as a TSO
   host does to write `READY`, so the gateway redraws the screen at once
   and the command CM typed into the input line is gone.

## Troubleshooting

- **Nothing from the PS/2 in `--sniff` output:** check the cabling, the
  adapter binding in `PROTOCOL.INI`, and that the destination address is
  the Token-Ring form of the host's MAC.
- **The 3270 status line:**
  - `2B`: an SNA connection exists.
  - The next symbol shows who owns the session: `♀` for the SSCP, blank
    for nobody.
  - `X -f`: the terminal has no session it can send on.
  - `COMM 695` and `MACH 690`: no usable host session. In
    `\CMLIB\ERROR.DAT` they appear as originator `3270EM`, subtypes `2B7`
    and `2B2`.
- **Communications Manager's own views:** *Subsystem Management* shows
  each session (session A's SSCP-LU and LU-LU status) and each logical
  link.
- **Negative responses:** the log decodes their sense codes, for example
  `800F` (invalid address combination), `8009` (LU not active), `0821`
  (invalid session parameters).

## Layout

| File | What |
|---|---|
| `snahost/bpf.py` | raw Ethernet on macOS through `/dev/bpf` ioctls |
| `snahost/llc.py` | 802.3/80D5/802.2 frame codec, LLC2 link station (I/S/U frames, T1/Ti, REJ, go-back-N) |
| `snahost/sna.py` | FID2 TH, RH, PIU, chaining/reassembly, BIND, XID0/XID3, control vectors, sense codes |
| `snahost/ds3270.py` | 3270 data stream: screen builder, inbound parser, text renderer |
| `snahost/query.py` | Read Partition Query and the Query Reply decoder |
| `snahost/vt.py` | VT100/xterm screen emulator |
| `snahost/termapp.py` | the 3270-to-terminal converter (layout, keys, colours, direction) |
| `snahost/ptyproc.py` | the program on a pseudo-terminal, run as the sudo user |
| `snahost/indfile.py` | IND$FILE file transfer, host side, CUT mode (GET) |
| `snahost/host.py` | the host: XID negotiation, PU and LU session state machines |
| `snahost/app.py` | the demo application (HELP, TIME, WHO, ECHO, CLEAR, LOGOFF) |
| `snahost/console.py`, `console.html` | the operator console: web server, event stream and the page |
| `snahost/newsfeed.py` | NEWS data: weather, quotes and feeds, fetched in the background |
| `snahost/newsapp.py` | the NEWS 3270 application |
| `snahost/chatapp.py` | the CHAT room and its 3270 application |
| `snahost/tn3270.py` | the TN3270 server: Telnet negotiation, records, the USS screen |
| `examples/cisco-2511-sdlc-dlsw.cfg` | the working Cisco 2511 configuration for SDLC to snahost over DLSw+ |
| `tools/sdlcprob.bas` | QBasic line probe for the Multiprotocol Adapter/A (clocks, data, modem signals) |
| `tools/launcher.html` | builds the command line: open it in a browser |
| `tests/test_loopback.py` | a simulated PS/2 that exercises the whole stack |
| `tests/test_term.py` | the emulator, the colour mapping, and gateway sessions |
| `tests/test_console.py` | the console: masking, the screen mirror, published state, the server |
| `tests/test_news.py` | NEWS: feed parsing, the service with fake fetches, the screens |
| `tests/test_chat.py` | CHAT: the room, a PS/2 over SNA, two TN3270 emulators |
| `tests/test_launcher.py` | the launcher page lists every option |
| `tests/test_tn3270.py` | TN3270 with a scripted client over a real socket |

## License

snahost is free software: you can redistribute it and/or modify it under
the terms of the GNU General Public License as published by the Free
Software Foundation, either version 3 of the License, or (at your option)
any later version. It is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY. See [LICENSE](LICENSE) for the full text. Every
source file carries an `SPDX-License-Identifier: GPL-3.0-or-later` line.

The one exception is the bundled 3270 font, `snahost/fonts/3270-Regular.woff`,
which keeps its own BSD 3-Clause licence (`snahost/fonts/LICENSE-3270.txt`).

## Versioning

Versions are calendar based, `YYYY.MM.DD-N`, where `N` counts the releases
made that day. The current version is in `snahost/__init__.py`, and
`--version` prints it.

## Possible next steps


- Both PS/2s logged on at once: the Model 70 over Ethernet and the 55SX
  over SDLC, as two PUs.
- APPC (LU 6.2): CM is already a type 2.1 node, so peer sessions to a
  host-side transaction program, or between the two PS/2s.
- Port the host to a SPARCstation (SunOS `/dev/nit`, or Solaris DLPI in
  place of BPF).
