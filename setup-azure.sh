#!/usr/bin/env bash
# LABS Billing - Azure setup.
# Run in Azure Cloud Shell (Bash), in the folder holding this file and labs-billing.zip:
#     bash setup-azure.sh
# Run it AFTER the connector's setup-azure.sh and once the job log is hosted.
# Safe to run again: it reuses what already exists and never asks twice for a saved secret.
#
# Uses what the connector's setup made (resource group "labs-qb-connector", its Key Vault, its
# PostgreSQL server and App Service plan) and adds:
#   - a "billing" database on the same PostgreSQL server
#   - Web app labs-billing-<same suffix as the connector>, Microsoft 365 sign-in
#   - Entra app registration "LABS Billing" with roles Manager, Accounting and Admin
#   - billing's own app identity, given the connector's and the job log's "Billing" role
#   - Key Vault secrets for the "LABS Billing" Intuit app (asked for here, never typed in chat)
# Starts in Intuit SANDBOX mode. Production comes later (BL_QBO_MODE=production + Production keys).
set -euo pipefail

SUBSCRIPTION="LABS Production"
RG="labs-qb-connector"
STATE_FILE="$HOME/labs-setup.env"           # shared with the connector's setup (SUFFIX)
BL_STATE_FILE="$HOME/labs-billing-setup.env" # billing's own answers (Intuit client id, job log)

say()  { printf '\n\033[1;34m== %s\033[0m\n' "$*"; }
fail() { printf '\n\033[1;31mSTOPPED: %s\033[0m\n' "$*"; exit 1; }
[ -f labs-billing.zip ] || fail "labs-billing.zip is not in this folder. Upload it first."

say "Using subscription: $SUBSCRIPTION"
az account set --subscription "$SUBSCRIPTION" || fail "Subscription '$SUBSCRIPTION' not found."
SUB_ID=$(az account show --query id -o tsv)
TENANT_ID=$(az account show --query tenantId -o tsv)
ME_ID=$(az ad signed-in-user show --query id -o tsv)

