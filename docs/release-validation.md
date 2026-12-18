# Stable release validation

Passing unit tests and ARM validation does not establish production readiness.
The customer-facing template, exact code package, updater, and client onboarding
must be verified together against real Azure resources and the receiving
Site24x7 account. A prior Kudu deployment does not verify a new portal install.

## Required evidence

The release owner records the candidate version, source commit, ZIP SHA-256,
template revision, test date, Azure deployment operation IDs, regions and
receiving account/environment in an HTTPS-accessible report. Do not include
Device Keys, connection strings, function keys, or key-bearing dashboard URLs.
Use unique test-event markers and retain evidence of the events in AppLogs.

| Scenario | Pass condition |
|---|---|
| Fresh portal deployment | Published customer template and matching package deploy in East US and Central India; nested operations succeed, OneDeploy installs the package, authenticated health reports `deps_ok=true`, and expected functions register. |
| Repeated deployment | Same template, suffix and location reuse resources; no duplicate storage, Function App or forwarding destinations appear. |
| Name unavailable | Preflight rejects an unavailable name before provisioning, gives a naming override, and a fresh override succeeds. Availability-check errors never imply availability. |
| Existing collector upgrade | Start with the published stable version; upgrade through the actual supported updater path. Config, filters, storage destinations and processing checkpoints survive; new uniquely marked events arrive. |
| Rollback | Restore the known-good package using the tested deployment method and verify new events remain searchable. Check update confirmation and startup diagnostics; there is no automatic rollback. |
| Resource logs | A real Azure resource emits a marked diagnostic record, it reaches regional storage, and the same record is searchable in Site24x7 with correct category/resource/time fields. |
| Optional Entra logs | Verify AuditLogs end to end and each additional category actually advertised by the receiving server; unsupported categories must remain clearly unavailable. |
| Site24x7 cannot read collector API | Simulate timeout, denied key/non-2xx and malformed 200 response. The detail page shows collector API failure; cached healthy status cannot override it. Outbound health stays last-known/unknown, never inferred from inbound failure. |
| Collector cannot reach Site24x7 API/upload | Keep collector status API reachable, fail outbound API and upload paths independently. Live status shows API phase + HTTP status or last upload failure + observation time; empty runs do not establish recovery. A real successful upload clears the recorded upload failure. |
| Both paths fail | With no recent report/live snapshot, status becomes unavailable within the 26-hour historical-report policy (live failures show immediately); old data remains historical. Recovery preserves the server's true last registration time. |
| Shell install and removal | `setup.sh` and then `teardown.sh` run against a test subscription from Cloud Shell: setup creates the group, storage, Function App and roles and registers with Site24x7; teardown removes the diagnostic settings, role assignments and group, and refuses a group that holds other resources. |
| Client onboarding | Test the deployed client link, prerequisites, Device Key/DC guidance, Azure handoff, deployment Outputs, dashboard/scan flow, ingestion confirmation, management and cleanup. Opening Azure is not deployment success. |

## Publication gate

Prereleases remain publishable for candidate testing. A stable release is blocked
on automatic VERSION pushes. The release owner must manually dispatch the
release workflow with `stable_validation_confirmed=true` and
`validation_report_url=https://...` after the applicable checks pass. The evidence
link is included in the stable release notes.

This is an explicit human approval gate, not an automated execution of the live
tests or a verification of the linked report's claims. The release owner must
review evidence for the matching candidate. CI continues to enforce regression,
setup syntax, JSON and package/template VERSION pin checks. No stable release
should be approved solely because these automated checks are green.

## 1.2.3 validation (2026-12-18)

Candidate: 1.2.3-beta2 (the 1.2.3 package code; since beta2 only the version, this report and
documentation changed). Since 1.2.2 the code changes are the five new data centers, the lower
Application Insights volume, the `X-Parsed-Logs` header (beta1) and the self-update hardening (beta2).

Verified on Flex Consumption collectors (Linux, Python 3.13) in a test subscription:

- Release workflow: 1005 tests and the package import check passed on Linux with Python 3.13. The
  published `version.json` SHA-256 matches both packages, and the tagged template installs that package.
- Fresh install from the published v1.2.3-beta2 template (deployment suffix, an include tag that
  matches nothing, a placeholder Device Key): succeeded; 23 functions loaded; version 1.2.3-beta2;
  0.2 GB log cap applied; the first scan saw 191 resources and configured none.
