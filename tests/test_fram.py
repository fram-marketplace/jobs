import csv, pathlib, sys, tempfile, os
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import scraper as S

def job(i, **kw):
    d = {"title": f"Role {i}", "company": f"Firm {i}", "location": "NYC", "date_posted": "2026-11-20", "url": f"https://x.com/{i}/",
         "description": "", "job_type": "", "source": "", "seniority": "", "org_sector": "Private Equity", "metro": ""}
    d.update(kw); return d

jobs = [job(i) for i in range(8)]
picks = [("https://x.com/3", "Why three, with a comma, and \"quotes\""), ("https://x.com/1/", "One"), ("https://x.com/999", "Gone role"),
         ("https://x.com/5", ""), ("https://x.com/0", "Zero"), ("https://x.com/2", "Two"), ("https://x.com/4", "Four"), ("https://x.com/6", "Six")]
tmp = pathlib.Path(tempfile.mkdtemp()) / "data"; tmp.mkdir()
with open(tmp / "fram_selections.csv", "w", newline="", encoding="utf-8") as f:
    w = csv.writer(f, quoting=csv.QUOTE_ALL); w.writerow(["url", "comment"]); w.writerows(picks + [("https://X.com/3/", "dup of three")])
S.__file__ = str(tmp.parent / "scraper.py")          # load_fram_picks reads data/ next to scraper.py
loaded = S.load_fram_picks()
assert [u for u, _ in loaded][:2] == ["https://x.com/3", "https://x.com/1/"], loaded
assert any(u.endswith("/5") for u, _ in loaded), "the note is optional now: a pick with no note still counts"
assert sum(1 for u, _ in loaded if u.lower().rstrip("/") == "https://x.com/3") == 1, "duplicates keep first"
got = S.fram_picks_for(jobs)
# file order, gone role dropped, no limit
assert [p["job"]["title"] for p in got] == ["Role 3", "Role 1", "Role 5", "Role 0", "Role 2", "Role 4", "Role 6"], got
# a hidden role is not in the public jobs list, so it drops off
got2 = S.fram_picks_for([j for j in jobs if j["title"] != "Role 1"])
assert "Role 1" not in [p["job"]["title"] for p in got2] and len(got2) == 6, got2
# Featured Positions strip: up to FEATURED_PREVIEW tiles, then "View all"; notes are internal, not shown
html = S._featured_strip_html(got)
assert "Featured Positions" in html and "Role 3" in html and "View all 7" in html and "quotes" not in html, html
assert html.count('class="feat-tile"') == min(len(got), S.FEATURED_PREVIEW) and "feat-more" not in html
many = [{"job": job(i), "blurb": ""} for i in range(S.FEATURED_PREVIEW + 3)]
h2 = S._featured_strip_html(many)
assert h2.count('class="feat-tile"') == S.FEATURED_PREVIEW and "feat-more" in h2 and f"View all {S.FEATURED_PREVIEW + 3}" in h2
assert S._featured_strip_html([]) == ""
# tiles: seniority tag and an Inquire placeholder button; the title links to the posting
tile = S._featured_strip_html([{"job": job(1, seniority="Director / VP / Principal"), "blurb": ""}])
assert "Director / VP / Principal" in tile and 'class="feat-inquire"' in tile and '<a class="t" href="https://x.com/1/"' in tile, tile
rows = S._rows_html(jobs, {S._norm_url(p["job"]["url"]) for p in got})
assert rows.count('data-fram="1"') == 7 and rows.count('data-fram="0"') == 1 and 'class="tag pick">Featured' in rows
# Logos: data/firm_logos.csv first, then the firm's own careers site; no website -> initial only
S._FIRM_LOGOS = {"acme": "acme.com"}
assert S.logo_domain({"firm": "Acme", "url": "https://boards.greenhouse.io/acme/1"}) == "acme.com"
assert S.logo_domain({"firm": "Zeta Fund", "url": "https://careers.zetafund.com/jobs/1"}) == "zetafund.com"
assert S.logo_domain({"firm": "Zeta Fund", "url": "https://zeta.wd1.myworkdayjobs.com/x"}) == ""          # a job-board host is not the firm's site
lg = S._logo_html({"firm": "Acme", "url": ""})
assert 'data-initial="A"' in lg and "s2/favicons?domain=acme.com" in lg and 'onerror="this.remove()"' in lg, lg
assert "<img" not in S._logo_html({"firm": "Zeta Fund", "url": ""})
rows = S._rows_html([job(1, firm="Acme"), job(2)], {S._norm_url(job(1)["url"])})
assert rows.count('class="logo-cell"') == 1, rows                                                   # only featured rows carry a logo cell
assert rows.count('class="inq-cell"') == 1 and 'data-title="Role 1"' in rows, rows                    # ... and an Inquire button
assert 'class="feat-inquire" data-title="Role 3"' in S._featured_strip_html(got)                     # tiles' Inquire opens the same window
S._FIRM_LOGOS = None
print("test_fram OK")
