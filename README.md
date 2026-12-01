# Somos Group Executive Dashboard

> **Performance platform design:** the design package for the Somos Performance
> review-management platform (PRD, data model, runnable Postgres schema, AI
> architecture, roadmap) lives in [`performance-platform/`](performance-platform/README.md).

Local Streamlit app that turns Vantagepoint exports into weekly / monthly /
quarterly / fiscal-year ("measuring period") reporting, backed by a DuckDB
warehouse so charts don't re-parse raw exports on every run.

## How it fits together

```
data/raw/         <- points at your OneDrive-synced SharePoint folder (config.py)
data/processed/   <- tidy, one-table-per-source CSVs (etl output, regenerated each run)
reference/         employee_targets.csv = hand-maintained, not a Vantagepoint export (see below)
etl/               parse_*.py  = one parser per Vantagepoint export
                   build_warehouse.py = combines tidy tables into data/processed/warehouse.duckdb
dashboard/app.py   Streamlit entrypoint
dashboard/report_pages/   weekly.py, collections_priority.py, monthly.py, quarterly.py, measuring_period.py
dashboard/ar_priority.py   collections scoring + Excel call list (also tools/ar_collections.py, command line)
dashboard/charts/  reusable Plotly chart components
config.py          paths, entity list, fiscal year, targets -- edit this, not the code
```

## Measuring period hours & profitability

The measuring period is the fiscal year, **Oct 1 - Sep 30**. The Measuring
Period page scores every hours-required timekeeper against the firm's
**Promotion and Bonus Policy** (last updated 1/15/2023). All the numbers
live in `config.py`.

**Hour categories.** Every labor-detail entry is classified by
`config.classify_time()` using its project name and labor code. The
policy's old file numbers no longer apply since the billing system
changed.

| Category | Recognized by | Counts toward |
|---|---|---|
| Client | billable status | everything |
| Firm's Own Account | "Firm's Own Account" / "FOA" | everything |
| Pro bono | "pro bono" (not "non-legal pro bono") | Hours Expectation in full; bonus only after the threshold is met |
| Creditable non-billable | recruiting, PGL/team work, CLE, client/business development, internal education/training, career development/mentoring, non-legal pro bono/bar activities, diversity & inclusion, innovation | capped at **75 hrs** (cap prorated) |
| Other non-billable | meetings, billing & collections, administration, public/alumni, anything unrecognized | Total Activity only |
| PTO / sick / holiday | PTO, paid time off, sick, holiday, vacation, ... | **never counts** |

The keywords are in `config.TIME_CATEGORY_KEYWORDS`. Once you see the new
system's project numbers, pin any project to a category in
`config.TIME_CATEGORY_OVERRIDES`; overrides always win. The page's **How
non-billable time was classified** panel lists every non-client project with
its category and hours, so you can check it.

**Three tests per person.** Associates are the Attorney role. Planners and
Project Specialists are the Planner role.

| Test | Hours | Associates / Planners |
|---|---|---|
| Hours Expectation (promotion) | client + FOA + pro bono + capped creditable | 1,900 / 1,600 |
| Total Activity | all chargeable + non-chargeable, excluding PTO/sick/holiday | 2,200 / 1,800 |
| Bonus Threshold | client + FOA + capped creditable (no pro bono) | 1,850 / 1,550 |
| Promotion lookback | 2-year average % of Hours Expectation | ≥ 90% |

**Proration.** Every requirement, and the 75-hour cap, is prorated on Mon-Fri
workdays for a mid-period start or end date and for approved leave
(`reference/leave.csv`, weighted by `percent_away`). The formula is
`annual x available workdays / period workdays`. "Expected to date" uses
each person's own available workdays, so time on leave doesn't count against
pace. A closed period shows Met or Not Met. An open one shows On Track, Watch
or Behind.

**On the page:** a status summary and a progress chart, then tabs for Hours
Expectation, Total Activity, Bonus Eligibility and Promotion (2-yr lookback),
each split by role. Below that are a month-by-month chart per person, data
checks, Timekeeper and Practice Group Profitability, and downloads. Use the
"Hours through" date to review any period. For example, 9/30/2024 shows FY24
from the firm's workbook.

### Hours sources (best first, per period)

