import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import scraper as S

assert S.short_location("New York, New York, United States") == "New York, New York"
assert S.short_location("Toronto, Ontario, Canada") == "Toronto, Ontario"
assert S.short_location("Boston, MA, USA; Chicago, IL; Austin, TX") == "Boston, MA +2"
assert S.short_location("Remote") == "Remote" and S.short_location("") == "" and S.short_location("United States") == "United States"
assert S.side_for({"company": "X", "org_sector": "Pension / Retirement"}) == "LP"
assert S.side_for({"company": "X", "org_sector": "Private Equity"}) == "GP"
assert S.side_for({"company": "X", "org_sector": "Wealth Management"}) == "" and S.side_for({"company": "X", "org_sector": ""}) == ""
S._SIDES = {"acme": "LP", "private equity": "GP"}            # a company row beats its sector row
assert S.side_for({"company": "Acme", "org_sector": "Private Equity"}) == "LP"
S._SIDES = None
row = S._rows_html([{"title": "Analyst", "company": "Acme", "location": "New York, NY, United States", "date_posted": "2026-11-20", "url": "http://x",
                     "description": "", "job_type": "FULL_TIME", "source": "", "seniority": "Not specified", "org_sector": "Private Equity", "metro": "New York"}])
assert 'data-side="GP"' in row and 'class="tag">Private Equity' in row and 'class="tag">Not specified' not in row and "FULL_TIME" not in row, row
# One display name per firm (orgs.csv search_term / aliases; leftover words must all be filler)
assert S.firm_name("Careers at KKR") == S.firm_name("Student Careers at KKR") == "KKR"
assert S.firm_name("General Atlantic - Campus") == S.firm_name("General Atlantic") == "General Atlantic"
assert S.firm_name("Bridgewater Associates Campus Recruiting") == S.firm_name("Bridgewater Associates LP") == "Bridgewater Associates"
assert S.firm_name("Apollo Information Systems") == "Apollo Information Systems"     # look-alike keeps its own name
assert S.firm_name("The Wilshire Group") == "The Wilshire Group" and S.firm_name("Wilshire Advisors LLC") == "Wilshire"
assert S.firm_name("Some Unlisted Firm LLC") == "Some Unlisted Firm LLC" and S.firm_name("") == ""
row = S._rows_html([{"title": "Analyst", "company": "Careers at KKR", "firm": "KKR", "location": "", "date_posted": "", "url": "", "description": ""}])
assert 'data-company="KKR"' in row and '<td title="KKR">KKR</td>' in row, row
# Ask box: firms carry their other names from data/orgs.csv, including firms shown under a feed name
al = S._firm_aliases([{"company": "CPP Investments | Investissements RPC", "firm": S.firm_name("CPP Investments | Investissements RPC")},
                      {"company": "Careers at KKR", "firm": "KKR"}])
assert "cppib" in al.get(S.firm_name("CPP Investments | Investissements RPC"), []), al
# Function (what the job is for), from the title
F = S.function_label
assert F("Investment Analyst") == "Investment" and F("Vice President, Private Credit") == "Investment" and F("Operating Partner") == "Investment"
assert F("Investment Associate, Technology") == "Investment"          # tech is the sector here, not the job
assert F("Quantitative Researcher - Machine Learning") == "Investment" and F("Quantitative Business Analyst - Equity Factor Models") == "Investment"
assert F("2-Year Associate, Asset-Backed Finance") == "Investment" and F("Principal, Originator, Commercial Finance") == "Investment"
assert F("Vice President, Investor Relations") == F("Director, Capital Formation") == F("Private Markets Product Specialist") == "Investor Relations / Capital Formation"
assert F("Associate, Investment Operations") == F("Fund Operations Associate") == F("Operational Due Diligence Analyst") == "Operations"
assert F("Analyst, Investment Accounting") == F("Senior Associate, Valuations") == F("Chief Financial Officer") == F("Associate Vice President, FP&A") == "Finance"
assert F("Senior Finance Associate - General Partnership") == "Finance"
assert F("Associate General Counsel") == F("Conseiller(-ère) principal(e), Conformité") == F("Senior Surveillance Associate - Market Abuse") == "Legal"
assert F("Vice President, Cyber Security") == F("Quantitative Developer") == F("Senior Associate, Deskside Support") == F("Lead AI Governance") == "Technology"
assert F("Associate/Senior Associate, Capital Solutions, CLO Surveillance") == "Investment" and F("") == "Investment"
assert set(map(F, ["Analyst", "Associate", "Vice President"])) == {"Investment"} and all(x in S.FUNCTIONS for x in map(F, ["Accountant", "Engineer", "Counsel"]))
row = S._rows_html([{"title": "Fund Accountant", "company": "Acme", "firm": "Acme", "location": "", "date_posted": "", "url": "", "description": "", "function": "Finance"}])
assert 'data-function="Finance"' in row and 'class="tag fn">Finance' in row, row
# Dashboard page (overview.html) numbers
import datetime as _dt
_J = lambda t, c, sec, d: {"title": t, "company": c, "firm": c, "org_sector": sec, "date_posted": d, "location": "", "url": "", "description": "",
                           "function": S.function_label(t)}
_jobs = [_J("Investment Analyst", "A", "Private Equity", "2026-11-28"), _J("Fund Accountant", "A", "Private Equity", "2026-11-10"),
         _J("Associate", "B", "Pension / Retirement", "2026-09-01"), _J("Investor Relations VP", "C", "Hedge Fund", "")]
st = S.overview_stats(_jobs, today=_dt.date(2026, 11, 30))
assert (st["firms"], st["roles"], st["new7"], st["new30"]) == (3, 4, 1, 2), st
assert dict(st["sectors"])["Private Equity"] == 2 and dict(st["functions"])["Finance"] == 1 and [f for f, _ in st["functions"]] == S.FUNCTIONS
assert st["orgs"]["Private Equity"] == [("A", 2)] and sum(n for _, n in st["sides"]) == 4
# List layout cells: title, firm, location+tags, date, seniority, sector (plain text)
row = S._rows_html([{"title": "Fund Accountant", "company": "Acme", "firm": "Acme", "location": "Boston, MA", "date_posted": "2026-11-20", "url": "http://x",
                     "description": "", "seniority": "Analyst / Associate", "function": "Finance", "org_sector": "Hedge Fund"}])
assert row.count("<td") == 6 and '<span class="dp">Posted </span>Nov 20, 2026' in row and '<td data-sort="Analyst / Associate">Analyst / Associate</td><td data-sort="Hedge Fund">Hedge Fund</td></tr>' in row, row
row = S._rows_html([{"title": "Investment Analyst", "company": "Acme", "firm": "Acme", "location": "", "date_posted": "", "url": "", "description": "",
                     "seniority": "Not specified", "function": "Investment"}])
assert '<td data-sort="Not specified"></td><td data-sort=""></td></tr>' in row, row   # empty cells; seniority still sorts as 'Not specified'
print("test_dashboard OK")