# The connector's names (same random suffix), so billing sits next to it.
# shellcheck source=/dev/null
if [ -f "$STATE_FILE" ]; then source "$STATE_FILE"; fi
if [ -z "${SUFFIX:-}" ]; then
  EXISTING=$(az keyvault list -g "$RG" --query "[?starts_with(name,'labs-qb-kv-')].name | [0]" -o tsv 2>/dev/null || true)
  SUFFIX=${EXISTING#labs-qb-kv-}
  [ -n "$SUFFIX" ] || fail "The connector's Azure setup hasn't been run yet. Run it first."
  echo "SUFFIX=$SUFFIX" > "$STATE_FILE"
fi
# shellcheck source=/dev/null
if [ -f "$BL_STATE_FILE" ]; then source "$BL_STATE_FILE"; fi
KV="labs-qb-kv-$SUFFIX"; PLAN="labs-qb-plan"
# The connector's PostgreSQL server (today labs-qb-pg-d8761): found by name rather than assumed.
PG=$(az postgres flexible-server list -g "$RG" --query "[?starts_with(name,'labs-qb-pg-') || starts_with(name,'labs-qb-db-')].name | [0]" -o tsv)
[ -n "$PG" ] || fail "The connector's PostgreSQL server wasn't found in $RG."
CONNECTOR_URL="https://labs-qb-$SUFFIX.azurewebsites.net"
APP="labs-billing-$SUFFIX"
APP_URL="https://$APP.azurewebsites.net"
LOCATION=$(az group show -n "$RG" --query location -o tsv)
remember() { grep -v "^$1=" "$BL_STATE_FILE" 2>/dev/null > "$BL_STATE_FILE.new" || true
             echo "$1=\"$2\"" >> "$BL_STATE_FILE.new"; mv "$BL_STATE_FILE.new" "$BL_STATE_FILE"; }

az keyvault show -n "$KV" -g "$RG" -o none 2>/dev/null || fail "Key Vault $KV not found. Run the connector's setup first."
KV_ID=$(az keyvault show -n "$KV" -g "$RG" --query id -o tsv)
az role assignment create --assignee-object-id "$ME_ID" --assignee-principal-type User \
  --role "Key Vault Secrets Officer" --scope "$KV_ID" -o none

put_secret() {  # name value  (retries while a new permission spreads, up to ~3 minutes)
  for _ in $(seq 1 18); do
    az keyvault secret set --vault-name "$KV" -n "$1" --value "$2" -o none 2>/dev/null && return 0
    sleep 10
  done
  fail "Could not save secret $1 to Key Vault."
}
has_secret() { az keyvault secret show --vault-name "$KV" -n "$1" -o none 2>/dev/null; }
ask_secret() {  # name prompt
  if has_secret "$1"; then echo "Already saved; keeping it."; return; fi
  read -rsp "$2 and press Enter (nothing will show): " VALUE; echo
  [ -n "$VALUE" ] || fail "Nothing entered."
  put_secret "$1" "$VALUE"; unset VALUE
}

say "LABS Billing Intuit app"
if [ -z "${BL_INTUIT_CLIENT_ID:-}" ]; then
  read -rp "Paste the LABS Billing Intuit app's Client ID (Development tab, not secret) and press Enter: " BL_INTUIT_CLIENT_ID
  [ -n "$BL_INTUIT_CLIENT_ID" ] || fail "No Client ID entered."
  remember BL_INTUIT_CLIENT_ID "$BL_INTUIT_CLIENT_ID"
fi
echo "Client ID: $BL_INTUIT_CLIENT_ID"
ask_secret billing-qbo-client-secret "Paste the LABS Billing Intuit app's Client Secret (Development tab)"
ask_secret billing-qbo-webhook-token "Paste the LABS Billing Intuit app's webhook Verifier Token (Webhooks page)"
if ! has_secret billing-token-key; then
  put_secret billing-token-key "$(openssl rand -base64 32 | tr '+/' '-_')"
fi

say "Database 'billing' on $PG"
az postgres flexible-server db show -g "$RG" --server-name "$PG" --name billing -o none 2>/dev/null \
  || az postgres flexible-server db create -g "$RG" --server-name "$PG" --name billing -o none
if ! has_secret billing-database-url; then
  # Same server and login as the connector's database, different database name.
  CONN=$(az keyvault secret show --vault-name "$KV" -n database-url --query value -o tsv) \
    || fail "The connector's database-url secret is missing."
  put_secret billing-database-url "$(printf '%s' "$CONN" | sed -E 's#/[^/?]+\?#/billing?#')"
  unset CONN
fi

say "The job log (billing reads Ready to bill jobs from it)"
if [ -z "${JOBLOG_APP_ID:-}" ]; then
  JOBLOG_APP_ID=$(az ad app list --display-name "LABS Job Log" --query "[0].appId" -o tsv)
  [ -n "$JOBLOG_APP_ID" ] || read -rp "The job log's app (client) ID in Entra (blank = it isn't hosted yet): " JOBLOG_APP_ID
  [ -n "$JOBLOG_APP_ID" ] || fail "Host the job log first, then run this again."
  remember JOBLOG_APP_ID "$JOBLOG_APP_ID"
fi
if [ -z "${JOBLOG_URL:-}" ]; then
  GUESS="https://labs-joblog-$SUFFIX.azurewebsites.net"
  read -rp "The job log's address [$GUESS]: " JOBLOG_URL
  JOBLOG_URL=${JOBLOG_URL:-$GUESS}
  remember JOBLOG_URL "$JOBLOG_URL"
fi
CONNECTOR_APP_ID=$(az ad app list --display-name "LABS QuickBooks Connector" --query "[0].appId" -o tsv)
[ -n "$CONNECTOR_APP_ID" ] || fail "The connector's app registration wasn't found."

say "Microsoft 365 sign-in: app registration 'LABS Billing'"
APP_ID=$(az ad app list --display-name "LABS Billing" --query "[0].appId" -o tsv)
if [ -z "$APP_ID" ]; then
  ROLES_FILE=$(mktemp)
  cat > "$ROLES_FILE" <<JSON
[{"allowedMemberTypes":["User"],"displayName":"Manager","value":"Manager","isEnabled":true,
  "description":"See their office's Ready to bill jobs and change a job's QuickBooks company","id":"$(cat /proc/sys/kernel/random/uuid)"},
 {"allowedMemberTypes":["User"],"displayName":"Accounting","value":"Accounting","isEnabled":true,
  "description":"Price jobs, build and submit invoices","id":"$(cat /proc/sys/kernel/random/uuid)"},
 {"allowedMemberTypes":["User"],"displayName":"Accounting Manager","value":"AccountingManager","isEnabled":true,
  "description":"Approve, send back and void invoices","id":"$(cat /proc/sys/kernel/random/uuid)"},
 {"allowedMemberTypes":["User"],"displayName":"Admin","value":"Admin","isEnabled":true,
  "description":"Everything, plus QuickBooks setup and people","id":"$(cat /proc/sys/kernel/random/uuid)"}]
JSON
  APP_ID=$(az ad app create --display-name "LABS Billing" --sign-in-audience AzureADMyOrg \
    --web-redirect-uris "$APP_URL/.auth/login/aad/callback" --enable-id-token-issuance true \
    --app-roles "@$ROLES_FILE" --query appId -o tsv)
  rm -f "$ROLES_FILE"
  az ad app update --id "$APP_ID" --identifier-uris "api://$APP_ID"
fi
if [ -z "$(az ad app show --id "$APP_ID" --query "appRoles[?value=='AccountingManager'].id | [0]" -o tsv)" ]; then
  ROLES_FILE=$(mktemp)
  az ad app show --id "$APP_ID" --query appRoles -o json | python3 -c "
import json, sys, uuid
roles = json.load(sys.stdin)
roles.append({'allowedMemberTypes': ['User'], 'displayName': 'Accounting Manager', 'value': 'AccountingManager',
              'isEnabled': True, 'id': str(uuid.uuid4()), 'description': 'Approve, send back and void invoices'})
print(json.dumps(roles))" > "$ROLES_FILE"
  az ad app update --id "$APP_ID" --app-roles "@$ROLES_FILE"
  rm -f "$ROLES_FILE"
fi
SP_ID=$(az ad sp show --id "$APP_ID" --query id -o tsv 2>/dev/null || az ad sp create --id "$APP_ID" --query id -o tsv)
if ! has_secret billing-entra-client-secret; then
  put_secret billing-entra-client-secret "$(az ad app credential reset --id "$APP_ID" --append \
    --display-name billing-app --years 2 --query password -o tsv)"
fi

grant_role() {  # principal-object-id  resource-app-id  role-value
  local RES_SP ROLE_ID ALREADY
  RES_SP=$(az ad sp show --id "$2" --query id -o tsv)
  ROLE_ID=$(az ad sp show --id "$2" --query "appRoles[?value=='$3'].id | [0]" -o tsv)
  [ -n "$ROLE_ID" ] || fail "App $2 has no '$3' role yet."
  ALREADY=$(az rest --method GET --uri "https://graph.microsoft.com/v1.0/servicePrincipals/$RES_SP/appRoleAssignedTo" \
    --query "value[?principalId=='$1' && appRoleId=='$ROLE_ID'] | length(@)" -o tsv)
  if [ "$ALREADY" = "0" ]; then
    az rest --method POST --uri "https://graph.microsoft.com/v1.0/servicePrincipals/$RES_SP/appRoleAssignedTo" \
      --headers "Content-Type=application/json" \
      --body "{\"principalId\":\"$1\",\"resourceId\":\"$RES_SP\",\"appRoleId\":\"$ROLE_ID\"}" -o none
  fi
}
app_permission() {  # resource-app-id  role-value: list it under billing's API permissions (Application)
  local ROLE_ID
  ROLE_ID=$(az ad sp show --id "$1" --query "appRoles[?value=='$2'].id | [0]" -o tsv)
  [ -n "$ROLE_ID" ] || fail "App $1 has no '$2' role yet."
  if [ -z "$(az ad app show --id "$APP_ID" --query "requiredResourceAccess[?resourceAppId=='$1'].resourceAccess[] | [?id=='$ROLE_ID'] | [0].id" -o tsv)" ]; then
    az ad app permission add --id "$APP_ID" --api "$1" --api-permissions "$ROLE_ID=Role" -o none 2>/dev/null || true
  fi
}
say "Letting billing call the connector and the job log (Application role 'Billing', with admin consent)"
# The permission is listed on billing's app registration, and the role assignment below IS the admin
# consent for it. Billing then asks for tokens for api://<connector app id>/.default (BL_CONNECTOR_SCOPE).
app_permission "$CONNECTOR_APP_ID" Billing
app_permission "$JOBLOG_APP_ID" Billing
grant_role "$SP_ID" "$CONNECTOR_APP_ID" Billing
grant_role "$SP_ID" "$JOBLOG_APP_ID" Billing
echo "Check: Entra admin center > App registrations > LABS Billing > API permissions shows"
echo "  'Billing' for LABS QuickBooks Connector and for the job log, both 'Granted for' your organization."
say "Giving you the Admin role in billing"
grant_role "$ME_ID" "$APP_ID" Admin

say "Web app $APP (on the connector's plan)"
if ! az webapp show -n "$APP" -g "$RG" -o none 2>/dev/null; then
  az webapp create -n "$APP" -g "$RG" -p "$PLAN" --runtime "PYTHON:3.12" \
    --assign-identity "[system]" --https-only true -o none
fi
APP_PRINCIPAL=$(az webapp identity show -n "$APP" -g "$RG" --query principalId -o tsv)
az role assignment create --assignee-object-id "$APP_PRINCIPAL" --assignee-principal-type ServicePrincipal \
  --role "Key Vault Secrets User" --scope "$KV_ID" -o none

ref() { echo "@Microsoft.KeyVault(VaultName=$KV;SecretName=$1)"; }
az webapp config appsettings set -n "$APP" -g "$RG" -o none --settings \
  BL_AUTH_MODE=entra BL_QBO_MODE=sandbox BL_JOBLOG_MODE=live BL_CONNECTOR_MODE=live \
  BL_DATABASE_URL="$(ref billing-database-url)" \
  BL_TENANT_ID="$TENANT_ID" BL_CLIENT_ID="$APP_ID" BL_CLIENT_SECRET="$(ref billing-entra-client-secret)" \
  BL_JOBLOG_URL="$JOBLOG_URL" BL_JOBLOG_SCOPE="api://$JOBLOG_APP_ID/.default" \
  BL_CONNECTOR_URL="$CONNECTOR_URL" BL_CONNECTOR_SCOPE="api://$CONNECTOR_APP_ID/.default" \
  BL_QBO_CLIENT_ID="$BL_INTUIT_CLIENT_ID" BL_QBO_CLIENT_SECRET="$(ref billing-qbo-client-secret)" \
  BL_QBO_REDIRECT_URI="$APP_URL/qbo/callback" BL_QBO_WEBHOOK_TOKEN="$(ref billing-qbo-webhook-token)" \
  BL_TOKEN_KEY="$(ref billing-token-key)" \
  BL_COMPANIES="labs=LA Bunker Surveyors;labs-sg=LA Singapore Bunker Surveyors" \
  MICROSOFT_PROVIDER_AUTHENTICATION_SECRET="$(ref billing-entra-client-secret)" \
  SCM_DO_BUILD_DURING_DEPLOYMENT=true
az webapp config set -n "$APP" -g "$RG" -o none --always-on true --min-tls-version 1.2 --ftps-state Disabled \
  --startup-file "gunicorn --bind=0.0.0.0:8000 --workers 1 --threads 8 --timeout 120 app:app"

say "Requiring Microsoft 365 sign-in (except Intuit's webhook, which billing checks by signature)"
AUTH_FILE=$(mktemp)
cat > "$AUTH_FILE" <<JSON
{"properties":{
  "platform":{"enabled":true},
  "globalValidation":{"requireAuthentication":true,"unauthenticatedClientAction":"RedirectToLoginPage",
                      "redirectToProvider":"azureactivedirectory","excludedPaths":["/qbo/webhook"]},
  "httpSettings":{"requireHttps":true},
  "login":{"tokenStore":{"enabled":true}},
  "identityProviders":{"azureActiveDirectory":{"enabled":true,
    "registration":{"openIdIssuer":"https://login.microsoftonline.com/$TENANT_ID/v2.0","clientId":"$APP_ID",
                    "clientSecretSettingName":"MICROSOFT_PROVIDER_AUTHENTICATION_SECRET"},
    "validation":{"allowedAudiences":["api://$APP_ID"]}}}}}
JSON
az rest --method PUT -o none --body "@$AUTH_FILE" \
  --uri "https://management.azure.com/subscriptions/$SUB_ID/resourceGroups/$RG/providers/Microsoft.Web/sites/$APP/config/authsettingsV2?api-version=2023-12-01"
rm -f "$AUTH_FILE"

say "Uploading billing"
BUILD=$(mktemp -d)
unzip -q labs-billing.zip -d "$BUILD"
SRC="$BUILD/labs-billing"; [ -d "$SRC" ] || SRC="$BUILD"
(cd "$SRC" && rm -rf tests data settings.txt setup-azure.sh ./*.bat ./*.command && zip -qr "$BUILD/app.zip" .)
az webapp deploy -n "$APP" -g "$RG" --src-path "$BUILD/app.zip" --type zip -o none
rm -rf "$BUILD"

say "Checking it answers (can take a couple of minutes to start)"
CODE=000
for _ in $(seq 1 30); do
  CODE=$(curl -s -o /dev/null -w '%{http_code}' "$APP_URL/") || CODE=000
  [ "$CODE" = "302" ] || [ "$CODE" = "401" ] && break
  sleep 10
done

cat <<DONE

==========================================================================
 Done. Billing is at:   $APP_URL
 (The site answered with code $CODE; 302 means it is asking for sign-in, as it should.)

 Next:
 1. Intuit developer portal > LABS Billing > Keys & credentials > Development:
    Redirect URI   $APP_URL/qbo/callback
 2. Intuit developer portal > LABS Billing > Webhooks (Development):
    Endpoint URL   $APP_URL/qbo/webhook   entity Invoice (Create, Update, Delete, Void)
 3. Job log settings: JL_BILLING_APP_IDS = $APP_ID
 4. Open $APP_URL , sign in, and on Admin > QuickBooks Connect both sandbox companies.
    They must be the SAME ones the connector uses (today labs = realm 9341458300832722,
    labs-sg = realm 9341458300845444); billing checks with the connector and refuses any other.
    Then set Locations, tax codes and cost items.
 5. Give people their roles (see users.txt): Microsoft Entra admin center >
    Enterprise applications > LABS Billing > Users and groups > Add. Someone who both
    prepares and approves gets two entries: Accounting and Accounting Manager.
==========================================================================
DONE
