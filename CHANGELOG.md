# Changelog

All notable changes to halo-gtk are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versioning follows [Semantic Versioning](https://semver.org/).

## [Unreleased]

The current development build is `0.2.0.dev0`. See the
[desktop refresh checks](doc/refresh-validation.md) for test results and
the remaining hardware checks.

### Added
- Optional account-bound local Alarm history with Off/7-day/30-day retention,
  explicit clear, separate saved/cloud sources and current-access checks.
  Storage workers preserve media responsiveness and reject stale account work.
- Explicit experimental Intercom Video sessions for the qualified Video model,
  with Start/End, muted listening, hold-to-talk and account-aware cleanup.
  Audio-only Intercom calling still requires a verified protocol and hardware.
- An experimental x86_64 GNOME 50 Flatpak with hash-pinned offline build inputs,
  isolated runtime/media qualification and explicit sandbox startup limitations.
- Individual Beams lights with bridge-specific ownership, finite On requests,
  return-to-automatic controls and fresh reported outcomes, including bridge-only
  locations without Ring Alarm.
- Optional managed installation with validated immutable releases, running-app
  leases, rollback and recovery of interrupted desktop integration updates.
- Fresh Ring camera privacy checks for previews, live video, listening and
  talkback, with visible unknown/stale states and immediate local media revocation.
- Keypad LED brightness with explicit Apply, a persistent local permission/lock,
  fresh ownership and connection checks, and qualified live proximity observations.
- Qualified Chime snooze/resume and automatic-nightlight settings, with explicit
  actions, bounded fresh readback and separate accepted/unconfirmed outcomes.
- Local notification quiet hours, timed snooze and per-device rules, with native
  preferences and delivery-time checks. Enabled critical Alarm alerts bypass
  these routine-notification rules.
- An opt-in native playback qualification using generated H.264/AAC media,
  with pause/resume, frame capture, end-of-stream and cleanup checks.
- Follow system, Light, and Dark appearance choices, saved locally across launches.
- Experimental Intercom status, bounded live call/unlock observations and notifications,
  and single-use confirmed entrance release with honest RPC/uncertain outcomes.
  No physical lock state is inferred; media and entrance release are separate actions.
- Experimental Light Groups discovery by location, reported state/member details,
  explicit duration-based On and Off requests, and bounded fresh readback.
  Group reports do not establish every lamp's state; live validation is deferred.
- Experimental Chime details, explicit legacy volume Apply with fresh readback,
  and separate Ring/Motion sound requests with a session-owned completion
  acknowledgment. Unknown hardware and unverified ownership stay read-only;
  physical-device validation remains deferred.
- Experimental Alarm cloud history with a separate non-video view, bounded
  session cache, cancellation, source labels and explicit coverage limitations.
- Semantic live Alarm notifications, opt-in routine activity, default-redacted
  detail, account-aware navigation and revocation cleanup.
- Real Alarm inventory/discovery refresh, sensor supervision, read-only siren and
  ticket power status, and service-owned pending/uncertain mode outcomes.
- Ring sign-in, two-factor authentication, Secret Service token storage, and background
  session restore.
- Experimental native Ring Alarm page and backend sharing the existing authenticated Ring
  session, with location selection, service and mode status, grouped sensor visibility,
  reconnect supervision, and revision-checked Disarmed/Home/Away requests. Mode changes and
  faulted-sensor bypasses require explicit confirmation, and the UI waits for Ring to confirm
  the result. The integration uses undocumented CLAP interfaces and bounded synthetic fixtures;
  live-hardware validation remains deferred. Halo is not an emergency-monitoring service, and
  panic, dispatch, Alarm siren, lock, switch, and device-configuration controls remain excluded;
  the official Ring app or keypad is still required for critical security workflows.
- Camera dashboard, multi-camera live monitoring layouts, focused live view, event history,
  local favorites, downloads, screenshots, and desktop notifications.
- Shared WebRTC session ownership with bounded stream counts, H.264 compatibility handling,
  audio playback, two-way talk, light control, and siren control where supported.
- User-local desktop integration, background autostart, status notifier support, privacy
  controls, diagnostics, and XDG-based storage.
- Automated lint, test, dependency-audit, schema, desktop-file, and installed-wheel checks.

### Changed
- Favorites now use a portable version 2 index. Once Halo saves the index in
  this format, rolling back to a version that only reads version 1 makes
  Favorites unavailable. Your clips stay on disk. Update Halo again to
  restore access.
- New Favorites, camera names, layouts and per-device notification rules now
  follow the signed-in account. Open **Settings → Earlier Favorites** to
  find older clips. Review device rules and monitoring selections after updating.
- Camera selection and playback are separate. Activity reuses visible rows
  and cancels superseded lookups when you move between recordings.
- Checkout updates test the new revision in a temporary profile before asking
  Halo to finish saves and close. Managed releases remain the recommended
  way to keep a rollback option.
- Diagnostics report the compatibility of each Ring, push and media adapter.
  Package checks cover both supported Python endpoints, installed imports,
  desktop metadata, the tray icon and checksums.
- Camera lighting displays pending, accepted, reported and unconfirmed outcomes
  from fresh Ring observations, with available native motion-timer information.
- Dependency auditing retains the full scanner report and checks exact package
  coverage. Reviewed OAuthlib authorization-server exceptions are scoped to the
  locked package/version; new findings, incomplete scans and unknown aliases fail.
- Camera and group light actions share a client-owned no-queue reservation with
  bounded deadlines. Camera results are recorded before releasing the guard, so
  delayed GTK callbacks cannot revive overrides cleared by a newer group action.
- Alarm and Chime now share a bounded JSON transport using the existing Auth;
  Alarm remains GET-only and Chime writes use fixed routes with no replay.
- Alarm REST uses the maintained ticket service and bounded authenticated JSON
  reads with coordinated token refresh. Normal mode approvals expire, require
  current inventory, and remain fenced at the socket send boundary.
- Unknown transition timestamp units no longer produce a guessed countdown.
- Updated the validated media stack to aiortc 1.15.0 / PyAV 17.1.0 with explicit
  single-thread RGB conversion and permanent real-media compatibility contracts.
- Recording previews now use verified, bounded HTTPS and a stoppable decode
  process; authenticated snapshot bodies are streamed under a separate cap.
- Device setting writes are ordered per camera and session; pending values,
  uncertain results and failed local saves have visible outcomes.
- Tray registration is asynchronous and Favorites reconciliation runs outside
  GTK callbacks with cached results. Deliberate media saves have tracked,
  bounded jobs with progress, cancellation and atomic publication.
- Redesigned the native interface around Overview, Cameras, Activity, Devices, and Security,
  with a libadwaita header switcher and bottom navigation on narrow windows. Overview combines
  reported security state, camera previews, and recent live events; Activity uses a grouped
  timeline, and Devices offers search and device-type filters.
- Reorganized settings into General, Live View, Events, Storage, Account, and Advanced areas.
- Camera grid density can use Balanced 4/2/1 or Dense 5/3/2 Small/Medium/Large presets.
- In-app activity, power, network, light, siren, and media controls now use standard symbolic
  theme icons; Halo's unique application mark remains the only custom UI icon.
- Ring authentication tokens moved from a legacy plaintext cache to Secret Service.
- Configuration, layouts, nicknames, and favorites use validated, atomic JSON persistence.
- Live media and Ring client resources now have explicit generation and ownership lifecycles.
- Runtime dependencies and the uv/build toolchain are pinned where Halo relies on private
  compatibility contracts.

### Fixed
- Keep doorbell and motion alerts when Ring omits event details. An
  unreadable push no longer interrupts delivery of the next alert.
  Camera names with ampersands display correctly in notification titles.
- Checkout reinstalls ignore generated Python bytecode when checking for
  local edits. Uninstall recognizes an older menu template and handles
  an already removed launcher.
- Recover interrupted Favorites saves and local imports on drives without
  hard links. If Halo cannot verify the destination, it keeps that file
  and saves the recovered clip under a separate name.
- Reflow compact views, separate camera selection from Play, and show original
  Wi-Fi readings. Devices search includes cameras, sensors and other locations.
- Keep recent alerts across navigation and update Activity and sensor rows
  incrementally. Bound filtered history reads and allow independent retries.
- Surface settings save failures and preserve unsaved changes during close.
- Renew owned camera sessions, release waiting views and discard stale decoded
  frames under load. Optional diagnostics now measure each stream separately.
- Talk waits for microphone input and reports stalls. Live screenshots require
  an available frame. Camera previews retain their original age across rebuilds.
- Ring Chime tests can reach the sound endpoint once. Light controls follow
  subsequent Ring readings. Wired doorbell settings wait for confirmation.
- Reconnecting repairs stopped services. Camera alerts handle duplicate updates,
  and opening Activity from an alert selects the correct camera on the first request.
- Alarm discovery respects Ring retry deadlines. Mode controls reflect entry
  and exit delays. Intercom bursts share a refresh and report missed events.
- Isolated saved recordings and device preferences by account. Removing a
  Favorite asks for confirmation and offers to save a copy.
- Recording downloads check the MP4 structure before publication. Diagnostic
  exports omit log messages and only replace the chosen ZIP after success.
- Managed installer recovery, login startup ownership and preview cleanup.
- Alarm headlines and notification ordering during partial outages, sensor
  alarms and stale inventories.
- Explicit camera Stop across focused and wall views, camera siren readback
  and conflicting Ring camera permissions.
- Background sign-in recovery, failed credential cleanup and preservation
  of unreadable preferences.
- A failed packaged-logo decoder no longer prevents the window from opening;
  Halo uses a symbolic icon and keeps navigation available.
- Preview refreshes reuse an authorized live frame or Ring's cached snapshot
  while streaming, avoiding fresh snapshot requests that can interrupt live view.
- Alarm history stops on ambiguous overlapping pages and at the supported offset
  bound. Coverage shows source-row counts, unsupported rows and retrieval time;
  partial fields remain partial across multi-page reads.
- H.264 receive recovery now rejects incomplete fragments, releases complete
  pictures promptly and requests a clean keyframe after bounded packet loss.
- Device writes through the fixed Ring JSON transport prevent aiohttp or session
  middleware from replaying a submitted request after a connection failure;
  ambiguous outcomes remain visible.
- Updated dnspython to 2.9.2 and added a security floor for camera connection
  setup, with offline mDNS compatibility and malformed-input regression checks.
- Live video backlog is bounded, source frame intervals and audio gaps are
  retained, and stale microphone results cannot change a newer talkback request.
- Microphone startup and late capture failures reset the control and show a
  failure outcome instead of leaving “Microphone on” while sending silence.
- Shared Alarm policy helpers preserve existing admission decisions and reason
  precedence, including service-only transport and bypass guards.
- Alarm mode requests revalidate the confirmed revision at the socket-write boundary;
  late connections and malformed protocol values cannot revive stopped state.
- Event selection, deletion, autoplay, account details, and siren confirmations retain
  the correct camera, request, and authenticated-session identity.
- Temporary device disappearance no longer deletes saved monitoring layouts, and
  Ring inventory refresh now discovers added/removed devices without restarting login.
- Failed listener, session, and microphone startup/teardown clean up their resources;
  push-to-talk discards captured samples that complete after release.
- Live playback renegotiates changed media formats and correctly converts unsigned PCM.
- Favorite downloads no longer hold the history index lock, and identically named
  cameras cannot overwrite each other's archived clips.
- Malformed settings/health data remain recoverable, unknown health stays unknown,
  and log cleanup preserves symlink targets.
- Installer and autostart paths use literal command escaping; launcher/desktop
  publication is atomic, process matching is exact, and XDG paths stay consistent.
- Refreshed HTTP, certificate, image, and related locked dependencies following
  the October 2026 advisory audit; documented the server-only OAuthlib exception.
- Stale authentication, event-listener, snapshot, and live-stream callbacks can no longer
  overwrite a newer session.
- Blocking recording-frame decoding no longer stalls Ring's asynchronous event loop.
- Hidden camera pages no longer retain duplicate event subscriptions and refresh timers.
- Desktop talkback activates the Ring camera speaker before microphone capture starts.
- Archived favorites no longer duplicate the matching Ring event in filtered history.

### Removed
- The obsolete in-repository headless bridge, RTSP spike utilities, embedded live-view
  fallback, and other unreachable compatibility code. The headless backend now lives in
  Halo Server.
- The superseded custom event, power, network, light, and siren bitmap icon matrix.
