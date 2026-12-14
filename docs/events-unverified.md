# Unverified or Disrupted Historical Macro Event Dates (2022–2026)

Per Task 1, historical backtest events (`Server/data/events_historical_2022_2026.json`) are compiled strictly from official **Federal Reserve** (`federalreserve.gov`) and **Bureau of Labor Statistics** (`bls.gov`) schedules and release archives. Any release date that could not be directly verified from an official `.gov` source in our session, or that was cancelled/omitted due to a federal government shutdown, is listed below and excluded from the verified calendar unless directly confirmed.

## 1. Officially Cancelled / Not Published Releases (2025 Federal Government Appropriations Lapse)

| Event Type | Reference Period | Official Status | Official Source |
| :--- | :--- | :--- | :--- |
| **CPI** | October 2025 data | **Not published** as a standalone monthly CPI release due to the 2025 federal government appropriations lapse (housing survey data could not be collected). | [bls.gov CPI 2025 Shutdown Notice](https://www.bls.gov/cpi/) |
| **NFP (Employment Situation)** | October 2025 data | **Not published** as a standalone Employment Situation release due to the 2025 federal government appropriations lapse (establishment data rolled into November 2025 report). | [bls.gov Revised Release Dates](https://www.bls.gov/schedule/revised-dates.htm) |

*(Note: September 2025 and November 2025 BLS releases were rescheduled and directly verified on `bls.gov`: Sept 2025 CPI -> `2025-10-24`, Nov 2025 CPI -> `2025-12-18`, Sept 2025 NFP -> `2025-11-20`, Nov 2025 NFP -> `2025-12-16`, Jan 2026 NFP -> `2026-02-11`.)*

## 2. Dates Not Directly Verified on Official `.gov` Pages During This Session

| Event Type | Candidate Date (ET) | Reference Period | Reason Listed Here |
| :--- | :--- | :--- | :--- |
| **FOMC** | `2025-01-29 14:00 America/New_York` | Jan 2025 FOMC | Listed on secondary calendars (`texasbankers.com`) and referenced on Fed index `2025-monetary.htm`, but individual `monetary20250129a.htm` release snippet was not directly retrieved in search output. |
| **FOMC** | `2025-05-07 14:00 America/New_York` | May 2025 FOMC | Same as above (`2025-monetary.htm` index referenced; individual press release URL not directly returned in search output). |
| **FOMC** | `2025-06-18 14:00 America/New_York` | Jun 2025 FOMC | Same as above (`2025-monetary.htm` index referenced; individual press release URL not directly returned in search output). |
| **CPI** | `2026-04-10 08:30 America/New_York` | Mar 2026 CPI | Returned via `usinflationcalculator.com` in search output, without a direct `bls.gov` archive citation link in the search snippet. |

## 3. Live Calendar (`Server/data/events.json`)

Per Deliverable 1, `Server/data/events.json` is left as a clean empty template (`"events": []`) with no invented future dates so the operator can populate upcoming verified dates (which triggers `"calendar may be stale"` until populated).
