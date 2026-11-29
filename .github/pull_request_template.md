<!--
Homelab engineering charter: every section below must be filled in.
The PR evidence check fails on an empty section, on a Verification section
with no http(s) link, or on a blank Changelog line. HTML comments like this
one do not count. Rules: AGENTS.md "Engineering charter".
-->

Tier: <!-- normal or major. Major waits for Joe's yes. Paths in .github/risk-paths.yml are major. -->

Changelog: <!-- One line: what changed, why, and what Joe gets. -->

## Summary
<!-- What and why, in two or three lines. -->

## Security
<!-- Network (127.0.0.1 binds, tailnet only, no new public path), route_auth,
TLS through Caddy, pinned versions, secrets by name only, no personal info,
secrets, public IPs or publicly reachable destinations in this public repo.
Say which items this change touches, or "No network, auth or secret changes". -->

## Blast radius
<!-- Services and hosts that redeploy (paste `homelab-deploy --dry-run` for
multi-service changes), who notices if it breaks, worst case. -->

## Rollback
<!-- Exact steps. Usually: revert this PR and let the push deploy run. -->

## Verification
<!-- Openable links: CI run on the head commit, deploy run, live check output,
screenshot or recording. A statement without a link does not count. -->
