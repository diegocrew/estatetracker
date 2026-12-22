# Fixtures

**These fixtures are synthetic.** The Slovak portals are not reachable from the
environment this project was developed in (datacenter egress is blocked), so
each file reproduces the portal's documented listing-card markup rather than a
byte-for-byte saved page. The parsers and these tests are therefore
**expected to need one update pass against real saved pages**: open a search
results page for each portal in a browser, save the HTML over the fixture file,
and adjust selectors in `crawler/portals/<portal>.py` until `pytest` is green
again.

`nehnutelnosti_cards.html` mirrors the structure of the live site as seen in
December 2026, with invented listing content.

`yimba_projects.html` is the exception: it **is** a real capture, trimmed to one
card per project status, taken from
`https://www.yimba.sk/zoznam-projektov?type=Bývanie&district[]=downtown&district[]=ruzinov`.
Refresh it by saving that page and keeping a few `div.project-list-result`
cards.