1. **Vantagepoint labor detail export** (`*Labor*Detail*` / `*Time*Analysis*`):
   one row per time entry. Columns are Employee Name, Employee Number,
   Transaction Date, Project Number, Project Name, Labor Code, Billing Status,
   Hours, Billing Extension, Billed Amount, Cost Extension and Company
   (matched loosely, see `_ALIASES` in `etl/parse_labor_detail.py`). This is
   the only source that separates pro bono, FOA and creditable time, so use it
   going forward. **Not yet verified against a real export.** The first time,
   check the build log's "Hours by policy category" line and the
   classification panel against Vantagepoint.
2. **The firm's Monthly Hours Report by Timekeeper workbook**
   (`*Monthly*Hours*Report*.xlsx`, `etl/parse_monthly_hours_workbook.py`).
   It has one tab per timekeeper, and each person's totals reconcile to the
   workbook's own totals rows. It backfills closed periods, including the
   per-person requirements recorded in it. It has only billable, credited and
   not-credited buckets, so all credited hours are treated as creditable
   (capped). That understates anyone whose credited hours were pro bono, and
   the page says so.
3. **The firm's Billing Hours Analysis workbook** (`*Billing*Hours*Analysis*.xlsx`,
   `etl/parse_billing_hours_analysis.py`). Its "FY20xx — Monthly Billable" tabs
   backfill billable-only history; this is how FY2025 gets loaded for the FY2026
   2-year promotion lookback. These tabs have billable hours only, so pro bono and
   creditable time are missing, Total Activity isn't scored, and roles come from
   the tab's Attorneys / Planners grouping. Months already covered by the Monthly
   Hours Report are skipped. The YTD summary, cost per hour and profitability
   tabs are derived figures and aren't loaded.
4. **All Timekeepers Hours** summary, with the same bucket limitation as (2).

Employee Cost Rate Details and the Matter List feed the profitability views.

### What you maintain by hand (firm policy, not in Vantagepoint)

`reference/employee_targets.csv` has one row per employee:

    employee_number,full_name,labor_type,target_type,start_date,end_date,billable_target,credit_cap,total_target,bonus_threshold
    101,Jonathan Zuniga,Employee,Attorney,,,,,,
    104,New Associate,Employee,Associate,3/2/2026,,,,,
    205,Jade Crawford,Employee,Planner,,9/15/2024,,,,
    210,Reuben Duarte,Employee,,,,1500,0,1600,

- `target_type` is Attorney/Associate, Planner/Project Specialist, or blank
  (no requirement). Legacy LLP/LLC values still work.
- The last four columns override the role defaults for individual terms,
  such as the offer-letter guideline above.
- A starter file is generated on the first build and never overwritten.

`reference/leave.csv` has one row per approved leave:

    full_name,employee_number,leave_start,leave_end,percent_away,leave_type,note
    Lauren Kim,202,1/5/2026,3/27/2026,100,Parental,

`reference/owner_draws.csv` has one row per owner per draw amount. Owners
listed here are costed at their **actual draw instead of their
Vantagepoint cost rate** on the Monthly page, in Measuring Period
profitability (this also replaces labor detail's cost extension, which
Vantagepoint builds from the cost rate) and on the Budget page (it
prefills the owner-draw drivers and charges each owner's draw against
their own contribution):

    full_name,monthly_draw,start_date,end_date,note
    Jane Partner,50000,1/1/2026,,

When a draw changes, end the old row and add a new one with the new start
date. "Jr." / "Sr." / "III" are ignored when matching names.

`reference/name_aliases.csv` (`alias,full_name`) links names spelled differently
across reports, e.g. "Ricky Pozos" and "Ricardo Pozos", or a full legal name
and a short one. Quoted nicknames ('Audrey') and role tags ([Contractor]) are
already ignored when matching.

These files are gitignored because they contain real names and pay. Set
`SOMOS_REFERENCE_DIR` to keep them in the shared SharePoint folder.

### Profitability settings

Timekeeper Profitability shows two views of each person:

- **Contribution:** revenue less direct labor cost.
- **Loaded margin:** direct cost × (1 + `LABOR_BURDEN_RATE`), currently 103.4%
  (fringe 16.4% plus non-labor opex and shared allocations, from the firm's
  draft analysis).

Alongside these it shows cost per billable hour, break-even hours, and the
draft's bands: ≤ $150 / ≤ $250 / higher cost per billable hour, and ≥ 30% /
≥ 10% / lower margin. All of these settings are in `config.py`.

