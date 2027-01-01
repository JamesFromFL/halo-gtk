# Security maintenance

Halo is an independent desktop client for undocumented Ring interfaces. Its
Alarm integration is experimental and has not been validated against live
hardware. Keep the official Ring application or keypad available for critical
security workflows.

## Dependency checks

CI audits the hash-locked production and build requirements with `pip-audit`
on pushes to main, pull requests and a weekly schedule. Use the
[frozen build steps](doc/guide.md#development) to install from the committed
lockfile. Run the test and installed-wheel checks after dependency updates.

Dependabot checks Python dependencies weekly. For every change to `uv.lock`,
including automated updates, run `.venv/bin/python scripts/flatpak_dependencies.py`
with uv 0.11.24. Review and commit `packaging/flatpak/dependency-lock.json`
and any changes to `packaging/flatpak/python-dependencies.json` alongside
the lockfile. Run the same command with `--check` to confirm they match.
See the [Flatpak guide](doc/flatpak-packaging.md) for runtime qualification.

Dependencies patched through private SDK APIs
require a separate compatibility review before their pins change.

The November 16, 2026 review raised the dnspython minimum to **2.9.2** and updated
the lockfile. This fixes
[CVE-2026-114605](https://github.com/rthalley/dnspython/security/advisories/GHSA-45c3-73f7-pv4m)
(excessive DNS name decompression work) and
[CVE-2026-128089](https://github.com/rthalley/dnspython/security/advisories/GHSA-vvf4-9x63-8xvv)
(unbounded WKS service-number bitmap allocation). The wire-parser fix matters
to aioice's mDNS handling during camera connection setup. Offline tests cover
IPv4/IPv6 mDNS responses, malformed packets, timeout cleanup, and both parser
limits without connecting to Ring or real devices.

## Scoped advisory exceptions

CI retains every finding in its raw report. The audit policy in
`scripts/audit_dependencies.py` checks the package, version and advisory
identifiers before applying the following reviews.

### Pillow 13.0.0

On December 28, 2026, the [ImageMath advisory](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9)
listed no patched release. Halo uses Pillow for image decoding, resizing,
cropping, blurring, brightness, PNG output and tray artwork. These paths use
`Image`, `ImageEnhance` and `ImageFilter`. They do not use ImageMath expressions.
The installed Pillow 13.0.0 modules used here do not invoke ImageMath.

The exception requires both CVE-2026-137940 and GHSA-rr9w-vmjp-9cg9,
exactly Pillow 13.0.0, and an explicitly empty list of fixed versions.
The audit also checks the application's Pillow imports. A changed import
set, a reference to ImageMath or its native module, another identifier,
or a reported fix blocks this exception. Recheck indirect uses when
updating dependencies. Upgrade and remove the exception once a compatible
fix is available.

### OAuthlib 3.3.1

The two reviewed advisory families are

- [CVE-2026-49265 / GHSA-xpv3-w29h-x7cv / PYSEC-2026-4114](https://github.com/oauthlib/oauthlib/security/advisories/GHSA-xpv3-w29h-x7cv):
  timing comparisons in the authorization-server PKCE grant implementation.
- [CVE-2026-49272 / GHSA-3jp2-3mrg-2vxc](https://github.com/oauthlib/oauthlib/security/advisories/GHSA-3jp2-3mrg-2vxc):
  missing device-code validation in the authorization-server device grant.

Halo does not host an OAuth authorization server, validate PKCE verifiers, or
issue or validate device codes. Its pinned `ring-doorbell==0.9.14` dependency
uses OAuthlib's `LegacyApplicationClient` to authenticate against Ring's remote
server. These exceptions are based on that feature boundary, not on severity.

[Ring 0.9.14](https://pypi.org/pypi/ring-doorbell/0.9.14/json) requires
`oauthlib>=3,<4`. The PKCE advisory names a 3.3.2 fix, but that release remains
unavailable on PyPI as of November 16, 2026. The compatible resolver retains
3.3.1; the published fixes are in 4.0.0 and 4.0.1, outside Ring's declared range.
Do not override that range merely to silence an audit result.

## Audit coverage

CI retains the raw JSON report, including all findings, as a `dependency-audit`
artifact for 14 days. The policy requires a complete result for every active
package/version in the hashed requirements export and rejects
skipped packages, malformed results, or inconsistent tool exit statuses. A new
advisory, unreviewed alias, different package, or different version fails CI;
there is no blanket OAuthlib exclusion.

Recheck and remove the OAuthlib exceptions when a compatible fixed OAuthlib or Ring
release becomes available. Reassess them immediately if Halo gains an OAuth
server, authorization-code validation, PKCE-verifier handling, or a device-code
grant. All other advisories continue to fail CI.
