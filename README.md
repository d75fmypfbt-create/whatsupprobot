# whatsupp robot

Every morning this robot reads public event pages (no login needed), pulls out
title, date, venue and price, puts each venue on the map, merges duplicates
across sites, and saves everything to the whatsupp database. Finished events
and events no site lists any more are removed automatically.

It respects each site's `robots.txt`, waits between requests, and only stores
facts plus a link back to the source — no descriptions, no photos.

## Sources (edit `sources.json` to add, remove or switch off)
iabilet · onevent · zilesinopti · livetickets · entertix · eventbook · Resident Advisor ·
weekend-guide articles on news sites (only with the AI reader on)

## Files
- `scrape.py` — the robot
- `sources.json` — where it looks
- `supabase-robot.sql` — database changes (run once in Supabase)
- `.github/workflows/robot.yml` — runs it every day at ~06:17
- `last-run.md` — report of the latest run (written by the robot)

## Secrets it needs (GitHub → Settings → Secrets and variables → Actions)
| Name | Value |
|---|---|
| `SUPABASE_URL` | `https://qlqirvkdmawwtnifihbk.supabase.co` |
| `SUPABASE_SECRET_KEY` | your `sb_secret_...` key — never put this in the app |
| `ANTHROPIC_API_KEY` | optional — turns on the AI reader for news articles |
| `CONTACT_EMAIL` | optional — lets sites contact you about the robot |

## Try it on your own computer without saving anything
```
pip install -r requirements.txt
DRY_RUN=1 python scrape.py      # writes dry-run.json and last-run.md
```
