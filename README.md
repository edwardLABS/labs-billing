# LABS Billing

Turns Ready to bill jobs from the LABS Job Log into QuickBooks Online invoices. One invoice is for
one customer, one QuickBooks company (labs or labs-sg) and one office. Nothing goes to QuickBooks
until someone who did not build or change the invoice approves it. Billing then reads the
invoice back from QuickBooks and checks every line and the total. Only a match writes the invoice #
back to the job log, which marks the job Billed.

This copy is set up for **desktop testing**: built-in sample jobs, sample customers and a pretend
QuickBooks. Nothing is sent to the real job log, the connector or QuickBooks.

## Run it (desktop test)

1. Python 3.9 or newer must be installed. It is already installed if the job log runs on this PC.
2. Windows: double-click `start-windows.bat`. Mac: right-click `start-mac.command` > Open.
3. A browser tab opens at http://localhost:3200. Keep the black window open while you use it.

It uses port 3200, so it can run alongside the connector (3000) and the job log (3100).
To start over, close the black window and delete the `data` folder.

## A test run, start to finish

Use the yellow **Test mode** bar at the top right to switch name and role.

1. **Accounting, name Ann.** On Ready to bill, tick H26A012 and H26A019 for Acme Marine. The total
   is $2,772.00, the worked example in the design. Click **Build invoice**, check the lines, then click
   **Submit for approval**.
2. Try **Approve**. As Accounting you can't: approving takes the Accounting Manager role.
3. **Change the role to Accounting Manager** (or "Accounting + Acct Manager": someone with both roles may
   approve an invoice they built). Open Invoices, where the invoice waits for approval. Click **Approve and send to
   QuickBooks**. It turns **Confirmed** once QuickBooks' total matches.
4. **Price a job.** Delta Oil (H26A021) says *Needs price*. Click **Price**, enter qty 4, rate 85, pick
   Lab testing and give a reason.
5. **Try the safeguards** as Admin, from Admin > Test tools:
   - *Next invoice: QuickBooks adds tax*, then send an invoice. It becomes **Total mismatch**, and the jobs stay Ready to bill.
   - *Next send: no answer (timeout)*, then send one. It becomes **Send failed**. **Try again** finds the
     invoice in QuickBooks instead of making a second one.
   - *Change it in QuickBooks*, or *Make a job invoice by hand in QuickBooks*, then
     QuickBooks check > **Run the check now**. Both differences are listed for Accounting.
   - *Change a cost on H26A012 in the job log* after submitting an invoice for that job. Approval is
     refused and the invoice goes back to Draft with the new amounts.

## How amounts are worked out

- A job has one or more **billing lines**. Each is a QuickBooks product/service (read live from
  QuickBooks) with a description, qty and rate. The job scope does not decide the product: whoever prices
  the job sees the scope and picks the matching products and services. A customer's price template for a
  scope can hold several lines, which fill in as a starting point (an office default is used when the
  customer has none). Changing them, or pricing with no template, needs a reason. Roles: **Accounting**
  prices jobs and builds and submits invoices; **Accounting Manager** approves, sends back and voids them
  (a person can have both, and then may approve their own); **Admin** can do everything; **Managers** see
  their office's queue and can change a job's company.
- If a job has several customers, the price template of the first customer is used.
- The service and each additional cost are split by share %. A cost that the job log assigns to one
  customer goes 100% to that customer. Each line is rounded to the cent, and any leftover cent goes to the first
  customer, so the invoices add up exactly to the job total.
- **Invoice date:** the day the invoice is approved, in Pacific time (setting `TIME_ZONE`). Accounting can
  pick another date on the draft (up to a year back or a month ahead). QuickBooks sets the due date from
  the customer's terms. The read-back checks the date too.
- Each line goes to QuickBooks as a final amount (qty 1) with a tax code. The only maths QuickBooks does
  is sales tax on taxed offices' invoices (see Tax below). The office is the invoice's QuickBooks **Location**.

## Keeping QuickBooks and billing in step

- **Read-back on every send:** the customer, the Location, each line and the total are checked.
- **No duplicates:** each send carries the invoice's billing reference as Intuit's `requestid`, and the
  reference is written in the invoice's private note.
