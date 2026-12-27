# County Lead Pipeline

A free-to-run, serverless pipeline that checks all **67 Florida counties** for probate filings from the last **7 days (168 hours)**, cleans them with Gemini Flash, and appends only new leads to a Google Sheet. It runs every night from GitHub Actions, so your laptop in South Africa can be asleep.

```mermaid
flowchart LR
    A[67 FL county portals] -->|Playwright, US runner| B[scraper.py]
    B -->|rows filed in last 168h| C[parser.py]
    C -->|Gemini Flash, structured JSON| D[sheets.py]
    D -->|dedupe by County + Case_Number| E[(Google Sheet)]
    E -->|Ko-fi member link| F[US investors]
    F -->|USD subscription| G[PayPal to SA bank]
```

## What is in the box

| File | Job |
| --- | --- |
| `counties.json` | Registry of all 67 Florida counties, with the official clerk search link, adapter type, and commercial-restriction flag. |
| `scraper.py` | Opens each county portal in parallel, keeps records filed in the last `WINDOW_HOURS`, reads each detail page, and isolates failures so one bad portal cannot stop the run. |
| `parser.py` | Sends page text to Gemini Flash (new `google-genai` SDK) and gets back clean JSON. |
| `sheets.py` | Migrates the original sheet to the multi-county schema, writes new leads to `Leads`, skips `(County, Case_Number)` pairs already there, and publishes a per-county health snapshot on `County_Status`. |
| `main.py` | Runs scrape → parse → dedupe → append, with logging. |
| `.github/workflows/daily_run.yml` | Nightly cron at 07:00 UTC (09:00 SAST) plus a manual **Run workflow** button. |
| `.env.example` | Every setting you can tune, with safe defaults. |

**Sheet columns:** `Filing_Date`, `County`, `Case_Number`, `Owner_Name`, `Property_Address`, `Est_Debt_Value`, `Source_URL`, `Scraped_At`.

**County health:** the `County_Status` tab shows `ok`, `no_rows`, `blocked`, `unreachable`, or `error` for each of the 67 counties on every run. Some county portals (notably the 30 CiviTek OCRS sites) refuse connections from non-US IPs; those show up as `unreachable` or `error` and are retried on the GitHub-runner IP each night. Brevard's BECA portal is verified working and currently supplies real rows.

## 1. Choose counties and window

All 67 counties run by default. To narrow a run, set `COUNTIES` or `EXCLUDE_COUNTIES` (comma-separated county names) in `.env` locally or as **Variables** in GitHub → Settings → Secrets and variables → Actions.

| Setting | Default | What it means |
| --- | --- | --- |
| `WINDOW_HOURS` | `168` | How far back to look for filings (168 = 7 days). |
| `COUNTY_WORKERS` | `4` | How many county portals to open at once. |
| `MAX_RECORDS` | `100` | Cap on candidate rows per run. |
| `ALLOW_RESTRICTED_COUNTIES` | `true` | Include counties whose terms restrict commercial reuse; review their terms before selling their data. |
| `COUNTIES` / `EXCLUDE_COUNTIES` | empty | Optional county filters. |

CSS selectors (`RECORD_ROW_SELECTOR`, `CASE_NUMBER_SELECTOR`, `DATE_SELECTOR`, `DETAIL_LINK_SELECTOR`) still let you teach the generic adapter how a custom portal is laid out: open the portal, right-click a record row, choose **Inspect**, and copy the element's class or tag.

## 2. Free credentials

