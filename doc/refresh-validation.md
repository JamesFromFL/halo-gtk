# Desktop refresh validation

The 0.2.0.dev0 refresh started at `f17c6ff`. The six passes below follow the
audit of that revision. Tests used disposable profiles, simulated Ring responses,
generated media and local connections. They did not sign in, contact cameras,
sound a Chime or change an alarm state.

## What changed

| Pass | Audit items | Behavior exercised |
| --- | --- | --- |
| 1 · Safety and privacy | A01–A06, A12, P01–P05, V01, E04 | Shared alarm status and alert freshness across a simulated suspend, conflicting camera permissions, explicit Stop, account recovery and unreadable preferences. |
| 2 · Files and recovery | R01–R05, R09, D01–D05, P09–P10 | Confirmed deletion and Save a Copy, MP4 structure checks, account-specific storage, preview clearing, interrupted activation and removal. |
| 3 · Controls and delivery | A07–A11, A13, P06–P08, R06 | One request per Chime test sound through the SDK, stale device rejection, readback, listener recovery, duplicate suppression and opening the intended event. |
| 4 · Live media | V02–V10 | Fifteen simulated minutes of renewal, stream and microphone shutdown, stalled input, valid screenshot frames and preview age. |
| 5 · Desktop experience | R07–R08, R10, U01–U07 | Camera selection, keyboard navigation, device search, incremental Activity and sensor updates, narrow layouts and large text. |
| 6 · Distribution and maintenance | D06–D09, E01–E03 | Staged updates, tray recovery, package validation, SDK contracts and cancellation of superseded camera, timeline, playback and link requests. |

The Ring client now delegates session ownership, push supervision and camera
history. Camera tiles and the recording player have separate lifetimes.
Each coalesced read keeps at most one active request and the latest waiting
request. Commands and saves have separate delivery rules.

## Local checks

- All 2,621 tests passed with Python 3.14.10, including native GTK and generated
  playback on a private Broadway display. All 199 warnings were deprecations
  from PyGObject or ring-doorbell.
- A separate service and SDK suite passed 352 tests on each
  of Python 3.11.15 and 3.14. The older secondary media stack correctly
  declined unsupported adapters. The production dependency pins are unchanged.
- All five pages and Settings were exercised at 360, 420, 600 and 980 pixels
  with Sans 11 and Sans 17. The [showcase](images/showcase/README.md) uses
  fictional scenes and device data.
- Populating 700 events took 103 ms. Appending 50 took a median 1.05 ms.
  Updating one of 350 sensors took a median 1.74 ms. These local timings
  cover model and widget updates before repaint.
- A disposable checkout passed installation, migration to managed releases,
  upgrade, rollback, removal, and launch of the restored checkout. Separate
  tests injected a dependency failure and a failure after advancing the branch.
- The source archive and wheel passed checksum, import and launcher checks.
  The installed tray icon registered again after restarting the private
  watcher. A proxy exercised the Flatpak bus permissions. Desktop metadata,
  schemas, dependency locks, lint and formatting passed. AppStream reports
  one advisory about capitalization in the existing application ID.

## Before a public release

1. Run the hosted workflows and the actual GNOME 50 Flatpak install and launch.
   The local machine lacked that runtime. Confirm file selection, keyring
   prompts and tray appearance on a desktop using the packaged app.
2. Check real camera preview age, push delivery, Chime audibility, talkback
   and sustained multi-camera playback under supervision. Alarm testing
   remains simulated. Coordinate any real device actions with the owner.
3. Repeat the [live measurements](live-renderer-benchmark.md) on a physical
   display and audio output. Generated video led audio by about 81–92 ms
   at the sinks. All views were released, but memory use grew over repeated
   six-stream runs. The fixture includes senders and receivers in one
   process. No fixed audio delay, allocator tuning or backend change was made.

## Updating an existing profile

Earlier unassigned Favorites stay accessible under **Settings → Earlier
Favorites**. Review names, layouts, monitoring selections and per-device alert
rules after signing in. MP4 checks validate container structure and cannot
guarantee that every frame decodes. See the [guide](guide.md) for recovery,
local storage and installation choices.