- **Change notices:** `/qbo/webhook` receives Intuit's notifications and re-checks the invoice.
- **Nightly check** (10:00 UTC by default): compares the last 90 days of invoices and lists job invoices
  made by hand in QuickBooks. You can also run it from the QuickBooks check page.
- **Invoice numbers:** billing gives each invoice its number when it is approved. labs invoices get
  `INV-` + office letter + `-AA001`, one run per office: INV-W-AA001 (Wilmington), INV-H-AA001, INV-R-AA001.
  labs-sg has one run for the whole company: INV-SG-AA001. AA999 is followed by AB001, and numbers never
  restart or get reused, even when an invoice is voided. The read-back must show exactly that number, and
  only then is it written to the job log. Both QuickBooks companies need **Custom transaction numbers**
  turned on. Admin > Invoice numbers shows each run's next number and lets an admin move it forward (never
  back). The setting `INVOICE_FORMATS` holds the starts (`labs=INV-{office}-;labs-sg=INV-SG-`); writing
  `INV-SG-{office}-` would give labs-sg one run per office too. With `INVOICE_NUMBERS=quickbooks`, QuickBooks
  numbers invoices itself instead.
- **Extra charges after invoicing** (e.g. a test added to the COA later): open the confirmed invoice and
  click **Add charge (supplemental invoice)**. Pick the job, say what the charge is for, pick the QuickBooks
  product/service and enter the amount. This starts a new invoice with its own number for the same
  customer, company and office; more charges can be added while it is a draft. It goes through the same
  approval and QuickBooks check. The original invoice is never changed. The job log keeps the main invoice #
  and records the supplemental one alongside it; voiding the supplemental invoice removes only that number.
- **Same QuickBooks company as the connector:** billing uses the connector's customer IDs, so both must be on
  the same QuickBooks company (realm ID) for each company key. Billing checks this when an admin connects it
  (a different company is refused) and again before every send (the invoice is held as Send failed and the
  Admin page says what is wrong). It needs the connector's `GET /api/register/companies` (Billing role).
- **Location:** labs invoices use the office's QuickBooks Location (set on the Admin page; Wilmington's is called "LA"). In labs-sg the
  Locations are the countries where jobs are done (China, Singapore, USA...), so Accounting picks the country on
  each draft from that QuickBooks file's own Locations; it must be picked before approving. A supplemental
  invoice keeps its original's country. The read-back checks the Location either way. Setting
  `COUNTRY_LOCATION_COMPANIES` (default `labs-sg`).
- **Costs without their own item:** QuickBooks has no Packaging or Mileage items, so those costs go on the
  "Any other cost type" product/service (Admin page); the line still says Packaging or Mileage.
- **Classes:** labs keeps class tracking on, but billing sends no class yet; QuickBooks accepts invoices without one.
- **Currency:** each invoice is in the customer's own currency, read from the connector
  (`files[company].currency`). Almost all are USD; a few labs-sg customers are billed in SGD. A job is priced
  in its customer's currency: office default prices are USD and never fill in for an SGD customer, so SGD
  customers need their own price template in SGD or a price typed by hand. Costs from the job log are billed
  as entered (in SGD for those customers). A job priced in one currency can't go on an invoice for a customer
  billed in another; price it again. QuickBooks sets the exchange rate; labs-sg needs Multicurrency on. The
  read-back checks the currency, and reports keep currencies apart. Test tool: *Acme Marine in labs-sg: switch
  SGD / USD*. Setting `INVOICE_CURRENCY` (default USD) is the usual currency.
- **Tax:** no sales tax on any invoice. Ed corrected on Nov 28 that Texas (Houston) operations are not
  subject to sales tax. labs sends the non-taxable code (default NON) on every line; any tax QuickBooks adds
  is flagged. labs-sg (Singapore, GST exempt) sends no tax code at all. If an office ever becomes taxable, an
  admin ticks it under Admin > QuickBooks: every line, costs included, then gets the taxable code (default
  TAX), QuickBooks works out the tax, and the read-back accepts it. Settings `TAXABLE_OFFICES` (default
  none) and `NO_TAX_COMPANIES` (default `labs-sg`).
