# Halo guide

Installation, everyday use, privacy, device support, and maintenance for the
native Linux desktop app. For the product tour, return to the
[Halo README](../README.md).

- [Requirements](#requirements)
- [Installation](#installation)
- [Updates and removal](#updates-and-removal)
- [Using Halo](#using-halo)
- [Device controls and limits](#device-controls-and-limits)
- [Privacy and local data](#privacy-and-local-data)
- [Troubleshooting](#troubleshooting)
- [Development](#development)
- [License and project information](#license-and-project-information)

## Requirements

Halo is a Linux desktop client that connects directly to Ring. It does not
require Halo Server, Homebridge, or Scrypted. It needs an internet connection
and a Ring account with access to the devices you want to use. Recording
availability and control permissions depend on the device, account, region,
subscription, and Ring service behavior.

The project is currently on the **0.2.0 development series**. Ring's interfaces are private
and can change. Keep the official Ring app or keypad available for setup,
account management, and critical security workflows. Halo is not an emergency
monitoring service.

### Native desktop runtime

| Component | Requirement |
| --- | --- |
| Platform | Linux; current native qualification uses Arch Linux |
| Python | 3.11 through 3.14 |
| Dependency manager | `uv >=0.11.24,<1` for checkout installs. Managed installs use `0.11.24`. |
| Interface | GTK 4 and libadwaita 1.5 or newer |
| GObject bindings | Distribution-provided PyGObject, GdkPixbuf, GioUnix, Graphene, libnotify, and libsecret |
| Media | GStreamer 1.20 or newer, common codecs, and `gtk4paintablesink` |
| Audio output | PulseAudio or PipeWire-compatible output |
| Microphone | A PulseAudio-compatible source for the current talkback path |
| Credentials | A desktop Secret Service provider, such as GNOME Keyring or KeePassXC with Secret Service enabled |
| Source installation | Git and the native runtime above |

Install GObject introspection libraries through your distribution. Python
packages alone cannot supply the complete native runtime. Package names vary;
a distribution with an older libadwaita needs a supported newer package source
or distribution release. The installer checks required namespaces and media
elements before publishing desktop integration.

Halo's media compatibility checks currently target `ring-doorbell 0.9.14`,
`aiortc 1.15.0`, and `PyAV 17.1.0`. Install the committed lockfile rather than
upgrading these packages independently; Halo has version-specific integration
contracts with them.

The native qualification environment and separate bundled-runtime evidence are
recorded in the [desktop baseline](desktop-baseline-2026-11-16.md) and
[Flatpak guide](flatpak-packaging.md). Other Linux distributions are not
automatically qualified by those checks. There is no native Windows or macOS
installer in this project.

## Installation

Choose one installation profile:

| Profile | Best fit | Important behavior |
| --- | --- | --- |
| Managed installation | Recommended for everyday use | Each release has its own environment. Updates are staged and can be rolled back. |
| Checkout installation | Development and trying local edits | The launcher uses the checkout's `.venv`. Keep the checkout at the same path. |
| Experimental Flatpak | Trying the bundled GNOME 50 runtime | Local x86_64 build, separate sandbox data, and no host login-startup integration. |

### Arch Linux prerequisites

Install the native dependencies:

```sh
sudo pacman -S git curl python-gobject gtk4 libadwaita libnotify libsecret \
  gstreamer gst-plugins-base gst-plugins-good gst-plugins-bad gst-plugins-ugly \
  gst-libav gst-plugin-gtk4 gst-plugin-pipewire
```

Install the pinned uv release with its official standalone installer. You can
inspect the installer URL before running it:

```sh
curl -LsSf https://astral.sh/uv/0.11.24/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
uv --version
```

Managed installs, CI builds and Flatpak source generation use `0.11.24`.
Development checkouts and automated dependency updates can use newer
pre-1.0 uv releases.

Run native installers as your normal user. For either native profile, start
with a local checkout. Skip this step if you already have one.

```sh
git clone https://github.com/JamesFromFL/halo-gtk
cd halo-gtk
```

Both profiles install the `halo-gtk` launcher. If your shell cannot find it, use
`$HOME/.local/bin/halo-gtk` or add `$HOME/.local/bin` to your `PATH`.

### Managed installation

For staged releases and local rollback, run the following commands.

```sh
./scripts/install.sh --managed
halo-gtk
```

To migrate an existing checkout launcher, first close Halo, then explicitly
permit the migration:

```sh
./scripts/install.sh --managed --replace-checkout
```

The managed installer stages the selected **committed local revision** in its
final release directory, installs frozen dependencies, and validates the
runtime before activation. Uncommitted and untracked files are not packaged.
The original checkout launcher and desktop entry are backed up during an
explicit migration. Managed installation does not pull Git changes, stop
applications, or contact Ring.

The default release root is `~/.local/share/halo-gtk/managed`. You still launch
the app with `halo-gtk`. Each release needs space for its source, environment,
assets, logs, and dependency cache. See the
[managed installation guide](staged-install-design.md) for staging, recovery,
custom paths, process leases, and the precise rollback boundary.

### Checkout installation

```sh
./scripts/install.sh
halo-gtk
```

This profile runs the source in the checkout, including local edits. Each
install builds a fresh production environment with system site packages,
checks the lockfile, Python imports, desktop runtime and schema, then replaces
the checkout's `.venv`. The installer uses `flock` and Linux atomic directory
exchange. An unsupported filesystem leaves the current environment in place.
Store any custom development environment separately. Older or modified
environments may remain under the reported `.halo-install.*/candidate` path.
Review these backups before deleting them.
The installer publishes the launcher, desktop entry, icons, and GSettings
schema in your user directories. Keep the checkout where it was installed.
After moving it, rerun its installer to update the launcher.

### Experimental Flatpak

The current package is a local **x86_64 GNOME 50** candidate using Python 3.13,
not a Flathub release. Install Flatpak, flatpak-builder, and the GNOME 50 SDK and
runtime through your distribution's supported tools. From the checkout:

```sh
flatpak-builder --arch=x86_64 --force-clean --repo=flatpak-repo \
  flatpak-build packaging/flatpak/io.github.JamesFromFL.HaloGtk.json
flatpak install --user ./flatpak-repo io.github.JamesFromFL.HaloGtk
flatpak run io.github.JamesFromFL.HaloGtk
```

The manifest uses the current source checkout, including uncommitted files;
build from a reviewed commit when distributing it. Flatpak uses separate
private XDG paths for settings, internal media, and cache; it does not migrate
those files from a native installation. Its credentials are not necessarily
separate: when the desktop provider permits access, both profiles use the same
Halo Secret Service entries. Sign-out or token changes can affect another
profile using those entries. Actual keyring prompting depends on the provider.
The host login-startup option is unavailable in this candidate. For sandbox
permissions, qualification results, isolated test
installation, and dependency-source regeneration, see
[Flatpak packaging](flatpak-packaging.md).

## Updates and removal

### Checkout profile

From the original checkout:

```sh
./scripts/update.sh
```

The script requires a clean, tracked branch. Commit or stash your changes
first. It fetches the upstream revision and tests a fast-forward update in a
temporary checkout and desktop profile. The check can find GStreamer plugins
in your user data directory and uses a temporary plugin registry. Once the
checks pass, the updater requests a normal exit from this checkout's Halo
instance. Halo allows up to 30 seconds for current media saves, then closes
streams during shutdown. If the app remains busy, runs on a different desktop,
or predates the update action, let saves finish, close Halo normally and retry.

The first update from an older checkout runs its existing updater. If only
that check misses a working per-user plugin, include its directory in
`GST_PLUGIN_PATH` for that run. If you already use `GST_PLUGIN_PATH_1_0`,
append the directory there instead.

If final installation fails, the installer attempts to restore the previous
environment and checkout revision. A branch switch or new edits prevent
automatic revision recovery. This development profile has no persistent
rollback history. Use managed releases for that.

Running Halo can generate Python bytecode in the checkout environment.
Those cache files alone no longer cause a backup on each reinstall. If
the installer cannot verify an older or edited environment, it keeps the
backup and prints its location.

To remove its desktop integration:

```sh
./scripts/uninstall.sh
```

Removal checks that the launcher runs this checkout and the menu entry
points to that launcher. It skips missing files and accepts changes to menu
labels and icons. If either command points elsewhere, removal stops. It
removes matching launcher, desktop, icon, autostart and settings schema
files. It preserves the checkout, `.venv`, Ring session, settings,
cache, logs, Favorites, local history, and saved media. It is not a data-erasure
command.

### Managed profile

Advance your source checkout separately when you want a newer remote revision.
For example, on a clean checkout use `git pull --ff-only`, then:

```sh
./scripts/update.sh --managed
python3 scripts/managed_install.py status
```

Managed update stages and activates the checkout's committed revision without
fetching or including uncommitted changes. After success it keeps the current
and previous versions and cleans up verified inactive releases. If a desktop
file changed, review the named file. To preserve a private backup and regenerate
the standard files, use `./scripts/update.sh --managed --backup-and-replace`. If activation is deferred because Halo
is running, close it normally and activate the release identifier shown by
`status`:

```sh
python3 scripts/managed_install.py activate RELEASE_ID
```

To switch to the previous qualified release or uninstall managed integration:

```sh
python3 scripts/managed_install.py rollback
./scripts/uninstall.sh --managed
```

Rollback revalidates the previous runtime and switches code. It does not undo
OS library changes or restore shared user data. Uninstall restores the original
checkout launcher and desktop entry when migration saved them, otherwise it
removes managed integration. Owned release directories are removed; user data,
credentials, the private dependency cache, and recovery infrastructure are
preserved as described in the [managed guide](staged-install-design.md).

### Flatpak profile

Rebuild the reviewed source into the same `flatpak-repo` used for installation,
then update the installed app from its configured local repository:

```sh
flatpak update --user io.github.JamesFromFL.HaloGtk
```

To remove the user-installed application:

```sh
flatpak uninstall --user io.github.JamesFromFL.HaloGtk
```

This command does not request deletion of the application's sandbox data.
Native checkout and managed uninstall scripts do not manage Flatpak installs.

## Using Halo

Sign in through Halo's local account interface and complete any Ring
verification there. Do not put passwords, MFA codes, session tokens, or private
diagnostic material into an issue report.

The five main views are **Overview**, **Cameras**, **Activity**, **Devices**,
and **Security**. Navigation appears in the header on wide windows and a bottom
bar on narrow ones. **Alt+1** through **Alt+5** open those views in order.
Use **Alt+Left** to go back, **Ctrl+F** to search Devices and **Ctrl+,** for
Settings. The application menu lists the shortcuts under **Go To** and
beside the corresponding actions.

| View | What to use it for |
| --- | --- |
| Overview | Reported security state, camera previews, and recent camera alerts received anywhere in Halo during this session. Continue to Activity for history. |
| Cameras | All camera previews and device health. Choose a group of live streams and save a reusable layout. |
| Activity | Filter camera events, review available recordings, or open the separate Alarm history view. |
| Devices | Find cameras, Chimes, security sensors, Beams lights, light groups, and Intercoms across cached locations. Open a result to see its details or controls. |
| Security | Select a Ring location to review reported Alarm modes, transitions, sensor supervision, and health. |

Overview shows the three most recent camera alerts it can match to current
devices, with the local date and time Halo received them. An interruption in
live delivery can leave gaps. This summary stays in memory and clears when
you sign out. Opening Overview does not load recordings to fill the list.

Devices searches names, models, rooms, locations, and reported status where
available. Light groups are counted separately. To include a location’s
groups, select it in **Light Groups** and let the list load. Searching uses
the cached lists. Opening a camera result selects its controls without
starting a stream.

### Live cameras

The Cameras page shows every camera in your Ring inventory. Choose **Live Cameras**
to select which cameras stream together, then choose **Start Live**. The other cameras
continue to show available snapshots according to Ring privacy settings. Stop
monitoring to change the live group. Saved layouts restore the live selection
along with camera order and density. Overview uses the first three cameras
in the saved wall order. Move a camera into those positions and save the
wall to feature it on Overview.

Automatic preview requests pause when the page is hidden or the desktop
reports that the window is minimized or suspended. Visible pages check again
about every 30 seconds, or every five minutes for cameras running on battery.
A motion or doorbell event can refresh a visible tile sooner.

Live viewing on battery power stops after ten minutes. The **Still watching?**
reminder appears in the final 90 seconds. Other messages can briefly take
its place without extending the viewing time. Choose **Keep watching** to
start another ten minutes on that camera. The limit applies to both the
camera wall and focused view.

The camera wall offers Small, Medium, and Large densities, with Balanced
`4 / 2 / 1` or Dense `5 / 3 / 2` grid behavior. These describe layout columns,
not additional streaming capacity. Halo allows four simultaneous streams by
default; the six-stream setting in Advanced is experimental and reliability
depends on Ring, the devices, and your network.

Open focused live view for one camera. It shows an available still while the
stream connects, then offers volume, two-way talk, screenshots, and zoom/pan
from 100% to 250%. Available light and siren controls depend on the device's
reported capabilities. Listening and talkback also require current Ring audio
permission. The wall and focused view reuse compatible sessions where possible.

In live view and recordings, **Unmute** restores the volume you set before
muting. If you drag the slider to zero, it restores the level where you
started the drag.

**Back** leaves the focused view. A camera selected for monitoring can keep
running on the wall. **Stop** ends that camera in both views and releases
talkback. **Stop All** ends the other monitored streams too.

Hold the microphone button to talk and release it to stop. Halo lowers the
camera playback volume while you talk to reduce echo. With the button
focused, hold Space to talk. Moving focus away ends transmission. Halo allows
three seconds for a local sound device to start. Mute and unmute to retry if
the local audio output disconnects. Video continues while
the sound device is unavailable.

With layout editing enabled, focus a camera tile and use the arrow keys to
move it in the wall. In a zoomed video, focus the picture and use the arrow
keys to pan. When switching cameras at the stream limit, the next camera
waits for the previous connection to close.

### Recordings and local media

Opening a camera alert selects its camera and clears filters for that event.
An unavailable event is identified separately from a failed history request.
While instant alerts connect, a small icon in the header shows their status.
If the connection takes more than five seconds, Halo checks Ring for active
camera motion and doorbell alerts about every 15 seconds. A clock icon shows
when these checks are working. Short events can be missed and alerts may
arrive late. Check **Activity** for gaps. The checks stop automatically when
instant alerts reconnect. If both routes fail, Halo shows an offline warning.
**Settings → Account** lists camera alerts and Ring Alarm separately.

For recognized motion and doorbell alerts, Halo uses the arrival time if
Ring omits the event time. An alert can arrive without a recording ID.
In that case, Halo cannot select a specific recording for you.

Select **Refresh Activity** or press **F5** in Activity for the latest events
with the current filters. A failed initial load offers **Retry**.

When one camera's history is unavailable, Activity keeps the other cameras'
events. Select **Retry Cameras** to fetch the missing camera
from its last successful position. A recording playback error also offers
**Retry** so Halo can request the recording again. Each **Load Older Events**
request checks one page of up to 50 events per camera. When cameras cover
different time spans, a notice marks where the combined timeline may have
gaps. Loading older events can fill in days already on screen. A narrow filter may
need several pages to reach an older match. Local clips offer **Show in Folder**
and **Copy Local Path**.

Activity provides recording playback with previous/next navigation, scrubbing,
volume, fullscreen, and screenshots. Focus the seek bar and press the arrow
keys to move five seconds at a time. Fullscreen keeps the playback controls
and retry option available. You can copy an available recording URL,
download a clip or keep it as a local Favorite. Use the Ring app to delete a
cloud recording. Changing camera privacy leaves historical recordings and files
you already saved intact.

New clip names include the camera and local event time when available.
Halo leaves existing files in place. On startup it checks the current media
folders for interrupted saves. It can clean up temporary files over a day old
when file attributes identify Halo as the writer and the process has exited.

Progress appears below the window header. Select **Cancel** to stop an
active or queued save before Halo finishes writing the file.

Unstarring a Favorite or selecting **Delete local copy** asks for confirmation.
Choose **Save a Copy** to export a separate file to your recording folder and
keep the Favorite. **Delete Local Copy** permanently removes the archived video
from this computer. It leaves the Ring recording and separate exports alone.

Recording previews use verified HTTPS and a bounded child process for download,
decode, and conversion. Preview inputs are limited to 8 MiB of recording body
data and 4 MiB of image data; output is at most 1280×720 PNG. Slow, oversized,
unsupported, or canceled previews fall back to an available bounded snapshot.
Full recording saves require a public HTTPS destination and have a separate
512 MiB limit and one-hour job budget.
Save jobs can continue across navigation and offer cancellation. These process
limits are not a complete security sandbox.

### Settings and notifications

Settings categories are **General**, **Live View**, **Events**, **Storage**,
**Account**, and **Advanced**. Appearance can follow the system or use Light or
Dark, and the choice is saved locally. Native installations support optional
background behavior and login startup; desktop tray and notification behavior
also depend on your desktop environment.

Under **Events → Notification Rules → Configure**, choose quiet hours, a timed
snooze, and per-device rules. Quiet hours use this computer's local clock.
Enabled critical Alarm alerts bypass routine quiet-hour, snooze, and device
rules, but still respect the master notification and Alarm-alert switches.
Desktop policies may suppress them further. Rules affect Halo notifications,
not Ring recording, motion detection, lights, or Alarm modes. See
[notification rules](notification-rules.md) for exact behavior.

## Device controls and limits

Halo distinguishes a requested action, Ring accepting it, and a later reported
state. An accepted request is not proof of a physical change. A timeout or loss
of confirmation can leave an uncertain outcome even when Ring received the
command. Closing a view or signing out cannot recall a command already sent.

The expanded device controls below have synthetic protocol and lifecycle
coverage; that does not establish live compatibility with every model or
account. Read the focused guide before relying on a control.

| Device or workflow | Available behavior and important limits | Details |
| --- | --- | --- |
| Camera lights | Explicit On/Off requests with fresh reported outcomes. Native motion-light duration is read-only. There is no indefinite manual hold or repeating On keepalive. | [Camera lighting](camera-lighting.md) |
| Light Groups | Existing groups by Ring location, aggregate reports, members, and explicit 1-, 5-, or 15-minute On requests plus Off. Group reports do not prove every lamp's state; Off does not disable motion or schedules. Group creation/editing and schedules stay in Ring. | [Light Groups](light-groups-support.md) |
| Individual Beams lights | Qualified bridge-backed models have finite On choices and return-to-automatic behavior. Automatic is not forced Off. Controls default disabled; no permanent hold or brightness control is inferred from model names. | [Beams](beams-support.md) |
| Chimes | Qualified legacy Chime/Chime Pro models have volume Apply, explicit Ring/Motion sound tests, snooze/resume, and an automatic-nightlight setting when reported. After a sound request, confirm that the sound stopped before another setting or test. Unknown models and ownership stay read-only. | [Chimes](chime-support.md) |
| Alarm keypads | Qualified brightness Apply, a local control lock, and observed proximity. Controls start disabled and locked. The lock blocks Halo writes; it does not hold a brightness against other apps or users. Proximity expiry means no recent observed event, not a reported clear state. | [Keypads](keypad-support.md) |
| Intercom Audio and Video | Reported details, incoming call/unlock observations, and explicit entrance release with expiring confirmation. Acceptance does not prove opening or relocking. Audio-only calling, guest keys, and setup stay in Ring. | [Intercom](intercom-support.md) |
| Intercom Video | Qualified Video models offer explicit experimental Start/End, muted-by-default listening, and hold-to-talk. Starting can open or answer the media path. No background recording, automatic media start, or session renewal is provided; each session is capped at five minutes. | [Intercom Video](intercom-support.md#experimental-intercom-video) |

Camera, group, and Beams lighting actions share a bounded reservation: a busy
request is rejected rather than queued. Reported timers and timed requests still
need target-hardware validation; Halo does not claim a physical lamp switched
off merely because a requested interval elapsed.

### Ring Alarm

Security shares the authenticated Ring session with cameras and shows reported
modes, transitions, sensor supervision, and location health. Offline sensor
values remain last-known even if the hub is online. Reported hub battery power
and siren state are read-only.

Disarmed, Home, and Away requests require fresh inventory and discovery
evidence, time-limited confirmation, and a separate review of supported faulted
sensors to bypass. Halo sends once and waits for an explicit panel update.
Unknown authorization, active alarm/life-safety conditions, cellular backup,
and incomplete status remain read-only. Current shared-role permission is not
guessed from camera access.

Alarm integration uses undocumented Ring CLAP interfaces and has not been
validated against live Alarm hardware. Panic/dispatch, Alarm-siren commands,
generic lock/switch/valve controls beyond qualified Beams actions, access codes,
and other Alarm configuration are outside these controls. Keep the official
Ring app or keypad available for critical response. See
[Alarm implementation and acceptance notes](alarm-implementation-2026-10-26.md).

Locations with only Smart Lighting bridges have no Alarm mode controls.
Overview and Security give active sensor signals priority over the panel mode.
A missed inventory deadline marks affected readings stale. A disconnected
lighting bridge can leave the location incomplete while healthy sensors
continue to report changes. Overview keeps current panel modes and delays
visible when a bridge or another location is offline. It lists a single
unavailable location by name when possible and counts multiple unavailable
locations separately from device issues. If the connection drops during
an alarm, Overview and Security retain the last signal with the local time
Halo observed it. Check Ring for current status and any missed events.

Recognized current Alarm signals can produce desktop alerts while Halo runs.
By default, **Alarm Connection Loss** warns once after three minutes without a
connection to a known security panel. Reconnecting resets the timer.
Routine mode, sensor, and health notifications are opt-in; details are off by
default because names can appear on the lock screen. Outages leave observation
gaps. These alerts do not replace Ring's monitoring or emergency notifications.

### Alarm history

Activity has a separate experimental **Alarm history** view. Ring cloud reads
occur on explicit request, show retrieval time and partial coverage, and stop
when pagination repeats or overlaps. The history is not guaranteed complete.
See [cloud coverage](alarm-history-coverage.md).

Open **Local history settings** from that view to retain copies of cloud events
you explicitly retrieve. The default is **Off**; choices are 7 or 30 days after
retrieval. **Saved locally** reads those copies without a new network request.
It requires the current account and a successful location-specific cloud
history read within five minutes. If permission verification expires, choose
**Ring cloud → Refresh**, then return to Saved locally.

Turning retention Off stops new collection and preserves existing copies until
their original expiry. **Clear saved history** removes copies for the current
account now. Clear keeps a valid retention setting. If the setting is damaged,
Clear resets it to **Off** so you can choose a new retention period.
Halo checks expiry for every profile at startup and for the current profile
on access. Old unbound sessions can continue using live Alarm but need
a fresh sign-in with Secret Service available before local history is enabled.
Saved copies are neither an offline authorization system nor a complete Alarm
archive. See [local history](local-history-design.md) for account binding,
storage bounds, cleanup, and older-version compatibility.

## Privacy and local data

Halo is a Ring cloud client, not an offline or cloud-free security system. It
uses Ring services and Google Firebase Cloud Messaging for live Ring events.
Its settings and saved media are local; the authenticated Ring session is
stored through desktop Secret Service.

### Sign-in and settings recovery

Halo keeps a stable installation identity in Secret Service, separate from
the saved session. On upgrade, restoring a saved account retains the SDK’s
current device identity. Logging out clears sign-in on this computer. To
remove access at Ring, use Authorized Client Devices in Ring Control Center.

A failed background restore shows one desktop notice and marks the tray.
Temporary startup failures retry automatically with increasing delays of up
to five minutes. An available network can trigger an earlier retry. Account
settings show the last recorded event connection. A rejected sign-in needs
new credentials. If clearing a saved sign-in fails, unlock the desktop keyring
and select **Retry cleanup** in Settings. Automatic sign-in pauses until cleanup
finishes.

If the keyring is locked when Ring renews your sign-in, unlock it and keep
Halo running. Halo retries saving the latest sign-in after two seconds, then
at increasing intervals up to five minutes. Normal quit and SIGTERM give
Halo a final chance to save. A forced shutdown can still require signing in
again.

If preferences become unreadable, Halo uses the last readable copy in memory.
Halo warns once at startup, including in background mode. Without a known
copy, only critical alarm alerts remain enabled. Settings writes pause
to protect the original file. Restore it and select **Retry**, or use **Reset**
in Settings. Reset keeps a malformed file with an .unreadable suffix and
restores defaults for all accounts, including notification preferences.
**Delete All Layouts** applies to the current profile and moves a damaged
layouts file aside for recovery. Confirming **Log Out** stops streams and
alerts and clears the saved Ring session. Your local clips remain available.

### Current camera privacy

Halo's current-media privacy protection is always enabled. A fresh Ring read
must explicitly allow live video. Camera previews and notification images also
require motion detection enabled; listening and talkback require Ring's audio
setting enabled. Unknown or stale settings do not grant media access.

Permission receipts expire after at most 120 seconds, including computer
suspend. Revocation clears current imagery and queued media, stops microphone
samples, and retires the stream. Historical recordings and saved files remain
separate. During live viewing, previews reuse a qualified live frame or Ring's
cached snapshot rather than requesting a new capture. See
[camera privacy](camera-privacy.md) for setting names, freshness checks, and
revocation behavior.

### Device preferences and local copies

Device nicknames, saved layouts, monitoring selections and device-specific
alert rules are separate for each bound Ring sign-in. Appearance and general
quiet hours are shared on this desktop. Earlier unassigned settings files remain
in place. Review device rules and live selections when first using a profile.
Sign in again if Halo cannot identify the active profile. **Earlier Favorites**
in Settings opens the pre-profile archive without assigning it to an account.

**Settings → Storage → Local Favorites** lets anyone using this desktop login
play saved clips, even while signed out of Ring. The picker labels each
archive with a short local identifier. To recover a clip after signing in
again, select it and confirm **Copy to Favorites**. This copies the clip into
the signed-in profile without uploading it or changing the original. Other
profiles' clips never appear in Activity automatically.

When moving or restoring Favorites, keep each archive folder together with
its index, videos and thumbnails. Halo resolves earlier paths inside that
archive and saves portable file names on the next change. After an interrupted
save, Halo checks the recording on the next scan or repair. If another file
occupies its place, Halo preserves that file and saves the staged recording
with a `recovered-` filename.

If one entry is damaged, Halo still shows readable entries and local clips
without metadata. Editing pauses until you choose **Settings → Storage →
Repair Favorites**. Halo backs up the original index in the archive folder
before rebuilding it from usable entries. It leaves the clips untouched.
A backup or manual recovery may be needed if the whole index is unreadable.
If a video is temporarily unavailable, Halo hides it and keeps its details
until the file returns. If you deleted the `videos` folder, saving a Favorite
recreates it. Save a missing event again to restore its clip. Removing a
Favorite clears its saved details and thumbnail even if the video is gone.

Clear Cached Previews discards images in both camera grids and retained stills.
Allowed previews can return on a later refresh. Saved clips stay intact.

### Default paths

These are native-installation defaults. Absolute `XDG_CONFIG_HOME`,
`XDG_DATA_HOME`, `XDG_CACHE_HOME`, and `XDG_STATE_HOME` values override their
respective roots; empty or relative values use the defaults.

| Data | Default path |
| --- | --- |
| Settings and notification preferences | `~/.config/halo-gtk/settings.json` |
| Monitoring layouts | `~/.config/halo-gtk/live-monitoring-layouts.json` |
| Camera nicknames | `~/.config/halo-gtk/device-nicknames.json` |
| Local keypad permissions and brightness lock | `~/.config/halo-gtk/keypad-settings.json` |
| Local Beams permissions and default durations | `~/.config/halo-gtk/beams-settings.json` |
| Favorites | `~/.local/share/halo-gtk/favorites/` |
| Preview cache | `~/.cache/halo-gtk/` |
| Logs | `~/.local/state/halo-gtk/halo-gtk.log` and rotated files |
| Optional saved Alarm history | `~/.local/state/halo-gtk/alarm-history/` |
| Managed releases, if selected | `~/.local/share/halo-gtk/managed/` |
| Screenshots | `~/Pictures/halo-gtk` |
| Recording downloads | `~/Videos/halo-gtk` |
| Ring session and history account binding | Desktop Secret Service; not a plaintext token file |

Screenshot and recording folders can be changed in Settings. Flatpak keeps
internal files in its private XDG directories and grants narrow access to the
default media folders; other directory selection uses the desktop file portal.
Its Secret Service schema and account attributes are shared with native Halo,
subject to the desktop provider's access policy; sandboxed file storage does not
isolate those credentials.

Logs rotate at approximately 1 MB with five backups. Diagnostic exports are
redacted before packaging, but review an archive before sharing it. Notification
images and descriptions can reveal camera activity on a lock screen; their
content is configurable. Reset App Settings preserves the Ring session and
saved media. Uninstalling desktop integration also preserves local data.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| `halo-gtk` is not found | Add `$HOME/.local/bin` to `PATH`, or run `$HOME/.local/bin/halo-gtk`. |
| Launcher fails after moving a checkout | Rerun that checkout's installer. The default launcher points to its absolute `.venv` path. |
| Missing `gi`, GTK namespace, libadwaita, or media element | Install the distribution's native package named by the installer. The environment needs system site-packages; a pip-only reinstall cannot supply GTK/GStreamer. |
| Native runtime breaks after an OS Python upgrade | Recreate/qualify the environment using the matching distribution Python and pinned lock. Managed rollback cannot undo system-library changes. Preserve the known-good release and inspect the reported failed check first. |
| Update refuses local changes | Review `git status`; commit or stash work you want to retain before the checkout updater runs. |
| Managed activation or uninstall is deferred | Close affected Halo instances normally, then retry. Use managed `status` to inspect staged releases or recovery information. |
| Sign-in cannot be restored | Check that a Secret Service provider is available and unlocked, then use Halo's account interface. Keep credentials and verification codes out of logs and issue reports. |
| Camera preview or audio is unavailable | Check the permission/freshness message and the relevant Ring live-view, motion, and audio settings. Old inventory does not grant access. Reduce concurrent streams when diagnosing connection quality. |
| Recording preview is absent | Ring may not supply an accessible recording; size, time, or codec limits can also trigger snapshot fallback. This does not by itself establish camera failure. |
| Device control is disabled or unconfirmed | Review model, ownership, freshness, and connection information in its focused guide. Refresh reported state; acceptance and physical success are different. Do not repeatedly resend uncertain actuator actions to test them. |
| Saved Alarm history is unavailable | Establish an account-bound sign-in if requested, then use Ring cloud → Refresh for the location. Saved reads do not silently renew permission. |
| Desktop alerts are missing | Check Halo's master/type switches, notification rules, background operation, and the desktop's notification policy. No alert is proof that no Ring event occurred. |

The diagnostics archive identifies the installation profile and the loaded GTK,
GStreamer, aiortc and PyAV versions. It reports the managed source revision or
clean checkout commit when available. A modified checkout reports its base
commit and local changes. Flatpak reports its installed deployment commit when
available.

To measure a live stream, turn on **Collect Stream Timings** in
**Settings → Advanced → Diagnostics**, then open the stream. The export reports
startup time, video cadence, decoded queue age, discarded frames, time waiting
for the event loop and audio and video travel time from receipt to the local
GStreamer sinks. Queue peaks count buffers waiting when new data is submitted.
The slow-buffer counter covers delays above 100 ms. These measurements end
before the speakers or screen. They cannot measure physical synchronization.

Halo keeps up to 128 recent durations per metric for each of the 12 most
recent streams. The stream numbers carry no device identifiers. Collection
stays in memory for this run. Disabling collection, clearing debug logs or
resetting settings discards the samples. Timing summaries exclude device
names, account details, URLs and media.

For a useful bug report, include Halo's revision/version, distribution and
installation profile, steps to reproduce, the exact visible error, and whether
the official Ring app behaves the same way. Choose **Settings → Advanced →
Export Diagnostics**. The ZIP contains a summary and optional counts by log
level. It excludes raw messages. Local logging defaults to warnings and errors.
Use `HALO_DEBUG=1` for a temporary verbose run when needed. Attach only the
relevant redacted material to an [issue](https://github.com/JamesFromFL/halo-gtk/issues).
Do not include passwords, MFA codes, tokens, private camera footage, or raw
account responses. Do not trigger alarms, sirens, audible tests, or entrance
release just to gather a diagnostic report.

## Development

Use the native dependencies above and the pinned uv release. Choose a supported
distribution Python that can import its installed GObject bindings:

```sh
uv venv --python "$(command -v python3)" --system-site-packages
uv lock --check
uv sync --frozen --only-group build --no-build --inexact
uv sync --frozen --no-group audit --group build --no-build-isolation
.venv/bin/halo-gtk
```

The first sync installs the build tools from locked wheels. The second uses
those tools for Halo and the source-only dependency without fetching extra
build requirements. The final command launches the application and can use your normal account
configuration. For automated qualification, isolate HOME/XDG directories and
use synthetic clients and media instead of the installed account.

Run the normal source checks:

```sh
.venv/bin/ruff check --no-cache src tests scripts
.venv/bin/ruff format --check --no-cache src tests scripts
.venv/bin/pytest -q -p no:cacheprovider
.venv/bin/python scripts/ci_import_check.py
.venv/bin/python scripts/flatpak_dependencies.py --check
glib-compile-schemas --strict --dry-run data
desktop-file-validate data/io.github.JamesFromFL.HaloGtk.desktop
uv build --out-dir dist --no-build-isolation --offline --python "$PWD/.venv/bin/python"
```

Native layout and generated-media tests are opt-in with
`HALO_NATIVE_LAYOUT_TESTS=1` and `HALO_NATIVE_MEDIA_TESTS=1` on an isolated display.
They deliberately skip in a normal headless run. See the
[desktop baseline](desktop-baseline-2026-11-16.md#reproduce-the-native-checks) for
the Broadway setup pattern. Local fixture success does not establish real Ring
login, physical sound quality, model-specific actuation, desktop portals, or
long-running live-service behavior.

CI checks formatting, tests, lock consistency, dependency advisories, generated
Flatpak inputs, package imports, schema/desktop validity, and installed-wheel
compatibility. A wheel includes Python code and its bundled icon; it does not
install the native desktop entry, GSettings schema, or hicolor assets. Use a
desktop installer for normal application installation.

For dependency work, read [security maintenance](../SECURITY.md) before changing
pins or audit policy. The policy retains raw results and permits only the exact
reviewed OAuthlib authorization-server advisory families for the pinned
version; it does not broadly ignore that package. Private SDK/media patches
need compatibility tests before their version pins change.

Further engineering references:

- [Current implementation and qualification report](backlog-completion-2026-11-16.md)
- [Interface design](gui-redesign-2026-11-16.md)
- [Receive-path reliability](receive-path-review-2026-11-16.md)
- [Integration evidence and hardware gates](backlog-research-gates-2026-11-16.md)
- [Improvement backlog](improvement-backlog.md)
- [Original audit](audit-2026-10-25.md)
- [Changelog](../CHANGELOG.md)

## License and project information

Halo is licensed under **GPL-3.0-or-later**; see [LICENSE](../LICENSE).

Halo is an independent, unofficial open-source project. It is not affiliated
with, endorsed by, or supported by Ring or Amazon. Ring and Amazon are trademarks
of their respective owners, used here to describe compatibility.