### Sharing with leadership

- **Leadership report (HTML).** The Measuring Period page has a **Download
  leadership report** button. It produces one self-contained file with KPIs,
  the progress chart, the scorecard for all three tests and the promotion
  lookback, plus the method and data notes. It opens offline in any browser.
  Email it, post it to a SharePoint or Teams channel, or print it to PDF. This
  is the simplest option for a period-end review.
- **Scorecard CSV.** Use this for anyone who wants to slice the numbers in
  Excel.
- **A live dashboard.** Leadership can get a link instead of a file in two
  ways:
  - Run this app on an always-on machine or Azure VM that can read the
    SharePoint folder, and put it behind your Microsoft sign-in, for example
    with Azure App Service authentication.
  - Point Power BI at `data/processed/*.csv` (synced to SharePoint) and
    publish it to a leadership workspace with scheduled refresh.
  - Don't use public hosting such as Streamlit Community Cloud. These are
    compensation-relevant figures with employee names.

## Budget (calendar 2027)

The **Budget** page builds next year's budget (`config.BUDGET_YEAR`) with a
hybrid method. The logic is in `dashboard/budget_model.py`.

| Part | How it's budgeted | Prefilled from |
|---|---|---|
| Fee revenue | billable hours x seasonality x rate x realization, per person, for the months they're on staff | timekeeper targets (below), last 12 months of labor detail for rates |
| Salaries + fringe | annual salary / 12 per month on staff, raise from the raise month, + each person's fringe % | Insperity (salary, and actual employer taxes + benefits + workers' comp + fees as a % of gross); else Employee Cost Rate Details and a 16.4% default |
| Overhead and other lines | prior-year actual x (1 + change %), or a fixed amount | the P&L workbook, else monthly Vantagepoint trial balances |
| Budget drivers | amounts you enter: per month, per year or one-time, between a start and end month | GL equity accounts named "draw" / "distribution" |

- **Timekeepers meet their target.** Each timekeeper's billable hours
  are set to their measuring-period Hours Expectation (their own target in
  `employee_targets.csv`, else 1,900 / 1,600), prorated for the budget year
  the same way the Measuring Period page does: start/end dates and approved
  leave in `leave.csv`. The People tab and Excel show budgeted hours, target
  and % of target, and flag anyone budgeted below. The target includes pro
  bono and capped creditable time, so budgeting all of it as billable is
  the optimistic case; lower anyone's hours to plan for that.
- **No double counting.** Prior-year revenue and payroll lines (salaries,
  payroll taxes, benefits...) are marked *People plan* and replaced by the
  people plan. Change any line's treatment on the Overhead tab.
- **Owner draws** are a driver section of their own. They sit below net
  income, so the budget shows net income before draws, the draws, and
  what's left. Put the owner's name in the driver's *Person* column and
  their people-plan salary is set to $0 (the draw is their pay); their
  billable revenue still counts.
- **Saving.** Edits stay in your browser session until you click **Save
  inputs**. That writes `reference/budget_2027/` (assumptions, people,
  overhead choices, drivers). It's gitignored because it holds names and
  pay, and it loads automatically next time.
- **Excel.** *Save & export* downloads a workbook with live formulas
  (Assumptions, People, Revenue/Salary by Person, Overhead, Drivers,
  Budget P&L). Blue cells are inputs; every total recalculates in Excel.

