# Platform ToS findings — gig-labour data sources

Checked 2026-08-17. **These are engineering notes, not legal advice** — the legal
gate still treats every gig strategy as `UNREVIEWED` until a human reviews it.
Re-check before you enable anything: platform terms change.

## Verdict summary

| Platform | Scraping | Official API | Adapter shipped |
|---|---|---|---|
| Upwork | **Prohibited** | Yes, but access must be requested and approved | `UPWORK_API`, disabled until you hold a token |
| Fiverr | **Prohibited** | No marketplace/job-search API exists | **None.** Hard-refused in code |

## Upwork

- Upwork's ToS and automation policy prohibit data scraping/mining, including
  bulk collection of job feeds, freelancer profiles or client information, and
  auto-submitting proposals without human involvement.
- Using unofficial or reverse-engineered APIs is itself treated as a breach.
- There *is* an official API. Access requires requesting an API key; Upwork
  reviews the account and the stated use case. Even with a key, scraping public
  or private data and mass proposal submission remain prohibited.
- Enforcement is real: warnings, temporary restrictions, or permanent ban.
- Fetching `https://www.upwork.com/robots.txt` from this machine returned
  **HTTP 403** — the host actively blocks non-browser clients, which is a
  further signal that automated access outside the sanctioned API is unwelcome.

**Consequence for this build:** the `UPWORK_API` adapter talks to the official
GraphQL endpoint with an operator-supplied OAuth token and an operator-supplied
query. It ships `enabled: false` and refuses to run without `UPWORK_API_TOKEN`.
No scraper was written. Note also that even with API access, *auto-submitting
proposals is prohibited* — so Phase 4 treats proposal submission as a
human-performed step, never an automated one.

## Fiverr

- Fiverr has **no public marketplace API**. The available API surface is for
  sellers managing their own gigs; there is no sanctioned endpoint for
  discovering work.
- "Buyer Requests" — the closest thing to a job feed — was retired; Briefs are
  not exposed through any public API.
- Fiverr's `robots.txt` explicitly disallows the search surfaces that a job
  scanner would need: `/search/`, `/search_results/`, `/search_results/gigs/*`,
  `/gigs/search`, plus `*page=` pagination and `/api/v1/activities`.
- Scraping the marketplace would violate Fiverr's ToS even where technically
  possible via third-party scraper services.

**Consequence for this build:** there is no Fiverr adapter. Listing `fiverr` in
`scanners.time_labor.platforms` produces a warning and zero strategies. Fiverr
work can still enter the system, but only as a `MANUAL_ENTRY` record — i.e. a
human browsed Fiverr themselves, in a browser, and typed in a real brief they
saw. That is a person using a website normally, which is what the ToS
contemplates.

## What this means operationally

The only source that produces gig strategies out of the box is `MANUAL_ENTRY`.
That is a deliberate outcome, not a gap to be papered over: the alternative
would be either a ToS breach or fabricated job data, and both are disallowed by
the system's design rules.

## Sources

- [Understand Upwork Terms of Service](https://support.upwork.com/hc/en-us/articles/35088001179283-Understand-Upwork-Terms-of-Service)
- [Use bots and other automation properly — Upwork](https://support.upwork.com/hc/en-us/articles/43342677368467-Use-bots-and-other-automation-properly)
- [Responsible Automation on Upwork: What's Allowed and What Isn't](https://convertix.io/blog/responsible-automation-upwork-what-is-allowed/)
- [Upwork AI Automation policy overview](https://gigradar.io/blog/upwork-automation)
- `https://www.fiverr.com/robots.txt` (fetched directly, 2026-08-17)
- `https://www.upwork.com/robots.txt` (HTTP 403 from this host, 2026-08-17)
