# Notification rules

Open **Settings → Events → Notification Rules → Configure** to set quiet hours,
snooze routine notifications, or change notification preferences for individual
cameras, Intercoms, Alarm locations and Alarm devices.

- Quiet hours use this computer's local 24-hour clock and can cross midnight.
  Start and end must differ; the end time resumes routine notifications.
- Snooze lasts 15 minutes, 30 minutes, one hour or two hours. **Resume now**
  cancels it. Existing snoozes keep their original expiry when saving other rules.
- Camera motion and doorbell notifications can be disabled independently.
- An Alarm location rule applies to its routine events; individual device rules
  can further suppress those events.
- Enabled critical Alarm alerts bypass quiet hours, snooze and per-device rules.
  The existing master notification and Alarm alert switches still apply.
- **Reset device rules** clears saved device rules when **Save** is pressed.
  Closing without saving discards edits. A failed save leaves the dialog open.

These preferences affect Halo's desktop notifications only. They do not change
Ring subscriptions, device motion detection, recording, lights or Alarm modes.
They use cached device inventory and make no remote requests. Preferences are
stored locally; routine alert suppression also applies to already queued events
before enrichment and again before delivery. Saving a snooze also withdraws
camera banners it suppresses. Halo requests a text alert immediately. Optional
images and summaries update that same banner while it is visible and allowed.
If a missed privacy refresh expires the preview grant, only the basic alert
remains. Late camera alerts show their original local date and time when they
are at least a minute old. Updates sharing the same camera, event ID and kind are coalesced
for five minutes, up to 512 recent events per sign-in. Desktop notification
service policies may further suppress
alerts, so Halo is not a substitute for Ring's emergency notifications.

Validation uses synthetic events, clock boundaries, simulated save failures and
the actual native dialog on an isolated display. No real Alarm event is generated.
