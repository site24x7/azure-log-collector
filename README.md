# Azure Log Collector

Automatically collects diagnostic logs from **all** Azure resources across your subscriptions and forwards them to Site24x7 AppLogs.

**One-time setup, zero ongoing maintenance.** A timer trigger discovers new resources every 6 hours and configures them automatically.

## How It Works

```
Azure Resources ──► Storage Accounts (per region) ──► Function App ──► Site24x7 AppLogs
                          ▲                                │
                     Diagnostic Settings              Timer Trigger (6h)
                     (auto-configured) ◄──── discovers new resources
```

- **Storage Account per region** — Diagnostic settings stream logs to a storage account in the same region
- **Function App** — BlobLogProcessor polls every 2 min, parses logs, forwards to Site24x7
- **Web Dashboard** — Read-only status, filters, resources and debug data (settings are changed in Site24x7)

---

### Storage-name availability and repeat deployments

Azure storage names are globally unique. An account can be unavailable even
when it is absent from your subscription. Repeating the same deployment or
changing its deployment name does not change the default subscription-derived
suffix.

For existing deployments, leave `deploymentSuffix` empty to preserve legacy
names, or keep the exact suffix previously chosen. For a **fresh installation**,
set `deploymentSuffix` in the Azure template parameters to a new 12–13 character
lowercase alphanumeric value. The resolved suffix is included in deployment
Outputs; save it and reuse it for updates. Shell setup uses `DEPLOYMENT_SUFFIX`
in `config.env` for the same purpose. Do not change a live collector's suffix,
location, or deployment method as an upgrade. Each suffix gets its own resource
group, `s247-diag-logs-<suffix>-rg`; installs without a suffix keep
`s247-diag-logs-rg`. To redeploy an existing collector in place, set the
`resourceGroupName` parameter to the group it already uses.

These rules cover the accounts created at deployment, which fail the deployment
with Azure's error when a name is taken. The storage accounts the collector
creates later, one per region it finds resources in, fall back to a random name
when the generated one is taken; the collector finds them by their tags.

Check an explicit ARM suffix before deployment (Azure CLI login required):

```bash
python3 setup/check-storage-names.py --suffix <chosen-suffix> --region centralindia \
  --subscription <subscription-id>
```

The check is read-only: it checks host, seed and optional tenant storage names,
allows reuse of tagged collector accounts in the same resource group/location,
and fails if availability or ownership cannot be verified. Availability can
change after the check; Azure's deployment validation remains authoritative.
Shell setup performs these checks before provisioning infrastructure.

Suffixes of six characters or fewer retain legacy names. Longer suffixes keep
the entire suffix in compact host/seed/tenant names; other regional names hash
the full suffix and region into at most 24 characters. This requires the
matching updated collector code—do not combine a new long suffix with an older
collector package that still truncates regional names.