**Gemini API (free tier)**
1. Go to [Google AI Studio](https://aistudio.google.com/app/apikey) and create an API key.
2. Save it as the GitHub secret `GEMINI_KEY`.
3. `GEMINI_MODEL` defaults to `gemini-3.5-flash-lite` (verified on the free tier). Google may rename flash models; change the `GEMINI_MODEL` variable if needed, no code change.

**Google Cloud service account (free tier)**
1. In Google Cloud, enable the **Google Sheets API** and **Google Drive API** for a project.
2. Create a **Service account**, then create and download its JSON key.
3. Create the Google Sheet, copy its ID from the URL, and save it as the GitHub secret `SHEET_ID`.
4. Share the sheet with the service account's email address (ending in `.iam.gserviceaccount.com`) and give it **Editor** access. Skipping this step is the usual cause of "Permission denied".
5. Paste the whole JSON key as one line into the GitHub secret `GCP_KEY`. For local runs, set `GCP_KEY=@C:/path/to/service-account.json` (or point `GOOGLE_APPLICATION_CREDENTIALS` at the file).

**Secrets and variables in GitHub:** Settings → Secrets and variables → Actions. The three secrets are `GEMINI_KEY`, `GCP_KEY`, `SHEET_ID`. Everything else goes under **Variables**.

## 3. Run it

**On GitHub:** push the repo, then click **Actions → Daily county lead pipeline → Run workflow**. Check the log for `Pipeline complete: 67 counties, N leads appended`.

**Locally (Python 3.11+):**
```powershell
pip install -r requirements.txt
playwright install chromium
copy .env.example .env
# fill in the .env values, then load them into the shell
Get-Content .env | ForEach-Object { if ($_ -match '^([^=#]+)=(.*)$') { [Environment]::SetEnvironmentVariable($Matches[1], $Matches[2]) } }
python main.py
```

`requirements.txt` installs `google-genai` (the SDK that provides `google.genai`), `playwright`, `beautifulsoup4`, `gspread`, `python-dotenv`, and `oauth2client`.

## 4. Cost

Zero dollars inside the free tiers: GitHub Actions public repos, Google Sheets, and Gemini's free quota. The scraper sleeps `REQUEST_DELAY_MS` between detail pages and sends at most `MAX_RECORDS` rows per run. Keep those modest and be polite to county servers.

## 5. Turning it into USD income

**Gate the sheet with Ko-fi**
1. Ko-fi page: `ko-fi.com/joelkay`, currency **USD**, PayPal connected, membership mode set to **Membership tiers**.
2. Live tiers: `One county` ($99/mo), `Three` ($149/mo), `All in one` ($299/mo). Direct link: `ko-fi.com/joelkay/tiers`.
3. Share the master sheet as **Anyone with the link → Viewer** so nightly pipeline rows stay live and buyers cannot edit anything. Your GCP service account keeps **Editor** access.
4. Put that view-only link in the supporter-only post **Brevard FL Probate Leads - View-Only Sheet** (audience: `One county` and higher), and in each tier's **Welcome Message** as a backup because buyers need a free Ko-fi account to unlock posts.
5. Ko-fi takes 5% of memberships, plus PayPal's processing and USD-to-ZAR conversion fees.

**Get paid into a South African bank**
1. Withdraw USD from PayPal to your linked South African bank account, or hold USD and convert when the rate suits you. Keep records for SARS; a tax professional is worth one coffee and a short conversation.
2. **Honesty note:** only Brevard has verified rows so far, while all 67 counties are configured. Sell the counties that actually have fresh data, and upgrade tier descriptions as more portals start returning rows.

**Pricing tip:** sell the *freshness*, not the raw data. "Filed in the last 7 days" is the part county PDFs do not give a wholesaler for free.

## 6. Cold outreach email template

> **Subject:** Fresh {{County}} FL probate leads, filed in the last 7 days
>
> Hi {{First name}},
>
> I pull new probate filings from {{County}} County, Florida every morning and send the clean ones to a small group of wholesalers.
>
> Each lead has the filing date, county, case number, owner name, property address and an estimated debt value, with a link back to the county record. Nothing is recycled from old lists: if it was filed this week, it is in today's sheet.
>
> I have room for a few more subscribers at ${{price}}/month. Reply "send me a sample" and I'll share five recent {{County}} leads so you can judge the quality yourself.
>
> Regards,
> {{Your name}}

Keep it short, name one county, and never paste dozens of leads into the email. A sample of five is plenty. Only email people who opted in or where cold email is lawful, and honour opt-outs immediately.

## Good practice

Use only public records, respect each county site's `robots.txt` and terms, and don't hammer the server. This code is a tool for organising public data, not a bypass for logins or paywalls. If a county blocks automated access, pick a county with an open portal instead of working around the block.