- **Staff rule:** to fix a sent invoice, void it in billing (that voids it in QuickBooks too and puts
  its jobs back to Ready to bill) and build a new one.

## Reports

The Reports page covers only the offices you can see. More can be added later.
- **Unbilled work by office:** Ready to bill customer shares not invoiced yet: jobs, priced amount, how
  many still need a price, and the oldest job date.
- **Billed in a month:** invoices confirmed in QuickBooks by invoice date, per office and company, with
  sales tax. Voided invoices are left out.
- **Unpaid invoices by age** (Accounting and Admin): billing's invoices that still have a balance in
  QuickBooks, read live, grouped by days past the due date. Test tool: *Mark it paid in QuickBooks*.

## Hosting (later)

Like the job log, it runs on the connector's App Service plan, in its own `billing` database on the same
PostgreSQL server, behind Microsoft sign-in (app roles Manager, Accounting, AccountingManager, Admin).

**Setup script:** after the connector's `setup-azure.sh` has run and the job log is hosted, upload
`setup-azure.sh` and `labs-billing.zip` to Azure Cloud Shell (Bash) and run `bash setup-azure.sh`. It asks
for the LABS Billing Intuit app's Client ID, Client Secret and webhook Verifier Token (the secrets go
straight into Key Vault and are never shown), makes the `billing` database, the "LABS Billing" Entra app with
its roles, gives billing the connector's and job log's `Billing` role, and deploys to
`labs-billing-<connector suffix>.azurewebsites.net` (today `labs-billing-d8761`). Intuit's webhook path
`/qbo/webhook` is left open to Intuit and checked by its signature. Safe to run again.

| Setting | Value |
|---|---|
| `BL_AUTH_MODE` | `entra` |
| `BL_DATABASE_URL` | the `billing` database (Key Vault reference) |
| `BL_JOBLOG_MODE`, `BL_CONNECTOR_MODE` | `live` |
| `BL_QBO_MODE` | `sandbox` first, `production` once tested |
| `BL_TENANT_ID`, `BL_CLIENT_ID`, `BL_CLIENT_SECRET` | billing's own app registration (secret in Key Vault) |
| `BL_JOBLOG_URL`, `BL_JOBLOG_SCOPE` | the job log's address and `api://<job log app id>/.default` |
| `BL_CONNECTOR_URL`, `BL_CONNECTOR_SCOPE` | the connector's address and `api://<connector app id>/.default` |
| `BL_QBO_CLIENT_ID`, `BL_QBO_CLIENT_SECRET` | the Intuit app's keys (Key Vault) |
| `BL_QBO_REDIRECT_URI` | `https://<billing host>/qbo/callback`, also added in the Intuit app |
| `BL_QBO_WEBHOOK_TOKEN` | the Intuit webhook verifier token (Key Vault) |
| `BL_TOKEN_KEY` | a Fernet key that encrypts the stored QuickBooks sign-in (Key Vault) |
| `BL_COMPANIES` | `labs=LA Bunker Surveyors;labs-sg=LA Singapore Bunker Surveyors` |
| `BL_INVOICE_FORMATS` | `labs=INV-{office}-;labs-sg=INV-SG-` (the default) |

Also needed:
- The job log and the connector each give billing's app registration their **Billing** app role.
  The job log also lists billing's client id in `JL_BILLING_APP_IDS`.
- `users.txt` lists the people who use billing: Edward Chen (Admin), P. Kobayashi (Accounting + Accounting Manager) and
  Monica (Admin), all offices. On start, anyone not yet in billing is added with those offices. Give each
  person the role shown there under Enterprise applications > billing's app > Users and groups.
- App Service sign-in must let `/qbo/webhook` through without sign-in. Intuit's signature protects it.
- An admin connects each QuickBooks company from the Admin page, then picks each office's Location, the
  tax code and the product/service for each cost type. Location tracking must be turned on in QuickBooks.

## Tests

`python -m unittest discover tests` runs the whole flow against the built-in stand-ins.
