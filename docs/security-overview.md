# Security Overview — Azure Diagnostic Logs Collector

**Audience:** Customer security, compliance and platform teams evaluating the collector before deploying it into their Azure tenant.

**Summary:** The collector is an Azure Function App that runs in your subscription. It uses its managed identity for Azure Resource Manager (ARM), storage account keys for reading the logs it buffers, and your Site24x7 Device Key for Site24x7. It creates diagnostic settings, regional storage accounts and Site24x7 log types. A deployment starts collecting at once, limited by the filters chosen on the portal form (section 4). This document states what it can do and what it holds, including the open items in section 12.

---

## 1. Trust boundary and outbound traffic

```
┌──────────────────────────── Your Azure tenant ────────────────────────────┐
│  Azure resources ──diagnostic settings──► regional storage accounts       │
│                                            (created by the collector)     │
│                                                    │ read                 │
│                                                    ▼                      │
│                                  Function App (this project) ─────────────┼──► Site24x7
└───────────────────────────────────────────────────────────────────────────┘    (HTTPS)
```

The Function App makes outbound HTTPS calls only:

| Destination | Purpose |
|---|---|
| `plus.site24x7.<dc>` (`/applog/*`) | Log type catalog and creation, collector registration |
| `logc.site24x7.<dc>` (`/upload`) | Sending log records |
| `management.azure.com` | ARM: list resources, manage diagnostic settings, storage accounts, own app settings, function keys |
| `*.blob/queue/table.core.windows.net` | The collector's own storage (state, queues) and the regional log storage accounts |
| Managed identity endpoint (local to the Function App) | Azure access tokens |
| `api.github.com`, `github.com`, `objects.githubusercontent.com`, `release-assets.githubusercontent.com` | Update checks and update packages, only when `UPDATE_CHECK_URL` is set (the template sets it to this repository); the two download hosts only through `github.com`'s redirect |

`<dc>` is the Site24x7 data center chosen at deployment: `com` (US), `in`, `eu`, `net.au`, `cn`, `jp`, `ca`, `uk`, `sa`, `ae` or `sg`.

**Requests that carry the Device Key** (Site24x7 API calls, registration and uploads) go over HTTPS only and refuse HTTP redirects. A redirect is reported as an error and never followed, so the key is never sent to another host. The key is never put in a URL: API calls and registration send it in a POST form body, and uploads in the `X-DeviceKey` header. Only while a Site24x7 server does not yet offer the POST form of the two log type calls (`/applog/azure/logtype_supported`, `/applog/azure/logtype`) does the collector fall back to the earlier GET form, which carries the key in the query string.

The Site24x7 addresses come from the `SITE24X7_BASE_URL` app setting. The upload host can be overridden with `SITE24X7_UPLOAD_DOMAIN`, for testing. Whoever can change app settings can therefore redirect where logs and the key are sent; that requires Contributor or Website Contributor on the Function App, which already allows deploying other code to it, so the overrides are not limited to Site24x7 hosts (section 12).

---

## 2. Identities and credentials

