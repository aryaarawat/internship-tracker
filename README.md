# Hardware Internship Tracker

Tracks US-based, undergrad-eligible RTL / DV / FPGA / silicon-validation internships and co-ops.
Also tracks chip-related **materials** roles: process / thin-film / packaging / metrology / device-style
internships whose description explicitly names materials science (or MSE / materials engineering) and that are
chip-related (the description mentions semiconductors, wafers, fabs, CMOS, ... or the company is marked `"semi": true`
in `boards.json`). These show up under the "Materials / process" category.

Every posting carries:
- **Lean:** ECE, MatSE or Both, from keywords in its title and description.
- **Reach out:** emails printed in the posting (HR/accommodation addresses skipped) and LinkedIn people searches for
  the company's university recruiters and the team. LinkedIn isn't scraped; these are just search links.
  For alumni searches, type your school into the site (kept in your browser only) and/or set a `SCHOOL` repo secret
  for Discord. The school is never written to `data/postings.json`, which is public.

- `targets.csv` / `targets.md`: curated target list (edit `tracker/build_targets.py`, then run it).
- `tracker/boards.json`: company job boards checked every 10 minutes by `.github/workflows/check.yml`.
- `tracker/check.py`: fetches the boards plus the [SimplifyJobs](https://github.com/SimplifyJobs/Summer2027-Internships)
  aggregator feed (which picks up postings from LinkedIn, Glassdoor, etc.), filters, and posts new ones to Discord
  (`DISCORD_WEBHOOK_URL` secret).
  - **US only:** a posting needs at least one US site. Workday searches use each board's own "United States" filter.
  - **Undergrad only:** titles naming PhD / Master's / MBA / graduate / new grad are dropped, and each new posting's
    description (or Simplify's degree field) is checked once for grad-only requirements.
- `index.html`: the site (GitHub Pages).

To add a company, add it to `tracker/boards.json` (`greenhouse`/`lever`/`ashby` + slug, `workday` + host/tenant/site, or `oracle` + host/site; add `"semi": true` for chip companies).
A newly added board is seeded quietly on its first run, so it doesn't flood Discord.

Glassdoor and LinkedIn have no public job APIs and block automated access, so they're covered through the Simplify feed.
When the 2028 recruiting cycle starts, point `SIMPLIFY` in `check.py` at the next year's repo.
