# County Lead Pipeline

A free-to-run, serverless pipeline that pulls fresh US county probate / tax-lien records, cleans them with Gemini, and appends only new leads to a Google Sheet. It runs every night from GitHub Actions, so your laptop in South Africa can be asleep.

```mermaid
flowchart LR
    A[County portal] -->|Playwright, US runner| B[scraper.py]
    B -->|rows filed in last 48h| C[parser.py]
    C -->|Gemini Flash, structured JSON| D[sheets.py]
    D -->|dedupe by Case_Number| E[(Google Sheet)]
    E -->|Gumroad member link| F[US investors]
    F -->|USD subscription| G[Wise / PayPal to SA bank]
```

## What is in the box

| File | Job |
| --- | --- |
| `scraper.py` | Opens the county listing page, keeps records filed in the last 48 hours, reads each detail page. |
| `parser.py` | Sends page text to Gemini Flash and gets back clean JSON. |
| `sheets.py` | Writes new leads to Google Sheets, skipping case numbers already there. |
| `main.py` | Runs the three steps in order, with logging and a clear failure exit. |
| `.github/workflows/daily_run.yml` | Nightly cron at 04:00 UTC (06:00 SAST) plus a manual "Run workflow" button. |
| `.env.example` | Every setting you can tune, with safe defaults. |

**Sheet columns:** `Filing_Date`, `Case_Number`, `Owner_Name`, `Property_Address`, `Est_Debt_Value`, `Source_URL`, `Scraped_At`.

## 1. Fill in the placeholder first

The default is **Brevard County, FL probate (BECA)**, verified live at `https://vmatrix1.brevardclerk.us/beca/CaseType_Search.cfm` with `PORTAL_MODE=beca_case_type`. To target another county, update `PORTAL_URL` (in `.env` locally and as the `PORTAL_URL` repository variable in GitHub) and teach the scraper how that page is built:

| Setting | What it means | Typical starting value |
| --- | --- | --- |
| `RECORD_ROW_SELECTOR` | CSS selector for one record on the list page | `tr` |
| `CASE_NUMBER_SELECTOR` | Selector for the case number inside a row | `td:nth-child(1)` |
| `DATE_SELECTOR` | Selector for the filing date inside a row | `td:nth-child(2)` |
| `DETAIL_LINK_SELECTOR` | Selector for the link to the full record | `a` |

CSS selectors are just short addresses for parts of a web page. Open the portal in your browser, right-click a record row, choose **Inspect**, and copy the element's class or tag. Change one selector at a time and run `python main.py` to test. If the county prints dates in an unusual format, add that format to `DATE_FORMATS` in `scraper.py`.

## 2. Free credentials

**Gemini API (free tier)**
1. Go to [Google AI Studio](https://aistudio.google.com/app/apikey) and create an API key.
2. Save it as the GitHub secret `GEMINI_KEY`.
3. Leave `GEMINI_MODEL` at `gemini-3.5-flash-lite` (verified working on the free tier). If Google renames the flash model, set the `GEMINI_MODEL` variable to the new name. No code change needed.

**Google Cloud service account (free tier)**
1. In Google Cloud, enable the **Google Sheets API** and **Google Drive API** for a project.
2. Create a **Service account**, then create and download its JSON key.
3. Create the Google Sheet, copy its ID from the URL, and save it as the GitHub secret `SHEET_ID`.
4. Share the sheet with the service account's email address (the one ending in `.iam.gserviceaccount.com`) and give it **Editor** access. Skipping this step is the usual cause of "Permission denied".
5. Paste the whole JSON key as one line into the GitHub secret `GCP_KEY`. For local runs, set `GCP_KEY=@C:/path/to/service-account.json` (or point `GOOGLE_APPLICATION_CREDENTIALS` at the file).

**Secrets and variables in GitHub:** Settings → Secrets and variables → Actions. The three secrets are `GEMINI_KEY`, `GCP_KEY`, `SHEET_ID`. Everything else goes under **Variables**.

## 3. Run it

**On GitHub:** push the repo, then click **Actions → Daily county lead pipeline → Run workflow**. Check the log for `Pipeline done: N new leads written`.

**Locally:**
```powershell
pip install -r requirements.txt
playwright install chromium
copy .env.example .env
# fill in the .env values, then load them into the shell
Get-Content .env | ForEach-Object { if ($_ -match '^([^=#]+)=(.*)$') { [Environment]::SetEnvironmentVariable($Matches[1], $Matches[2]) } }
python main.py
```

The workflow installs Chromium with `--with-deps`; do the same in GitHub, not on your own machine, unless you enjoy installing system libraries.

## 4. Cost

Zero dollars inside the free tiers: GitHub Actions public repos, Google Sheets, and Gemini's free quota. The scraper sleeps 200 ms between detail pages (`REQUEST_DELAY_MS`) and sends at most `MAX_RECORDS` rows per run. Keep those modest and be polite to the county server.

This uses Google's `google-generativeai` SDK as requested. It is the older client but still works for Flash models. If you move to Google's newer SDK, only `parser.py` needs editing.

## 5. Turning it into USD income

**Gate the sheet with Gumroad**
1. Publish the product in Gumroad as a **subscription** (e.g. $99 / $149 / $299 per month: starter, county pack, all-counties).
2. Set the delivery content to a private link or page that explains how to request access.
3. Give each paying subscriber access to a **view-only** copy of the sheet, or a separate sheet per tier. Keep your master sheet private and hand out a filtered view so nobody can edit or delete rows.
4. Put the Gumroad checkout link in your outreach email and on a simple landing page.

**Get paid into a South African bank**
1. Create a Wise or PayPal Business account in your own name and add it as Gumroad's payout method. Gumroad pays in USD on its schedule.
2. With Wise, hold USD and convert to ZAR when the rate suits you, then withdraw to your SA bank account. With PayPal, withdraw USD to your linked bank or use PayPal's conversion to ZAR.
3. Compare the two: Wise usually wins on exchange rate, PayPal wins on familiarity. Check current fees before committing, and keep records for SARS. A tax professional is worth one coffee and a short conversation.

**Pricing tip:** sell the *freshness*, not the raw data. "Filed in the last 48 hours" is the part county PDFs do not give a wholesaler for free.

## 6. Cold outreach email template

> **Subject:** Fresh {{County}} probate leads, filed in the last 48 hours
>
> Hi {{First name}},
>
> I pull new probate and tax-lien filings from {{County}} every morning and send the clean ones to a small group of wholesalers.
>
> Each lead has the filing date, case number, owner name, property address and an estimated debt value, with a link back to the county record. Nothing is recycled from old lists: if it was filed yesterday, it is in today's sheet.
>
> I have room for a few more subscribers at ${{price}}/month. Reply "send me a sample" and I'll share five recent {{County}} leads so you can judge the quality yourself.
>
> Regards,
> {{Your name}}

Keep it short, name one county, and never paste dozens of leads into the email. A sample of five is plenty. Only email people who opted in or where cold email is lawful, and honour opt-outs immediately.

## Good practice

Use only public records, respect the county site's `robots.txt` and terms, and don't hammer the server. This code is a tool for organising public data, not a bypass for logins or paywalls. If a county blocks automated access, pick a county with an open portal instead of working around the block.