**Insperity.** Save Insperity exports in the raw data folder with
"Insperity", "Payroll Register", "Payroll Journal", "Employee Roster" or
"Compensation" in the name (`etl/parse_insperity.py`). Two kinds are read:
a roster / compensation report (one row per employee: annual salary or pay
rate + pay type/frequency, status, dates) and a payroll register or invoice
detail (one row per employee per pay date: gross wages plus employer taxes,
benefits, 401k match, workers' comp and service fees). Employee-side
deductions and withholdings are ignored. Names are matched to Vantagepoint
with the same name rules as everywhere else (add `name_aliases.csv` rows
for mismatches); Insperity employees with no Vantagepoint record (staff who
don't keep time) are added to the people plan. The build log lists which
column went where -- **not yet verified against a real Insperity export**,
so check that line and the employer-cost % on the Assumptions tab the first
time.

**P&L workbook.** Save it in the raw data folder with "P&L", "PnL",
"Profit Loss" or "Income Statement" in the name (`etl/parse_pl_workbook.py`).
It reads month columns ("Jan 2026", "Jan-26", dates...) or a single
Total/year column, one line item per row ("6100 · Rent" or "Rent"), with
section headers (Income, Cost of Goods Sold, Expenses, Other Income/Expense)
and subtotals skipped. Each tab is read as one entity; tabs named
Consolidated/Combined/Summary are left out by default on the page. **Not
yet verified against the firm's real workbook**: check the Overhead tab's
prior-year lines against the P&L the first time.

## Monthly refresh (bookkeeping team)

1. Export the latest reports from Vantagepoint and save them into the
   SharePoint folder that syncs to your `data/raw/` path (set once in
   `config.py`, or via the `SOMOS_RAW_DIR` environment variable if you'd
   rather not edit the file). Keep the export names roughly as
   Vantagepoint generates them (e.g. `AR_Aging_...csv`) -- the parsers
   pick the newest file matching a pattern, not an exact filename.
2. From the project folder, run:
   ```
   python etl/build_warehouse.py
   ```
   This re-parses every source it finds, rebuilds `data/processed/*.csv`,
   and rebuilds `data/processed/warehouse.duckdb`. It prints the full
   schema (tables, columns, row counts) when it finishes -- check that
   before trusting the dashboard.
3. Start (or refresh) the dashboard:
   ```
   streamlit run dashboard/app.py
   ```

That's it -- one script, then the app. No manual data wrangling.

## Weekly refresh (AR/AP only)

Drop the fresh AR/AP aging and cash receipts exports into the same
`data/raw/` folder and re-run `python etl/build_warehouse.py`. It's the
same command either way; the weekly page just reads whatever's newest.

## Collections priority

Turns the weekly "All AR Report" (.pdf or .xlsx) into a ranked call list:
who to call this week, what to do, and why. Keep loading each week's
report. With two or more weeks loaded, the score also sees money rolling
into 90+ and which clients paid.

**Two ways to run it:**

- **App:** the **Collections** page. It reads every weekly snapshot in the
  warehouse, or you can upload report files straight onto the page.
  **Download call list (Excel)** gives the workbook below.
- **Command line:** no warehouse needed:

      python -m tools.ar_collections "All_AR_Report_10.26.2026.pdf"
      python -m tools.ar_collections last_week.pdf this_week.pdf --receipts Cash_Receipts.csv
      python -m tools.ar_collections ~/OneDrive/AR/            # a folder of weekly reports
      python -m tools.ar_collections                           # the warehouse

  It prints the top of the list and writes
  `AR_Collections_Priority_<date>.xlsx` next to the newest report.

**The workbook:** Summary (KPIs, totals by tier, top 10 calls), Call List
(Call this week + Follow up, with next action and the reasons behind each
score), Client Ranking (every client), Matters (each matter with its
client's rank), Week over Week (matters that crossed 90/120, were paid
down, grew, are new or cleared), and How Scored.

**The score** (0-100 per client; every number is in `config.AR_COLLECTIONS`):

| Part | Max | How |
|---|---|---|
| Dollars | 50 | At-risk $ = buckets × risk weight (Current 0%, 31-60 15%, 61-90 40%, 91-120 75%, Over 120 100%), log scaled; full points at $250K |
| Age | 20 | Oldest bucket holding at least $500: 31-60 = 5 ... Over 120 = 20 |
| Momentum | 15 | vs last week: first money crossed 90 (+10), more rolled into 90+ (+5), aged balance grew with no payment (+5) |
| Silence | 15 | No payment seen for 14+ days (half) or 28+ days (full) |

Tiers: **Call this week** (score ≥ 60, or over-90 ≥ `AR_RED_THRESHOLD`, the
Weekly page's Red), **Follow up** (≥ 30), **Monitor** (anything else past
30 days), **Current** (nothing past 30 days), **Parked** (see below).

**Payments without a receipts export.** Aging only moves money *into* the
31+ buckets, so a drop in a client's 31+ balance (or total balance) between
two weekly snapshots means at least that much was paid, credited or written
off. Payments hidden by new billing in the same week can't be seen this way.
Load a cash receipts export to see them.

**Follow-up log** (`reference/collections_notes.csv`, gitignored, editable
on the Collections page):

    client_name,status,owner,promise_date,promise_amount,next_follow_up,note
    Acme Holdings LLC,Promise to pay,JD,11/6/2026,25000,,wire promised by CFO

- **Promise to pay** or **Payment plan** in good standing halves the
  score, and the client is never above Follow up.
- A promise date that passes with no payment seen adds 15 points. The next
  action becomes a principal call.
- **Disputed** keeps the score, but the action becomes "resolve the
  dispute first".
- **Hold**, **Write-off review** and **Sent to counsel** park the client
  off the call list.

GBNF balances are tracked separately and are not scored.

## What's implemented vs. stubbed

| Source | Status |
|---|---|
| AR aging | Parsed (nested tree reconstruction verified against sample -- reconciles to the export's own TOTALS row) |
| AR detail (client-level) | Parsed (`etl/parse_ar_detail.py`) from Vantagepoint's "All AR Report" -- matter-level with an explicit client field, which the AR aging export above doesn't have. Handles both a real .xlsx export (reliable, real cells) and a .pdf export (values recovered by matching each number's x-position to the header's column positions); .xlsx is preferred when both cover the same date. Reconciles exactly to each source's own Final Totals line. Backs the weekly AR page's Summary/Priority/Client Rollup/Week-over-Week views -- two real snapshots are loaded, so Week over Week is live, not a placeholder. |
| Matter list | Parsed (`etl/parse_matter_list.py`) -- matter code -> matter name -> client -> entity, plus an "Organization Name" field that doubles as a practice-group/department taxonomy. Unblocked "AR by Practice Group" on the Quarterly page (89% of AR matters matched by exact matter code). |
| AR Summary (monthly billed activity) | Parsed (`etl/parse_ar_summary.py`) -- monthly $ by client, Jan-Dec. Distinct from AR balance and from cash receipts: this is billed/invoiced activity. Each row is tagged with its own month, so one file backfills 9-12 real historical snapshots at once (see "Monthly Billings by Entity" on the Quarterly page) instead of waiting for weekly/monthly accumulation. One entity (Somos Law Group LLP) had no client-level breakdown in the sample -- the parser falls back to that entity's own total rather than losing it. |
| WIP / unbilled | Parsed (same verification; also produces a matter-level rollup table) |
| AP aging | Parsed (`etl/parse_ap.py`) from the AP export's own voucher/payment lines -- open balance is netted per invoice since the source has no explicit paid/open flag. Reconciles: 35 open invoices out of 165 total in the sample. |
| GL trial balance | Parsed (`etl/parse_gl.py`) -- flat, one row per account; account type (Asset/Liability/Equity/Revenue/COGS/Expense) derived from the leading digit of the account number. Reconciles exactly to the source's own subtotal rows. Reads *every* file matching the pattern, not just the newest, since Vantagepoint runs trial balances per entity -- both entities loaded (combined books balance to zero, verified by hand). File pattern matches both "Trial Balance" and this firm's saved-favorite name "GL Report". |
| Employee cost rates | Parsed (`etl/parse_employee_cost.py`) -- real cost/pay rate per employee, turning WIP billing value into real cost and margin (Monthly page's Timekeeper Activity and P&L now show both). Checked directly: the "per entity" export is actually one firm-wide roster (identical rates in both files), so this is deduplicated by employee number rather than treated as two real datasets -- treating it as per-entity would have double-counted salaried staff who log time against both entities. 93% of WIP timekeepers matched by name. |
| Matter earnings | Parsed (`etl/parse_matter_earnings.py`) from the NTE Tracking Report -- real matter-level JTD revenue and profit, keyed by the same matter code AR/WIP use. Same "actually firm-wide, not per-entity" pattern as employee cost rates, deduplicated the same way. Reconciles exactly to the source's own Final Totals. Powers a real (if partial) Practice Group Profitability view on the Measuring Period page -- this report only covers matters billed against a not-to-exceed cap (42 of ~315 total matters). That's not a coverage gap: flat-fee and T&E matters are never NTE-capped, so most of the portfolio structurally can't appear here regardless of how much more of this export is loaded -- full-portfolio profitability needs a different bridge per billing type, not more NTE data. Checked whether this could also dollarize the origination credit matrix: only ~6% of origination matters bridge to an NTE-tracked matter, too low to use. |
| Cash receipts | Parsed (supplementary weekly-page feed, not one of the 5 core sources) |
| Cash disbursements | Parsed (`etl/parse_ap.py`) -- the AP export's payment lines ("AP Disb"/"Auto Check" rows with a Check Date) double as the disbursements source; no separate export needed. |
| Origination credits | Parsed (`etl/parse_originations.py`) from the origination credit matrix -- one row per (matter, attorney, credit fraction). Gives real originating-attorney data, but dollarizing it against revenue needs a shared matter key: the matrix's free-text matter names only match AR's matter names ~16% of the time, so the Measuring Period page shows matter-credit totals, not fabricated dollar figures. Fix at the source by having the origination export carry the same matter code (e.g. "LLC25-002") that AR/WIP use. |
| Project earnings & labor | **Stub** -- no sample export provided yet. This is the source needed for real timekeeper cost/utilization/realization; WIP only carries hours and billing value at standard rate, not cost or a billed-vs-worked distinction. |
| AR Aging workbook | Parsed (`etl/parse_ar_aging_workbook.py`) from the hand-built "Somos_AR_Aging_MM.DD.YYYY.xlsx" report (the same one that defined this app's own weekly AR page) -- its "AR Aging Detail" tab already has real Entity/Client/Matter columns, no PDF/string-splitting needed. Feeds the same `ar_aging_detail` table as the raw "All AR Report" export, deduped by date so the two sources never double-count. |
| GBNF (Gone But Not Forgotten) | Parsed (`etl/parse_gbnf.py`) from the "GBNF AR Aged" export -- old collectibles the firm tracks separately. Its own `gbnf_ar_aging` table, deliberately never merged into `ar_aging_detail`, so a GBNF matter's balance never inflates the regular aging book's Over 120/oldest totals or the Monthly page's Total AR. Shown in its own section on the Weekly page. |
| Labor detail (time entries) | Parsed (`etl/parse_labor_detail.py`). **Not yet verified against a real export.** It was built from Vantagepoint's standard labor fields and tested on synthetic data, so check the build log's hours and pro bono totals against Vantagepoint the first time. This is the preferred source for the measuring-period scorecard (pro bono split, monthly pace) and for timekeeper and practice-group profitability. |
| Monthly Hours Report workbook | Parsed (`etl/parse_monthly_hours_workbook.py`) from the firm's hand-built per-timekeeper workbook. It was verified against the FY24 sample: each person's 12 months reconcile to the workbook's own totals row. It backfills closed measuring periods for the scorecard and the 2-year promotion lookback. |
| P&L workbook | Parsed (`etl/parse_pl_workbook.py`) into `pl_actuals`, the Budget page's prior-year baseline. Built for common QuickBooks / hand-built layouts; not yet verified against the firm's file. |
| Insperity payroll | Parsed (`etl/parse_insperity.py`) into `insperity_roster` and `insperity_payroll`: salaries and employer cost for the Budget page. Matches columns by name; not yet verified against a real export. |
| Approved leave | Hand-maintained `reference/leave.csv` (`etl/parse_leave.py`) and used to prorate targets. |
| Timekeeper hours (measuring period) | Parsed (`etl/parse_timekeeper_hours.py`) from the "All Timekeepers Hours" export -- per-employee, per-entity hours (total/billable/credited/PTO/HOL) for the current fiscal year. Powers the Measuring Period page's hours-required-individuals-by-entity tracker: now the *fallback* hours source for the creditable-hours scorecard when no labor detail export is loaded (Credited Hours treated as pro bono, capped at 75). Hours-to-date, not a final figure -- re-upload the same export any time (e.g. month-end close) to refresh with newer actuals; it replaces rather than accumulates, since the period itself doesn't change mid-year. |

`etl/build_warehouse.py` skips any stubbed source with a warning rather
than failing the whole build, so the warehouse always builds from
whatever's currently available.

## Requirements

```
pip install -r requirements.txt
```

## Notes on the export format

Vantagepoint's "detail" exports (AR aging, WIP) are a collapsed tree --
e.g. Matter > Invoice > payment line -- flattened to CSV with no
indentation or level markers. `etl/common.py`'s `reconstruct_hierarchy()`
walks each file once and rebuilds the tree by matching each header row's
stated subtotal against the sum of the leaf rows beneath it. If AP aging
or the earnings export turn out to follow the same pattern (likely, same
report family), the same helper should work with a new leaf predicate and
column mapping rather than a new algorithm.