- Repeat deployment of the same template over that collector: succeeded, same version. The collector
  was then removed.
- Upgrade with the new updater code: a collector running the beta2 code labelled as an older
  version first deferred the release while it was younger than 60 minutes (age counted from the
  release's files), then installed the real 1.2.3-beta2 from GitHub: download through GitHub's
  redirect, SHA-256, import check without the app's settings, install of the checked bytes,
  confirmation in about 3 minutes. A second request during the install was refused as in progress.
- Upgrade from the released stable 1.2.2 through its own updater, on a test collector and on a
  collector that reports to production: installed and running within a minute.
- Rollback: the released 1.2.2 package installed over the beta2 code; 1.2.2 started.
- A `version.json` address on github.com as the update source was refused.
- Real ingestion on 1.2.3-beta2 (production account, US): for 75 minutes after the update, an
  upload was accepted every 2 minutes (about 7,000 to 8,000 records per 22-minute window), 0
  dropped, 0 waiting, no Site24x7 errors.

Not verified: an automatic (timer) install, which runs the same checks as the manual one; a fresh
install with a real Device Key (registration and first collection from a new collector); the new
data centers end to end; and that the records were searchable in AppLogs (the upload was accepted).

Known issue (also in 1.2.2, not a regression): when an instance of the old version is still
running just after the new version has confirmed an update, it clears the update record. The
update is complete and the collector reports the new version; only the confirmation time is lost.

## 1.2.2 validation (2026-12-04)

Since 1.2.2-beta1 only documentation changed and `setup/install.sh` was removed; the package code is
the beta1 code. Firewall per-category routing and the WAF `timeStamp` fallback are covered by unit tests.

Not verified live: Azure Firewall and Application Gateway records end to end (no test resources were
deployed), and an update of an existing collector to 1.2.2.

## 1.2.1 validation (2026-11-23)

Verified in a test subscription:

- 1.2.1-beta1 on a collector deployed from the v1.2.0 template: turning log collection off and Delete
  Collector no longer report resources they never configured; with a ReadOnly lock on the source
  group, Delete Collector names only the locked resource and its group; after the lock was removed it
  deleted the resource group in about two minutes.
- 1.2.1-beta2: a 1.2.0 collector updated itself (Check for Updates); the next scan finished with 0
  errors and set the retention rule to 1 day on all four log storage accounts it manages (the Function
  App's own storage account has no rule).

Not verified: uploads (the test upload endpoint was off).

## 1.2.0-beta validation (2026-11-18)

Verified in a test subscription:

- Fresh install from the 1.2.0-beta1 template, scoped to one tagged Logic App in a second region:
  the identity received Reader and Monitoring Contributor on the subscription, Storage Account
  Contributor, Locks Contributor and the custom RG-delete role on its group, and Website Contributor on
  its Function App only (no Contributor). The scan created the regional storage account and its
  retention policy, and created the diagnostic setting through the REST client (0 scan errors).
- Registration and the `site24x7` function key worked; self-update 1.2.0-beta1 to beta2 (OneDeploy)
  under Website Contributor was confirmed in 36 seconds.
- Delete Collector removed the diagnostic setting and the resource group in about two minutes with no
  per-resource delete permission. The subscription Reader and Monitoring Contributor assignments remain
  (the collector cannot remove its own role assignments); remove them as the cleanup note says.
- `migrate-roles.sh` on an existing 1.1.3 collector: plan, then apply added the new roles and removed
  the exact RG Contributor assignment. The first run showed that the collector's CanNotDelete lock on its
  group also blocks deleting role assignments there; fixed in 1.2.0-beta3 (the lock is lifted for that
  one call and restored). A scan with only the new roles completed with 0 errors.

1.2.0-beta3 (2026-11-19):

- The migrated 1.1.3 collector updated itself to 1.2.0-beta3 (Check for Updates); a scan finished with
  0 errors and the same configured resources.
- `setup.sh` install: the identity received exactly the roles above, no Contributor.
- Managed identity storage on that install: with AzureWebJobsStorage removed,
  AzureWebJobsStorage__accountName set, STORAGE_AUTH=identity, and Storage Blob Data Owner, Storage Queue
  Data Contributor and Storage Table Data Contributor on its group, the host started, read its saved
  settings, registered, scanned with 0 errors (diagnostic setting created) and read the Logic App's logs
  from the regional account. Delete Collector removed the group in about two minutes.

- MONITOR_CLIENT=sdk on the 1.2.0-beta3 collector: a scan with the SDK fallback finished with 0 errors
  and the same configured resources; the setting was then removed (REST again).

Not verified: uploads (the test upload endpoint was off).

## 1.1.3 validation (2026-11-18)

1.1.3 is the same Function App code as 1.1.3-beta1 and the same setup scripts as 1.1.3-beta2,
validated as below.

## 1.1.3-beta1 validation (2026-11-18)

Verified in a test subscription:

- Update in place: a collector on 1.1.2 updated to 1.1.3-beta1 with Check for Updates, confirmed by
  the status check 20 seconds after the request.
- Device Key out of URLs: with a Site24x7 build that has the POST endpoints, both log type calls
  (`/applog/azure/logtype_supported`, `/applog/azure/logtype`) went as POST with the key in the body,
  with no GET fallback; 50 log types returned and the log type check passed. A server without them
  answers 400 or 404, which the collector meets with the earlier GET form.
- `/api/health` ignores `azure_test` and lists no resources.
- Rollback: `az functionapp deploy --src-url` with the 1.1.2 `released-package.zip` (README, Rollback)
  ran 1.1.2 within a minute. Azure CLI printed the JSON parsing error the README mentions; the install
  succeeded. Health, the Site24x7 calls, settings, filters, the configured resources and regional
  storage were kept. Updating forward to 1.1.3-beta1 again was confirmed in 41 seconds. After a manual
  rollback, `update_state` in `/api/status` still describes the later update until the next one.
- Shell install and removal (`setup.sh`, `teardown.sh`) on a new suffix, with automatic scans off so
  no resource was touched. The first run found three `setup.sh` faults, fixed in 1.1.3-beta2: no role
  was assigned (an Azure CLI warning was read as the managed identity ID), the Flex plan was not tagged
  (the plan ID is under `properties` in current Azure CLI output, and the tag was applied only when the
  app was created), and the script ended with exit code 1. With the fixes, two more runs on the same
  suffix assigned all four roles, tagged the plan and ended with exit code 0. `teardown.sh
  --clean-diag-settings` then removed the locks, the subscription role assignments and the resource
  group; no role assignment of the identity remained.

Not verified: uploads (the local upload server was off), Delete Collector, and end-to-end delivery.

## 1.1.2 validation (2026-11-17)

On a collector running 1.1.1 and updated in place to 1.1.2-beta1 (the same code):

- The update was applied from the in-app check and the new version was running within a minute.
- Log Collection switched off, then on again while the removal was running: the stored logs were
  kept (no containers emptied; pending records unchanged), the "off" was cleared from the status,
  and the queued scan put all 5 settings back with 0 errors.
- The shell uninstall checks (another collector's owner tag, setting destinations in another
  subscription) and the shell install's plan tagging are covered by offline tests with every Azure
  CLI call intercepted; a fresh shell install and uninstall were not run.

Not verified: rollback, as for 1.1.0.

## 1.1.1 validation (2026-11-17)

On a collector deployed from the v1.1.0 template and updated in place to 1.1.1-beta1 (the same code):

- The update was confirmed by the status check in under 2 minutes, and the settings were kept.
- No diagnostic setting was placed on another collector's resources, checked in Azure.
- Function apps got FunctionAppLogs; web apps got their own categories.
- Log Collection off then on: the settings were removed and restored by the next scan (21 resources, 0 errors).
- Delete Collector: the popup closed on confirm, the page showed the deleted state without a reload, and
  the resource group was removed; Remove From Site24x7 worked.

Not verified: rollback, as for 1.1.0.

## 1.1.0 validation (2026-11-16)

Verified on Flex Consumption collectors in a test subscription (candidates beta12 to beta15):

- Fresh install from the template, registration, first scan, and Scan now (21 resources configured, 0 errors).
- A second collector in the same subscription skips the first collector's resources.
- Upgrade in place (beta10 to beta12, beta10 to beta15), with settings and filters kept, and
  confirmation by the status check.
- Log Collection off (all settings removed), the toggles, Delete Collector (settings, lock and resource group
  removed), and Remove From Site24x7.
- Upload acknowledgement: the upload endpoint answered HTTP 200. This shows the upload was accepted,
  not that the records were indexed; end-to-end delivery (records searchable in AppLogs) is not
  recorded in this report.

Not verified: rollback to an earlier version. The updater never installs an older version; going back
means redeploying the earlier template.