| Credential | Where it is | Used for |
|---|---|---|
| System-assigned managed identity | Azure-managed | All ARM calls |
| `AzureWebJobsStorage` / `DEPLOYMENT_STORAGE_CONNECTION_STRING` | App settings (connection strings with the account key of the collector's own storage account) | Functions runtime, the collector's state, scan queue |
| Regional storage account keys | Read at run time through ARM `listKeys` (Storage Account Contributor on the collector's resource group), held in memory only. With `STORAGE_AUTH=identity` the managed identity is used instead and no key is read | Reading the buffered log blobs |
| Site24x7 Device Key | App setting `SITE24X7_API_KEY` (encrypted at rest by Azure) | Authenticating to Site24x7. It is not stored with the saved log type configurations, and the collector never writes it to its logs. (On the Site24x7 side, a request with an unknown Device Key is logged by Site24x7's own log-collection service; that is outside this collector.) |
| Function App host keys | Azure-managed | Authorize every HTTP endpoint (section 7). Used by you, for example to open the dashboard. **Never sent to Site24x7.** |
| `site24x7` function key | Azure-managed; created by the collector on the 19 functions Site24x7 calls or opens for its admins (including the dashboard) | **Sent to Site24x7** at registration (section 6). It opens the dashboard, with its debug data and health endpoint, for Site24x7 admins (section 6). |

**Rotation**
- **Device Key:** update `SITE24X7_API_KEY`. Uploads always use the current setting.
- **Host keys:** rotate in the Azure portal. This doesn't affect Site24x7.
- **`site24x7` key:** rotate it on any one of its functions. Within 15 minutes the collector notices, sets one new value on all of them, and re-registers with Site24x7.
- **Storage account keys:** rotate the collector's own account and update the two connection strings. Regional account keys are read fresh on every run.

The deployment template writes no key to its outputs. `dashboardUrl` is the address without a key.

---

## 3. Roles granted to the managed identity

| Role | Scope | Why |
|---|---|---|
| Reader | Each monitored subscription | List resources and their log categories |
| Monitoring Contributor | Each monitored subscription | Create, update and delete diagnostic settings |
| Storage Account Contributor | The collector's resource group (`s247-diag-logs-<suffix>-rg` or `s247-diag-logs-rg`) | Create and manage storage accounts and lifecycle policies, bootstrap containers and read account keys |
| Website Contributor | The exact Function App resource | Manage its app settings and function keys, and redeploy its code for self-update |
| Site24x7 Collector RG Delete v1 (custom) | The collector's resource group | Read and delete that resource group. The hosting subscription holds the shared definition. |
| Locks Contributor (built-in: read, create and delete locks, nothing else) | The collector's own resource group | Removing its own lock (`s247-lock-*`) before Delete Collector deletes the group |

The managed identity cannot write role assignments. The installer needs Owner, or Contributor plus User Access Administrator, to deploy resources, create the shared role definition (`Microsoft.Authorization/roleDefinitions/write` on the hosting subscription) and assign roles at the required scopes.

Existing collectors keep their resource-group Contributor grant after a code update or incremental template redeploy. An administrator must run `bash setup/migrate-roles.sh --app <name> --rg <group> --subscription <hosting-subscription>` to review the plan, then rerun it with `--apply`. Apply needs role assignment delete permission and saves a nonsecret progress manifest in the current directory. Review inherited grants in the plan and verify storage, Function App operations and Delete Collector with the collector identity after migration.

Azure requires custom role names to be unique in the tenant. This release uses one fixed name and limits the role definition to the hosting subscription. A second hosting subscription in that tenant can encounter a name conflict. The CLI generates the definition ID on creation, so an ARM deployment after CLI creation can also encounter a name conflict. [Azure custom role properties](https://learn.microsoft.com/en-us/azure/role-based-access-control/custom-roles#custom-role-properties)

Monitoring Contributor covers diagnostic settings on every resource in the subscription, so a compromised collector could change or remove diagnostic settings it did not create. The collector itself only touches settings named for this collector (`s247-diag-logs-<suffix>`). It removes the older shared name `s247-diag-logs` only when that setting sends to this collector's own storage account.

**Locks:** the resource group gets a CanNotDelete lock at deployment. The collector removes locks only for Delete Collector, and only its own (named `s247-lock-*`), with the Locks Contributor role on its own group; it cannot grant roles. Otherwise it never deletes a storage account (section 5).
A collector installed from an older template and then updated in place does not have the Locks Contributor role: Delete Collector reports that its lock could not be removed until the template is deployed again (or an admin removes the lock).

**Delete Collector** (`POST /api/delete-collector`, the Function App's name typed as confirmation): a queued job switches log collection off, removes every diagnostic setting of this collector and empties its storage. It stops if any setting remains. It then checks that the resource group holds only this collector's resources (and the alert rules Application Insights creates); if it finds anything else, for example the customer's own resources in a group chosen on the deployment form, nothing is deleted and the resources are reported. Then it removes its own locks (a lock of any other name stops it), reports "deleting" to Site24x7 and starts deleting the group. Left for an admin: the Reader and Monitoring Contributor grants on the monitored subscriptions (shown as "Identity not found" once the identity is gone), the subscription-level deployment record, and any Entra ID diagnostic setting a tenant admin created. The shared custom role definition stays in the hosting subscription. An administrator can delete it once no assignments reference it.

**Ownership:** each storage account carries an `s247-collector` tag naming its collector. A collector only reads, adopts or changes its own accounts, even when several share a resource group. It never overwrites or deletes a diagnostic setting with its name that sends somewhere other than its own resource group.

---

## 4. Filters chosen at deployment

A deployment collects at once; there is no separate approval step. The portal form's second page decides what is collected before anything is created:
- **Subscriptions:** the subscription that hosts the collector is always included, and the other active subscriptions where the deploying user can grant access (Owner, or Contributor and User Access Administrator) when selected (all by default). The managed identity gets Reader and Monitoring Contributor in each included subscription, and nowhere else. The collector also monitors any other subscription where someone later gives its identity access.
- **Regions and resource types:** include lists; all by default, which also covers ones added later. Global resources are always included.
- **Tags:** resources with any of the excluded tags are not collected; if include tags are set, only resources with at least one of them are.

The template passes these to the collector once (`INITIAL_RESOURCE_FILTERS`). On first use the collector validates them and saves them as its filters, without overwriting filters that already exist. If they are invalid or cannot be saved, the scan stops instead of collecting everything. Later changes are made in Site24x7 and are never replaced by the deployment's values.

---

## 5. What the collector changes in your tenant

Once collecting, every scan (every 6 hours, and on demand) does the following:
- **Diagnostic settings:** creates or updates this collector's diagnostic setting on each resource that is not excluded, sending the resource's log categories to the regional storage account.
- **Storage accounts:** creates one storage account per region that has resources.
  - It applies a lifecycle rule that deletes blobs after `BLOB_RETENTION_DAYS`, 1 by default.
  - Public blob access is off and TLS 1.2 is the minimum.
- **Clean-up:** removes this collector's setting from resources that became excluded or were deleted.
- **Unused storage:** keeps a storage account whose region (or, for the Entra ID account, Entra ID) is no longer collected, and changes its lifecycle rule to delete blobs after 1 day. Logs that still reach it, through a diagnostic setting that could not be removed or a failed push, do not build up. When the region is collected again, the normal rule comes back. Accounts are never deleted, because a deleted account's name can be taken by anyone in Azure.
- **Site24x7:** creates the Site24x7 log types for new categories.

**Safeguards**
- If resource discovery is incomplete (a subscription could not be listed, or a check failed), the scan removes nothing that run: no settings and no storage.
- A scan that can't read the resource filters stops.

**Admin actions**
- They can pause/resume processing through a shared storage flag, without restarting the Function App. Changes to automatic scans, the general log type and own-resource collection still update app settings (`AUTO_SCAN_ENABLED`, `GENERAL_LOGTYPE_ENABLED`, `MONITOR_PIPELINE_RESOURCES`) and restart it.
- They can switch log collection off (`PUT /api/collection`). Forwarding stops at once; a queued job then removes this collector's diagnostic settings from every resource and empties its log storage accounts (every container, and the processing checkpoints for them), sweeping them again every 30 minutes for a day to catch logs Azure Monitor still writes. The accounts stay in place, empty (the resource group lock forbids deleting them, and a released storage name can be taken by anyone). No scan sets anything up while collection is off. Switching it on resumes forwarding and runs a scan. Neither needs an app-setting change or a restart.

---

## 6. What Site24x7 holds and can do

The collector registers with Site24x7 after every scan, on restart, when its key changes (see Operational freshness and connectivity). It sends:
- its Function App name, address, resource ID, subscription, resource group and region;
- its version and a status summary;
- the **`site24x7` function key**. This is a dedicated key, not a host key, and the collector creates it on just these 19 functions: status, scan, processing, collection, delete-collector, ignore-list (get and put), disabled-logtypes (get and post), entra-logtypes, general-logtype (get and put), settings, configured-resources, check-update, remove-diagnostic-settings, and the dashboard with the debug and health functions its page uses. Site24x7 Super Admins and Admins can get the dashboard address from Site24x7's API (`GET /applog/azure/collectors/{id}/dashboard`); Site24x7 builds it with this key on each request and audits it. The Site24x7 page itself has no button for it. The dashboard removes the key from the address bar and history at once (below), so it stays only in that tab. Revoke it with `SITE24X7_KEY_EXCLUDE=*`, or rotate it by deleting the `site24x7` key on those functions (the collector creates a new one at its next registration).

Site24x7 stores the key encrypted. With it, Site24x7 admins can run those actions from the Site24x7 page. Each action is:
- available to Site24x7 Super Admins and Admins only;
- built by Site24x7's server from validated fields; the browser never sends a URL or a raw request body;
- audited in Site24x7.

For these actions the key never reaches the browser: Site24x7's server calls the collector. Opening the dashboard is different: the admin's browser receives the key in the dashboard address, and the dashboard keeps it in that tab's session storage for its own requests. The dashboard's controls are read-only, but the key itself is not: whoever holds it can call all 19 functions until it is rotated or excluded. Site24x7 checks at registration that the Function App itself accepts the key.

**Limiting or removing Site24x7's reach.** Set the app setting `SITE24X7_KEY_EXCLUDE`:
- A comma-separated list of functions (for example `RemoveDiagSettings,CheckUpdate`) takes Site24x7's key away from those functions only.
- `*` takes it away from all of them, and the collector then stops reporting to Site24x7.

The resource group lock forbids deleting keys, so the collector revokes a function's key by overwriting it with a random value nobody holds.

## 7. HTTP endpoints

All 19 HTTP functions use `authLevel: function`. Each needs a valid function or host key, and there is no anonymous endpoint (including `/api/health`). They are: dashboard, status, health, debug, scan, processing, collection, delete-collector, settings, ignore-list (get and put), disabled-logtypes (get and post), general-logtype (get and put), entra-logtypes, configured-resources, check-update, remove-diagnostic-settings.

**Input checks**
- Request bodies must be JSON objects.
- On/off values must be real JSON booleans, and numbers must be integers in range.
- Settings come from a fixed allowlist.
- Resource filter lists are checked by type and size: at most 1,000 entries of up to 500 characters, with no `null` values.
- Log category and Entra category names are checked against known values.

**Dashboard**
- The page is opened with the key in the address (`?code=`). It immediately removes the key from the address bar and history, keeps it in session storage for that tab, and sends it to the API in the `x-functions-key` header, never in a URL.
- It sets `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, no-cache headers and a Content Security Policy whose `script-src` allows only the page's own script, by a new random nonce on every request (no `'unsafe-inline'` scripts, no inline event handlers).
- It HTML-escapes every value it displays.
- Site24x7 admins open it from Site24x7 with the `site24x7` key (section 6). Anyone else opens it with a host key from the Azure portal.

**Health:** `/api/health` reports only that the app runs and that its modules import; it makes no Azure calls and lists no resources.

**Rate limits:** there is no application-level rate limit on the collector's endpoints. Site24x7 limits its own calls (20 actions per user per 5 minutes).

---

## 8. Data handling

- **Buffering:** logs are buffered in the regional storage accounts until they are sent.
  - The collector never deletes blobs.
  - The lifecycle rule deletes them after `BLOB_RETENTION_DAYS`, whether or not they were sent.
  - If Site24x7 can't be reached for longer than that, the oldest logs are lost.
  - Sent logs are not needed, so the default of 1 day only leaves time to resend after an outage. To keep logs longer, set `BLOB_RETENTION_DAYS` on the Function App; see [Log retention](../README.md#log-retention).
- **Retries:** an upload that fails for a reason a retry can fix (Site24x7 unreachable, timeout, HTTP 408 / 429 / 5xx, or the Device Key refused) is retried on the next run, every 2 minutes, while the logs are still kept. The Device Key counts as refused on 401 / 403, and on a 400 when Site24x7's API refuses the key too (the upload service answers 400 to an unknown key, for example after the key was rotated).
  - Records Site24x7 refuses for good (HTTP 400 with a valid Device Key, 404 / 415 / 422, or a single record still too large after splitting on 413) are dropped and counted, not retried.
  - Delivery is at least once: a run that stops between an upload and saving its checkpoint, or a block range whose records cannot be split at block boundaries, can send some records again.
- **What is sent:** only the fields the Site24x7 log type defines are taken from each record.
  - Masking, hashing and derived fields from the log type configuration are applied before sending.
  - Masking and hashing fail closed: if a rule cannot be applied, the whole field is withheld.
  - The Function App name is added as the log source (`s247agentuid`), and the event time as `_zl_timestamp`.
- **Disabled categories** are not sent, including through the general log type. If the list of disabled categories can't be read, the run is skipped, and the logs wait for the next run.
- **Logging:** unparseable records are counted but never written to the collector's logs.
- **Encryption:** data is sent over TLS 1.2 or later. Storage is encrypted at rest by Azure.

---

## 9. Self-update

Updates come from the GitHub releases of `UPDATE_CHECK_URL`, which the template sets to this repository. **Automatic installs are off by default** (`AUTO_UPDATE_ENABLED=false`): the daily check only records what is available, and an update is installed when an admin asks for it from Site24x7. Every gate below applies to both.

**Before deploying a release, the updater checks:**
- the channel: pre-releases are refused unless `UPDATE_CHANNEL=prerelease`;
- the age: releases younger than `MIN_RELEASE_AGE_MINUTES` (60) are skipped. The age is counted from the release's newest change: its publication, or the upload of its `version.json` or package. Replacing a file of an older release starts the wait again. A release whose date is missing or unreadable is not installed, and drafts are refused;
- the release's version, dates and pre-release flag come from GitHub; the release's `version.json` cannot change them, and a `version.json` naming another version is refused;
- the package must be a file of that same release of the configured repository (`https://github.com/<owner>/<repo>/releases/download/...`). Downloads follow only redirects within that repository's releases or to GitHub's download hosts, over HTTPS. For a custom update source (your own HTTPS host), the package and every redirect must stay on that source's host and port, and its `version.json` must carry `published_at`;
- the package's SHA-256 must match the release's `version.json`; a release without a digest is refused, with no setting to turn this off;
- the zip: archive integrity, application `.py` files parse (vendored `.python_packages` is excluded), every `.json` file is valid, and the required files are present;
- the package's `VERSION` must equal the version the release advertises, so an older package can't pass the downgrade check;
- every function and shared module imports with the package's own dependencies. The import check runs in a separate process that is not passed the collector's settings (no Device Key, storage keys or managed identity endpoint), and not while another update is already in progress. It is not a sandbox (section 12);
- the bytes whose SHA-256 was checked are the bytes that are installed.

AutoUpdater records each run as an event; the new version confirms the update on its first processing run.

**Release builds**
- Releases are built by GitHub Actions from the tagged commit.
- The workflow validates the version first and pins its actions to commit SHAs.
- It never replaces a published release: a run for a version that is already published stops, a tag that exists without a release is refused, and only an unpublished draft left by a failed run is rebuilt. There is no option to force it.
- The repository does not yet enforce this on its own: immutable releases are off (see section 12), so anyone with write access to the repository could still edit a release by hand.

**Controls**

| App setting | Effect |
|---|---|
| `AUTO_UPDATE_ENABLED=true` | The daily run installs updates on its own (default `false`: it only checks). |
| `SKIP_AUTO_UPDATE=true` | No automatic or manual update is applied. |
| `UPDATE_CHECK_URL` unset | No update checks at all. |
| `UPDATE_CHANNEL=stable` | The default: pre-releases are refused. |
| `PINNED_VERSION=x.y.z` | A pin freezes the collector at that version and never downgrades (`pinned_older` if the pin is older than installed). A newer pin installs only if it matches the fetched release; older releases are not fetched. |

**Manual update:** `GET /api/check-update` reports what is available, and `POST /api/check-update?apply=1` applies it. Site24x7 admins use **Update Collector** (Overview > Collector Details > Version).

**Installing the verified bytes:** after the checks, the collector copies the verified zip to its own storage account (`s247-packages`) and installs it with OneDeploy from a read-only link to that copy that expires after 6 hours, so Azure installs exactly the bytes that were checked.
- Before installing, the collector imports every function and shared module of the new version in a separate process, using only the package's own dependencies; a package that cannot load is refused. This catches package-loading errors but cannot guarantee startup or runtime health.
- An update counts as done only when the new version confirms on its first run (`update_state` in `/api/status`, which also records the previous version).
- A failed update is not rolled back automatically. To go back, install the previous release's package (`az functionapp deploy --type zip --src-url https://github.com/site24x7/azure-log-collector/releases/download/v<previous-version>/released-package.zip`).

---

## 10. Audit and troubleshooting data

- **Application Insights** receives the Function App's logs, if it is configured.
- **Collector events:** admin actions are recorded in the collector's event log (`log_audit`), along with scans, update runs and health checks. These records live in the collector's own storage account, keep only the most recent events and can be changed by anyone who can write to that account, so they are **not tamper-evident**. Use Application Insights or Site24x7's audit log for a protected trail.
- **Site24x7:** records an audit entry for every action an admin runs from the Site24x7 page.
- **Debug bundle:** the dashboard can export one, with secrets redacted. Clearing debug events takes a POST.

---

## 11. Uninstall

- **Delete Collector in Site24x7 (in-product uninstall):** removes this collector's diagnostic settings and empties its storage, then deletes its resource group, the Function App with it. It deletes nothing if a setting remains, if the group holds anything that is not the collector's, or if a lock other than its own is present (section 3). The subscription role assignments, the deployment record and any Entra ID diagnostic setting a tenant admin created are left for you to remove. Otherwise, uninstall in these steps:
- **Remove the collector's settings first:** **Turn Off Log Collection** on the collector's Configurations tab in Site24x7 removes this collector's diagnostic settings and empties its log storage.
- **Then run `setup/teardown.sh [--clean-diag-settings]`:**
  - It works only on the deployment's subscription and on a resource group tagged `managed-by=s247-diag-logs`.
  - It removes that group's locks, the managed identity's subscription role assignments, and the group itself, which holds the Function App, the regional storage accounts and their buffered logs.
  - With `--clean-diag-settings`, it also removes this collector's diagnostic setting from resources where it sends to this deployment's storage.
- **Deleting the resource group directly** does not remove diagnostic settings on your resources (they live on those resources) or the subscription-scope role assignments. Remove those separately.
- **In Site24x7:** delete the collector registration and the log types separately.

---

## 12. Known limits and open items

| Item | Status | Mitigation |
|---|---|---|
| Site24x7 holds a key to the collector's management endpoints (section 6) | By design (Site24x7 runs the admin actions) | Dedicated `site24x7` function key on 19 functions only; admin-only, server-built and audited actions in Site24x7; `SITE24X7_KEY_EXCLUDE` narrows or removes its reach. |
| A failed update is not rolled back automatically | Mitigated | A package whose functions cannot load (missing dependency, broken import, wrong Python build) is refused before install, by the release workflow and again by the collector. Packages are also checked (digest, structure, version) before install, releases install only after `MIN_RELEASE_AGE_MINUTES`, and the update is reported as confirmed only when the new version runs. The import check lowers the risk; it cannot prove the new version works at run time. Every release keeps its package as a release asset, and going back means installing the previous package again (README, Rollback). `SKIP_AUTO_UPDATE` stops updates; `PINNED_VERSION` freezes the collector at the pin and never downgrades (`pinned_older` for an older pin); a newer pin installs only if it matches the fetched release, and older releases are not fetched. |
| Masking and filter patterns come from Site24x7 and run with Python's backtracking regular expressions | Accepted | Patterns are defined by Site24x7, not by log content. Patterns longer than 2,000 characters are refused; a refused or invalid pattern fails only that log type's batch, which is retried next run. A rule that fails while applied is fail-closed (the field is withheld). |
| Release packages are not signed | Open | Every update check trusts the release's own `version.json` for the package digest, so someone who can publish or edit a release of the repository could ship a package that passes them. The dates and pre-release flag come from GitHub and count from the newest change to the release's files, so a new or edited release still waits `MIN_RELEASE_AGE_MINUTES`, during which it can be deleted. Signing releases (or GitHub artifact attestations checked by the updater) is the planned fix; immutable releases (next row) stop edits to published releases. |
| The import check runs the new version's code before it is installed | Accepted until releases are signed | The check runs only on a package that passed every other check and is about to be installed. It runs in a separate process that is not passed the collector's settings, but as the same user: it is not a sandbox, and code in a malicious release could still reach what the collector can reach (for example its files, or the collector process's own environment on Linux). Two update requests that start at the same moment can both run the check; only one installs. Signed releases would keep an unauthentic package from reaching this step. |
| Release packages the template and updater install | Open (repository setting) | The template and the updater install release assets. The release workflow publishes each release once with all its files (draft, then publish) and has no path to replace a published one. Immutable releases are not yet on for the repository; until a repository admin turns them on, anyone with write access could still change a published release's files or move its tag by hand. |
| Check for Updates (`/api/check-update?apply=1`) is reachable with the `site24x7` key | Accepted (Site24x7's Check for Updates and Update buttons) | The request cannot name a package or version: the collector installs only a newer release of its configured update source, after the URL, SHA-256, structure and import checks. A leaked key can at most start an upgrade to a genuine release. `SITE24X7_KEY_EXCLUDE=CheckUpdate` removes it from Site24x7's key. |
| The collector has destructive access in its own resource group | Residual risk | Its identity can still create arbitrary storage accounts in the group, read their keys, redeploy its Function App, remove group locks and delete the entire group. The narrower grants reduce general-purpose compute and network provisioning. Ownership, tag and name checks are application safeguards. Use a dedicated resource group. |
| Delete Collector is reachable with the `site24x7` key | Accepted, on by default (Site24x7's Delete Collector action) | Someone who obtains the stored key (for example through a compromise on the Site24x7 side) could delete the collector. POST only, with the exact Function App name; it refuses a group holding resources that are not the collector's, and removes only settings that send to the collector's own storage, so the worst case is losing the collector until it is redeployed; the customer's other resources and logs already in Site24x7 are not affected. `SITE24X7_KEY_EXCLUDE=DeleteCollector` removes it from Site24x7's key. |
| Check-then-write on diagnostic settings | Accepted (Azure limit) | Azure diagnostic settings have no conditional (ETag) writes. The collector reads each setting and changes or deletes it only if it sends to the collector's own storage; a change made by someone else between that read and the write is not detected. |
| Collector storage accepts connections from any network | Accepted (default) | Storage requires TLS 1.2 and blocks public blob access; access needs the account key or Azure RBAC. Restricting it to a virtual network (Function App virtual network integration, storage firewall with trusted Azure services allowed for diagnostic settings) is a hardening option the template does not configure. |
| `SITE24X7_BASE_URL` and `SITE24X7_UPLOAD_DOMAIN` accept any HTTPS host | Accepted | Needed for testing against non-production Site24x7 setups. Changing them needs the same Azure role as deploying code to the Function App (section 1). HTTPS is required and redirects are refused. |
| The dashboard address carries the function key once (`?code=`) | Accepted (Azure Functions keys) | The page removes it from the address bar and history at once, sends no referrer, and uses the `x-functions-key` header afterwards. The address can still be in browser history from before that, and in any proxy that logs full URLs. |
| The deployment template installs its package without a SHA-256 check | Accepted (Azure limit) | Azure's deployment from a package URL takes no digest. The template installs a release asset of a published, never-replaced release (see "Release packages" above). Self-updates always check the published SHA-256. `setup/setup.sh` deploys a local checkout (developers and testing), so it downloads no package. |
| No Key Vault, Private Endpoint or customer-managed key by default | By design (single template) | Key Vault references in app settings work for `SITE24X7_API_KEY`. The Flex Consumption plan supports virtual network integration; the template doesn't configure it. |
| Storage access uses account keys by default | Deferred | Managed identity storage works (`AzureWebJobsStorage__accountName` for the collector's own account, `STORAGE_AUTH=identity` for the regional accounts) and was verified on a test install, but it is opt-in. To make it the default, the template must also grant the identity Storage Blob Data Owner, Storage Queue Data Contributor and Storage Table Data Contributor on its group. Turning shared keys off on the regional accounts also depends on Azure Monitor writing diagnostic logs to them without keys, which is not yet proven. A mistake here stops the Functions host, and with it the self-update that would fix it, so the change gets its own beta cycle. |
| The Device Key is an app setting, not a Key Vault secret | Accepted | Anyone who can deploy code to the Function App can read the key either way, because the code reads it at run time. A vault per install adds cost and soft-delete naming conflicts (a redeploy with the same name is blocked for the retention period) and a first-start gap while its role assignment propagates. Every path that writes the key would change too. If a policy requires it, a Key Vault reference in `SITE24X7_API_KEY` works without code changes (row above). |
| Subscription role assignments remain after Delete Collector | Accepted (Azure limit) | Deleting the Function App deletes its system-assigned managed identity, so the remaining Reader and Monitoring Contributor assignments point to an identity that no longer exists (the portal shows "Identity not found") and cannot be used. Removing them from inside the collector would need permission to delete role assignments at subscription scope, far more than this cleanup justifies. Remove them in Access control (IAM), or use `setup/teardown.sh`, which removes them. |

## 13. Common questions

| Question | Answer |
|---|---|
| Can it read data outside its own resource group? | It reads the resource inventory and log categories of the monitored subscriptions, and the log blobs in its own regional storage accounts. It does not read data of your other resources (disks, databases, other storage accounts). |
| Can it change my resources? | It manages diagnostic settings on resources in the monitored subscriptions (only its own, as described in section 3). It creates storage accounts in its own resource group (it never deletes them, except when Delete Collector deletes the whole group), and writes its own app settings. It starts collecting as soon as it is deployed, limited by the filters chosen on the deployment form (section 4). |
| Can it change permissions? | No. It has no role-assignment rights. |
| What if the GitHub repository were compromised? | An attacker would need to publish or edit a release that passes the update gates (section 9); its dates come from GitHub and count from the newest change, so it still waits for the age gate, and automatic installs are off by default. Releases are not yet signed (section 12). You can turn updates off (`SKIP_AUTO_UPDATE=true`) or point `UPDATE_CHECK_URL` at your own fork. |
| What if Site24x7 were compromised? | With the Device Key, an attacker could send logs into your Site24x7 account. With the stored `site24x7` key (section 6), they could call those 19 endpoints, for example change settings, switch log collection off, delete the collector (it never deletes a resource group holding anything but its own resources), or open the dashboard and its (redacted) debug data. Revoke it with `SITE24X7_KEY_EXCLUDE=*`. They cannot reach your other Azure resources: the collector's identity is limited as described in section 3. |
| Can I check what is deployed? | Each release zip is built by GitHub Actions from a tagged commit, with its SHA-256 in `version.json`. Compare the running package with the tag. |

## Operational freshness and connectivity

Discovery and log processing are different schedules: discovery runs every six
hours by default; processing is scheduled every two minutes. Registration updates
Site24x7 after scans and on a worker's first BlobLogProcessor run. Failed
registration is retried and key changes are checked every 15 minutes.
It is not repeated every processing cycle and there is no periodic full-registration
heartbeat. Live authenticated status reads provide current health without rewriting
the database registration row. Pause/resume returns the saved state directly and
does not wait for a callback registration.

The Site24x7 detail page handles the two directions independently:

- If its authenticated Function App status read fails, returns a non-success HTTP
  response or an invalid body, it shows a collector API problem. It cannot infer
  the collector's current outbound health from that failure.
- If the API answers, its `operational_status` shows the last scan's Site24x7 API
  reachability and bounded phase/HTTP errors, plus the last observed upload
  attempt (`ok`, `failed`, `refused`, `rejected`) and its observation time.
  A reachable Function App does not prove that it can upload to Site24x7.
- With no fresh report or live snapshot for twenty-six hours, the page marks the
  historical status unavailable; a failed live check is shown immediately. Removing a stale registration still requires
  the separate twenty-six-hour policy. Viewer/list data remain registration
  snapshots; the existing live-read API is admin-only.

Refresh on the detail page re-reads the live collector status. While the collector
page is visible it also refreshes once a minute, so current status checks
continue without a manual reload. Live reads never
rewrite LAST_SYNC_TIME or claim that registration succeeded. Detailed errors are
allowlisted as phase/HTTP status only; response bodies, URLs and keys are omitted.

`last_processing_time` is the latest recorded processing-run completion, including
runs that uploaded zero records. It is not the last successful upload. Early
returns/failed runs can have no summary. `upload_status_time` identifies an actual
upload attempt: empty runs do not clear an earlier error. The last observation is
looked up in a bounded fifty-run history, so its absence means unknown. HTTP200
is receiver acknowledgement and does not prove that records are indexed.

A Site24x7 service outage can block both catalog calls and registration. Use
live status and report freshness to check the collector while reporting fails.

A failure of Site24x7's own collector-data REST endpoint is not evidence that
the Function App is unreachable. The client requires a recognised proxy result
(accepted + http_status) before classifying the collector API. A browser HTTP
error, missing result or Site24x7 error object shows Site24x7 API request failed,
with collector status unknown; it does not advise checking Azure. Settings and
filters use this same distinction. A stale report is historical evidence, not
a second diagnosis of an Azure outage.

### Pause/resume response time

`PUT /api/processing` saves `config/processing-control.json` rather than changing
an Azure app setting. It does not restart the Function App, enumerate keys or
wait for a registration callback. Status reads and each processing invocation
read this shared value without a worker-local cache. Only an absent control blob
uses the legacy `PROCESSING_ENABLED` app setting; storage/corrupt-state errors
must not permit processing. A failed save returns an error rather than success.
The next scheduled run observes the flag; a run already in progress may finish.
Other app-setting changes can still restart the collector. Network/storage and
audit persistence can still affect latency; no live response-time SLA is claimed.
