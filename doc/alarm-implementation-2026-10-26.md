# Native Alarm implementation

This extends the existing Python Alarm adapter. It adds no Node service, MQTT
broker, persistent Alarm journal, or actuator controls beyond the existing normal
mode/bypass interface. All live Ring/account/hardware compatibility remains
experimental. Fixture tests establish local behavior, not successful hardware
operation or monitoring/dispatch outcomes.

## Protocol and authentication

The maintained reference is `dgreif/ring` release 14.3.0 at
`3bcc624acc35b6f97c391089a12bff582bb6ed4a`, cross-checked against main
`c72026d72c7b9ccb9ef45b4f64c6affd86d85df2`. History consumer evidence also comes
from ring-mqtt 5.9.3 at `d28fdbd56a850d57cce2fdf43a438033e78f1e6b`.

Socket tickets are accepted only for subdomains of `ring.com` and
`rings.solutions`, without redirects. A different endpoint requires review.
On refusal, Security shows “Ring returned an unexpected Alarm address”
during retries. The warning logs only the hostname when it can be shown
safely. Malformed addresses and ticket values are omitted.
The ticket route uses `https://prd-api-us.prd.rings.solutions/api/v1/clap/tickets`.
The returned WSS host receives the ticket on the exact `/ws` path. Its separate
session has no cookies, OAuth headers or environment proxy credentials. There is
no Socket.IO dependency or speculative v3 discovery migration.

Alarm REST accepts fixed researched GET operations only. It preserves the pinned
Ring Auth user-agent, hardware identity and token preparation, using the shared
refresh-generation coordinator. Failed responses close before refresh; safe reads
can replay once after coordinated token rotation. Token-save failures stop replay.
Camera requests and SDK-wide headers are unchanged.

JSON response policy: 1 MiB accepted bytes, depth 32, 100,000 nodes, verified TLS,
no redirects or compressed responses, ten-second requests, at most two active
reads. History uses one active request and at most two pending/coalesced keys;
recovery reads retain admission priority. Whole-operation deadlines include slot
waits. These are application-level bounds, not strict RSS limits or force-killable
operating-system DNS deadlines. The SDK still owns its OAuth response reader.

## Current state and normal commands

Hub transport, inventory freshness and per-device `commStatus` are separate.
A missing communication status stays Unknown. On a current, connected hub
that omission alone does not flag a device for attention. An explicit link
failure or stale inventory leaves sensor values marked as last reported.
The Security page formats sensor temperatures using the measurement locale.
A ticket's battery flag is not
a battery percentage; its observation metadata is separate from fresh inventory.
Reported siren state is visibility only.

Inventory refresh registers its completion waiter before request admission and
requires a complete matching current-epoch list after sending. Identical lists
refresh receipt metadata without fabricating semantic changes. Partial initial
sync gets bounded retries; healthy connections reconcile inventory every five
minutes. Resume invalidates observations and starts a fresh read when Linux
boot time advances ahead of the event loop clock. Manual refresh has a five-second cooldown. Manual refresh/preflight also
reconcile bounded Alarm-only device/location discovery without replacing the
camera SDK's device objects. Location names are optional. An incomplete hub read
blocks new commands and revokes pending approvals while existing connections
continue monitoring until a complete read confirms membership.

A rejected socket frame immediately makes the affected hub's inventory stale.
If the source cannot be established, Halo marks every hub at that location
stale. It requests a new list and limits damage-triggered reads to one per
hub every five seconds. A complete list cancels any deferred read for that
hub. Halo never infers an alarm from a rejected frame. An unambiguous live
report can still raise an alert while inventory is stale.

Damage to the panel hub retires arming and bypass approvals. An existing
Disarm confirmation can wait for the outstanding panel read within the
original approval deadline. If the automatic read is deferred, confirmation
can request one fresh list immediately. Further damage before the reply
does not cancel the wait. Only a complete, current report consistent with
the original review can allow the command. A failed read never sends it.

An unrecognised, nonempty panel alarm state raises a critical warning. It
neither establishes an active emergency nor clears an earlier alarm.

Mode preflight only waits for the panel hub, even during a full inventory refresh.
Each dialog requests a fresh inventory and has a sixty-second approval.
During an entry delay, Halo waits up to one second for the panel reply if
the current inventory is still fresh and authorized. A timeout can then
open a Disarm-only confirmation on the same connected panel if its mode,
phase and authorization are unchanged. This never renews the inventory age
or substitutes for a required read after an uncertain command outcome.
If the panel inventory is over thirty seconds old when confirmed, Halo reads
it again without extending the approval. The same freshness check applies
immediately before sending. Linux
boottime is used where available so suspend does not extend those ages. Client
generation, location, hub and panel identity, connection epoch, mode, phase
and authorization are checked again immediately before sending. Battery and
timestamp changes leave approvals valid. During an entry delay, a door opening
or closing does not invalidate Disarm. Arming requires the same fault set and,
when a bypass is needed, the exact sensor identities and labels reviewed.

