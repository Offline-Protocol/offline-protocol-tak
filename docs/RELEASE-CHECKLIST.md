# Release checklist (internal)

This file is for Offline Protocol staff. It is not included in release
archives.

A "release" of this repository today is a version tag and a GitHub
Release inside this private repository, with CI-built artifacts. Nothing
is published to a public registry, container registry or website until
every item in "Before public distribution" is done.

## Every release (private)

1. All changes merged to `main` through pull requests, with the `ci` and
   `netsim` workflows green on `main` at the commit to be tagged. Run
   `soak` and `fuzz-long` (workflow_dispatch) on that commit if they have
   not run since the last code change.
2. `CHANGELOG.md` has a `## [X.Y.Z] - YYYY-MM-DD` section. The release
   workflow uses that section as the release notes and fails without it.
3. `pyproject.toml` and `src/op_tak/__init__.py` carry the same version.
4. Check the README release and SDK badges, download links and package
   examples against this release. Confirm that "What is tested" and
   "Not yet tested" match what CI runs now.
5. Tag and push: `git tag -a vX.Y.Z -m "vX.Y.Z" && git push origin vX.Y.Z`.
6. The `release` workflow builds the wheel, the sdist and both Linux
   binaries, runs the selftest and the quickstart on each, writes
   `SHA256SUMS`, and creates the GitHub Release.
7. The release workflow's `verify` job (workflow `verify-release`, which
   can also be run by hand for any tag) downloads the published release on
   x86_64 and arm64 Linux, checks `SHA256SUMS`, and follows the README
   quickstart with the wheel and the binary
   (`packaging/release-quickstart.sh`). Run the same script on a Mac:
   `packaging/release-quickstart.sh vX.Y.Z`.
8. Keep the repository private.

## Before public distribution

None of these are done for 0.1.0, 0.1.1 or 0.1.2.

- [ ] **Founder approval** for making the repository public and for each
      distribution channel.
- [ ] **Export control review by counsel.** The gateway carries tactical
      situational awareness data and uses strong encryption (MLS, TLS).
      Counsel to confirm the classification (for example under the EAR,
      including encryption item treatment and any notification
      requirement) for source publication and for binary distribution,
      and whether any destinations or end users must be restricted. The
      software is designed to work with TAK products; counsel to confirm
      whether that changes the analysis.
- [ ] **Trademark review.** The README names TAK, ATAK, iTAK and WinTAK
      to describe compatibility and carries a non-affiliation statement.
      Counsel to confirm the wording.
- [ ] **License review.** AGPL-3.0-only for this repository, the dual-license
      wording in the README, and whether outside contributions need a
      contributor license agreement. Dependency licenses: the Offline
      Protocol SDK (AGPL-3.0-only), defusedxml (PSF), cryptography (Apache-2.0
      or BSD). Test-only: takproto (MIT), PyTAK (Apache-2.0), taky (MIT).
      The standalone binaries bundle Python (PSF) and the dependencies
      above; confirm the notices shipped with them are sufficient.
- [ ] **Test vectors.** Confirm the files in `tests/vectors` contain no
      real callsigns, uids, places or other operational data.
- [ ] **Security review** of the mesh envelope, the TLS endpoint, the
      status endpoint and the PKCS#12 handling.
- [ ] **Interop on real devices**: ATAK, iTAK and WinTAK, and the official
      TAK Server, at least once, with results recorded in the README.

## Registry steps (only after the list above is complete)

- PyPI: register `offline-protocol-tak`, add a trusted publisher for this
  repository's `release` workflow, add a publish job.
- Container image: choose a registry, add a build and push job for
  `linux/amd64` and `linux/arm64`.
- Offline Protocol developer registry and website: add the adapter entry
  and link the documentation.
- Make the repository public, or mirror it to a public repository, and
  re-check that no internal files (this checklist included) are exposed
  in a way you do not intend.