The template creates a **Flex Consumption** Function App (Python 3.13) and installs
the release package with OneDeploy. The package already contains its Python
dependencies, so nothing is built in Azure. The template installs the release's
own `released-package.zip` asset (the file name Flex Consumption documents for
OneDeploy; OneDeploy follows GitHub's download redirect). A successful ARM
validation is not proof of code startup; verify `/api/health` and actual
ingestion after deployment.

**Which key opens the dashboard.** The deployment's `dashboardUrl` output is the
address without a key (keys are never written to deployment outputs). Open it with
the Function App's **host** key named `default` (App keys > Host keys > default).
The Dashboard function's own key (Functions > Dashboard > Function keys), also
named `default`, opens only the page: every data request it makes returns 401.
Avoid `_master`, which also grants key management.

## Quick Start

Since v1.2.0, the installer needs **Owner** or **Contributor plus User Access
Administrator** to deploy resources, assign roles at the required scopes and create the custom
role definition (`Microsoft.Authorization/roleDefinitions/write` on the hosting subscription).
Existing collectors keep their resource-group Contributor grant until an administrator runs
`setup/migrate-roles.sh` with `--apply`. Run it first with `--app <name> --rg <group>
--subscription <hosting-subscription>` to review the read-only plan.

### Option A — Deploy to Azure (portal)

One-click ARM deployment. The public template is available at a pinned Git tag; no GitHub sign-in is required.

| Version | Button / URL |
|---|---|
| **Stable — v1.2.2** | [![Deploy to Azure](https://aka.ms/deploytoazurebutton)](https://portal.azure.com/#create/Microsoft.Template/uri/https%3A%2F%2Fraw.githubusercontent.com%2Fsite24x7%2Fazure-log-collector%2Frefs%2Ftags%2Fv1.2.2%2Fsetup%2Fazuredeploy.json/createUIDefinitionUri/https%3A%2F%2Fraw.githubusercontent.com%2Fsite24x7%2Fazure-log-collector%2Frefs%2Ftags%2Fv1.2.2%2Fsetup%2FcreateUiDefinition.json) |

Raw URLs (if you prefer to paste directly into `Template spec deployment`):

- **Stable v1.2.2:**
  `https://raw.githubusercontent.com/site24x7/azure-log-collector/refs/tags/v1.2.2/setup/azuredeploy.json`

Pre-release versions (alpha/beta/rc) are available only by their tag, e.g.
`https://raw.githubusercontent.com/site24x7/azure-log-collector/refs/tags/v<version>/setup/azuredeploy.json`.

If the subscription already has a collector in the target resource group (or one with the same
suffix), the form says so and asks you to tick **Update the existing collector** before going on;
enter a different deployment suffix to add a second collector instead. To update a collector's
version, use Site24x7, not a new deployment.

The collector starts collecting as soon as it is deployed. The portal form's second page
chooses what is collected first: the other subscriptions to include (the deployment's own
subscription is always included), the regions and resource types to include (all by
default, including ones added later), and tags to exclude or include. They are saved once
as the collector's filters; change them later in Site24x7 (the collector's
Configurations tab). To add a subscription later, give the collector's managed identity Reader and
Monitoring Contributor on it; the next scan finds it.

### Option B — Shell deploy

### Prerequisites

- Azure CLI (`az`) installed and logged in
- `jq`, `zip` and `python3` installed
- One or more Azure subscriptions with resources to monitor

### Step 1: Clone & Configure

```bash
git clone https://github.com/site24x7/azure-log-collector.git
cd azure-log-collector/setup
cp config.env.example config.env
```

Edit `config.env`:
```bash
# REQUIRED — your Azure subscription ID(s), comma-separated
SUBSCRIPTION_IDS="xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"

# REQUIRED — your Site24x7 Device Key
SITE24X7_API_KEY="your-device-key-here"

# OPTIONAL — Azure region (default: eastus)
FUNCTION_APP_REGION="eastus"
```

### Step 2: Deploy

```bash
bash setup.sh
```

This takes 5–10 minutes and provisions:
- Resource group, storage account, Function App
- Managed identity with Reader and Monitoring Contributor on the monitored subscriptions,
  Storage Account Contributor, Locks Contributor and Site24x7 Collector RG Delete v1 on
  the collector's resource group, and Website Contributor on the Function App itself
- Initial resource scan and diagnostic settings configuration

The collector starts collecting as soon as it is deployed. To add a subscription later, give
the collector's managed identity Reader and Monitoring Contributor on it; the next scan finds it.

At the end, you'll see the **Dashboard URL** — open it in your browser.

### Step 3: Open the Dashboard

The dashboard is served directly from the Function App:
```
https://<FUNCTION_APP_NAME>.azurewebsites.net/api/dashboard?code=<HOST_KEY>
```
Use the Function App's host key named `default` (see **Which key opens the dashboard** above).

---

## Dashboard

| Tab | What it shows |
|-----|---------------|
| **Overview** | Subscriptions, regions, last scan details, errors |
| **Filters** | Include lists (subscriptions, regions, resource types), include/exclude tags, and which log types are on |
| **Resources** | All configured resources with categories and storage accounts |
| **Platform Logs** | Tenant-level sources such as Entra ID logs, and which of their log types are on |
| **Debug** | System health, config validation, recent events, processing runs |

The dashboard is read-only. Scans, updates, filters, log types and the Log Collection switch are
changed from the collector's page in Site24x7 (AppLogs > Azure Diagnostic Logs).

---

## Teardown

### Delete Collector (from Site24x7)

**Delete Collector** on the collector's page in Site24x7 uninstalls the collector from inside
Azure. You confirm it by typing the Function App's name. The collector then:

1. switches log collection off, removes its diagnostic settings from every resource and empties
   its log storage accounts; if any setting cannot be removed, it stops and deletes nothing;
2. checks that its resource group holds only the collector's own resources and no lock other
   than its own; otherwise it deletes nothing and reports what it found;
3. removes its own lock and deletes the resource group, the Function App with it.

Left for an admin to remove: the managed identity's Reader and Monitoring Contributor role
assignments on the monitored subscriptions, the subscription-level deployment record, and any
Entra ID diagnostic setting a tenant admin created. The shared Site24x7 Collector RG Delete v1
role definition remains in the hosting subscription. Progress shows in Site24x7 until the
collector is gone.

### teardown.sh

```bash
cd azure-log-collector/setup
bash teardown.sh
```

Works only on the deployment's subscription and a resource group tagged
`managed-by=s247-diag-logs`: removes its locks and the identity's role assignments it finds,
then deletes the resource group. The shared custom role definition remains in place.
Add `--clean-diag-settings` to also remove this
collector's diagnostic setting from resources where it sends to this deployment's storage
(or use **Turn Off Log Collection** in Site24x7 first, which removes them).

## Log Retention

Logs wait in the regional storage accounts only until they are sent. A lifecycle rule
(`s247-diag-logs-retention`) deletes them **1 day** after they were last written, whether or
not they were sent. Sent logs are not needed again, so the day is only there to resend after
an outage. If Site24x7 can't be reached for longer than the retention, the oldest logs are lost.

### Keeping logs longer

Set the `BLOB_RETENTION_DAYS` app setting on the collector's Function App to a whole number of
days (1 or more):

- **Azure portal:** open the Function App in the collector's resource group, go to
  **Settings → Environment variables → App settings**, add `BLOB_RETENTION_DAYS` (for example
  `7`), then **Apply** and **Confirm**. The Function App restarts.
- **Azure CLI:**
  ```bash
  az functionapp config appsettings set -g <collector-resource-group> -n <function-app-name> \
    --settings BLOB_RETENTION_DAYS=7
  ```

The next scan (every 6 hours, or one started from Site24x7) updates the rule on every regional
storage account. Azure runs lifecycle rules about once a day, so a change can take up to a day to
apply, and logs already deleted can't be brought back. To go back to the default, delete the
setting. Notes:

- Storage cost grows with the retention (about $0.02 per GB per month).
- A value that is not a whole number of 1 or more is ignored, and the default is used.
- Accounts the collector no longer uses (their region, or Entra ID, is not collected) keep a
  1-day rule whatever the setting.
- The setting is kept across updates, which replace only the code. Redeploying the ARM template
  replaces the app settings, so set it again after a redeploy.

## Cost Estimate

| Resource | Cost |
|----------|------|
| Function App (Flex Consumption, 2,048 MB instances) | Billed per GB-second while functions run, plus executions; see [Azure Functions pricing](https://azure.microsoft.com/pricing/details/functions/). Grows with log volume. |
| Storage Account (per region) | ~$0.02/GB/month |
| Storage operations | Every 2 minutes the collector lists each regional account's containers and blobs and reads new log data. Listing costs $0.05 per 10,000 calls and reads $0.004 per 10,000 (Hot LRS, December 2026), whatever the region; one demo region with seven log types made about 313 list calls an hour, about $1.10 a month. Writes by the diagnostic settings are billed too ($0.05 per 10,000). |
| Application Insights (Log Analytics workspace) | The collector's own troubleshooting logs: warnings, errors, the background functions' activity and the Functions host's health metrics; the volume grows with the number of log uploads. A test deployment making about 400 uploads an hour wrote about 1.4 MB an hour (about 1 GB a month). The first 5 GB a month per billing account are free, then $2.76/GB (December 2026 list price); a daily cap of 0.2 GB limits the worst case. |
| Data transfer between regions | The Function App reads each region's logs from that region's storage account. Logs in the Function App's own region are free to read; logs in other regions are billed as inter-region data transfer, charged by the region the logs leave: within North America or Europe $0.02/GB, from North America or Europe to another continent $0.05/GB, within or from Asia, Oceania, the Middle East and Africa $0.08/GB, South America $0.16/GB. |
| Data transfer to Site24x7 (internet egress) | Uploads leave Azure from the Function App's region, gzip-compressed. The first 100 GB a month are free, then from about $0.087/GB (North America, Europe) to $0.12/GB (for example Central India). |
| **Total (typical)** | **~$5–10/month** (plus data transfer, which grows with log volume) |

Diagnostic settings write to a storage account in the resource's own region, so that step has no
data transfer cost. To keep the inter-region cost low, deploy the collector in the region where
most of your logs are. Prices are Azure list prices (December 2026) and change over time; see
[Bandwidth pricing](https://azure.microsoft.com/pricing/details/bandwidth/).

No Event Hubs needed — storage-based polling eliminates the ~$11/region/month cost.

---

## Project Structure

```
├── setup/
│   ├── config.env.example    ← Configuration template
│   ├── setup.sh              ← One-click provisioning
│   ├── teardown.sh           ← One-click cleanup
│   ├── azuredeploy.json      ← ARM template
│   ├── createUiDefinition.json    ← Portal deployment form
│   ├── check-storage-names.py     ← Storage-name availability check
│   └── check-release-approval.py  ← Stable-release approval check (release workflow)
├── function-app/
│   ├── VERSION               ← Semantic version (a change on main starts a release)
│   ├── shared/               ← Core Python modules
│   ├── BlobLogProcessor/     ← Timer: polls storage, forwards logs to S247
│   ├── DiagSettingsManager/  ← Timer: 6h resource scan + config
│   ├── Dashboard/            ← Web dashboard (single-page HTML)
│   ├── tests/                ← unit tests (pytest)
│   └── ...                   ← 20 more functions (23 functions total)
├── docs/
│   ├── architecture-document.md
│   ├── developer-guide.md
│   ├── troubleshooting-guide.md
│   ├── entra-id-logs.md           ← Tenant (Entra ID) log collection setup
│   ├── release-validation.md      ← Stable release validation
│   └── security-overview.md       ← Customer-facing security brief
└── .github/workflows/
    ├── release-function-app.yml   ← Release workflow: VERSION change on main, or manual dispatch
    └── validate-function-app.yml  ← Tests and checks on pull requests and before each release
```

## Auto-Updates

The Function App updates from GitHub Releases. **Automatic installs are off by default:** the
nightly check (3 AM UTC) only records whether a newer release exists, and an admin installs it
with **Update Collector** in Site24x7 (Overview > Collector Details > Version). To let the collector install
updates on its own, set `AUTO_UPDATE_ENABLED=true`.

### Basic setup

1. The template sets `UPDATE_CHECK_URL` to `site24x7/azure-log-collector` and `AUTO_UPDATE_ENABLED` to `false`
2. A release is published by the release workflow (on a `VERSION` change in `main`, or by manual dispatch; see `docs/release-validation.md` for stable releases)
3. Site24x7 shows that an update is available; an admin installs it, or the nightly run does when `AUTO_UPDATE_ENABLED=true`

### Safety controls (app settings)

| Setting | Default | Purpose |
|---|---|---|
| `AUTO_UPDATE_ENABLED` | `false` | `true` lets the nightly run install updates on its own. Off: it only checks, and admins install from Site24x7. |
| `UPDATE_CHANNEL` | `stable` | `stable` refuses any alpha/beta/rc; `prerelease` accepts them. Use `prerelease` in test environments. |
| `PINNED_VERSION` | *(unset)* | A pin freezes the collector at that version and never downgrades (`pinned_older` if the pin is older than installed). A newer pin installs only if it matches the fetched release; older releases are not fetched. |
| `SKIP_AUTO_UPDATE` | `false` | `true` applies no update at all, automatic or manual — emergency switch, no redeploy needed. |
| `MIN_RELEASE_AGE_MINUTES` | `60` | Refuses releases younger than N minutes, a grace window to stop a bad release before it is installed. |

### Separating alpha/beta from customer builds

Check GitHub's "Set as a pre-release" box when creating alpha/beta tags. With defaults:

- Customers (`UPDATE_CHANNEL=stable`) skip pre-releases automatically — they only see stable `/releases/latest`.
- Your test environment (`UPDATE_CHANNEL=prerelease`) picks up the newest release of any kind.

### Rollback

1. Set `SKIP_AUTO_UPDATE=true` on collectors that have not updated yet (a release is installed
   only after it is 60 minutes old).
2. Release the known-good content as a new, higher version. Published releases are never
   replaced or deleted.
3. A collector that cannot start after a bad update cannot update itself. Install the
   previous version's package again (Flex Consumption keeps no earlier packages):

   ```bash
   az functionapp deploy -g <resource-group> -n <function-app> --type zip \
     --src-url https://github.com/site24x7/azure-log-collector/releases/download/v<previous-version>/released-package.zip
   ```

   Azure CLI 2.79 may then print a JSON parsing error although the install
   succeeded; check `/api/health` or the app's deployment status.

Every AutoUpdater run writes an audit event (`auto_update_run`) visible via `/api/debug`; the new version records `confirmed_at` in `update_state` (`/api/status`) on its first run.

## Security

The collector runs inside your Azure tenant: its managed identity for ARM, storage account keys for
its own storage, and your Site24x7 Device Key. Site24x7 holds a dedicated `site24x7` function key,
valid only on the endpoints it calls, so admins can run the collector's actions from Site24x7.

See **[docs/security-overview.md](docs/security-overview.md)** for a customer-facing security brief covering: trust boundary, RBAC, data path & residency, self-update controls, logging & auditability, uninstall, and answers to common security questions.

## Development

```bash
cd function-app
pip install -r requirements-dev.txt
python3 -m pytest tests/ -q
```

See [docs/developer-guide.md](docs/developer-guide.md) for detailed development setup.

Stable publication requires manual approval with live-validation evidence.
See [Stable release validation](docs/release-validation.md) for fresh-install,
repeat-deployment, upgrade, rollback, ingestion and client-workflow requirements.

The Site24x7 detail page reads current collector status directly. It distinguishes
failures checking the collector from failures sending logs, without periodic
registration writes. See [operational freshness](docs/troubleshooting-guide.md#operational-freshness-and-connectivity).

## License

[MIT](LICENSE) — Copyright (c) 2026 Zoho Corporation Private Limited