Only one mode operation per location is admitted. Pending/terminal feedback
belongs to the service, so page changes do not lose an operation that may have
reached Ring. Target-bearing panel documents confirm the reported target;
unrelated patches and cached matching mode do not. Exit-delay state remains
distinct from fully armed. A possibly sent command is never automatically retried
or rolled back. Outcome unknown is terminal for scheduling but retained as
feedback; another request requires fresh state and fresh confirmation.

Owner evidence retains its prior behavior; shared authorization is not inferred
from successful reads or camera permissions. A history denial applies to history,
not all device controls. Unknown subscription metadata does not invent either
entitlement or a subscription-specific error. Active alarm/life-safety, cellular,
unknown authorization and incomplete state remain read-only. Transition timestamp
units are unverified, so Halo displays a transition without a guessed countdown.

## History and live observations

`alarm/history.py` reads the separate `rs/history` route, location-scoped with
`category=alarm`. Source-grounded impulse fields receive known labels; other
supported envelopes remain generic/partial. Missing timestamps and actors are
not fabricated. Local row keys are positional fingerprints, not Ring event IDs.
Overlapping/repeated pages and mutable offset pagination have explicit limits;
coverage is never advertised as complete.

History pages contain up to fifty rows; a multi-page load is capped at five pages
and thirty seconds. Session cache policy is five minutes, 1,000 normalized rows
or 8 MiB of logical payload, whichever limit is reached first. This is not a bound
on Python allocator/RSS overhead. Explicit Refresh bypasses a fresh cache. Logout,
account replacement and confirmed access revocation clear affected data and
cancel owned work; transient failures may retain visibly stale data.

The Alarm History presenter bypasses camera fetch/playback/save/delete paths. It
has location/type/device filters, separate request generations and cancellation
on hide/selection/account change. Publication rechecks current account and access
even if revocation's GTK callback has not run yet.

`alarm/events.py` derives typed live observations, never events from a history
page. Initial/reconnected inventories establish routine baselines. Valid current
critical signals, including an explicitly alarming panel with unknown category,
remain eligible during cellular backup and inventory gaps when explicitly reported
on the current connection. Commands still require a fresh online hub. Stale values cannot
clear an incident; unknown gaps do not prove a clear. Repeated current signals
deduplicate across reconnects while different signals remain visible.

Current-state rendering coalesces GTK callbacks. Pending notifications are bounded
and coalesced by semantic key, with routine work evicted before critical locations.
Omitted work increments a visible activity-notification gap indicator. Ordinary
mode/sensor/health events are opt-in. Panel connection loss has a separate
default-on notice after a continuous three-minute outage. Reconnection and
account or location removal cancel pending notices. The legacy generic FCM Alarm prefix renderer
is suppressed because that parser does not establish a complete Alarm schema.
Camera FCM notifications remain separate.

New preferences live in authoritative `settings.json`, not a second GSettings
store. `alarm_notification_details` defaults to false. Enabling it may expose
household names on the desktop/lock screen; custom Alarm text is included only
with detailed alerts enabled. Notification actions navigate only, never Disarm
or Bypass. Generation/target checks and best-effort displayed-alert withdrawal
protect account replacement and revocation. OS Do Not Disturb and delivery are
outside Halo's guarantee.

## Validation gates

Automated coverage includes bounded REST/auth races, refresh send-order races,
stale/unknown state, approval expiry/admission, history pagination/cache/cancellation,
revocation races, notification baseline/urgency/redaction and account-safe routing.
The source and installed wheel must also pass lint/format, lock/schema/desktop
validation, full regression tests and import checks.

Before changing the experimental status, obtain separate consent for read-only
comparison against the official app: hardware generation/Pro, region, role/plan,
inventory, normal sensor observations, permissions, history schemas/timestamps,
token renewal and reconnect. Capture only redacted structural fixtures. A normal
mode trial requires another explicit checkpoint after read-only parity; no panic,
fire/CO, siren or monitoring response is triggered as a test. A 24-hour observer
soak and multi-hour desktop session remain acceptance targets, not completed
measurements. Keep the official Ring app/keypad available for critical response.
