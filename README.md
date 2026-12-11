# Munich Job Tracker — website

This repository hosts the generated job-search website only. The scraper, workbook, configuration, diagnostics and maintenance scripts live in a separate private repository and must not be added here.

GitHub Pages should use **Deploy from a branch**, branch `main`, folder `/docs` (Settings > Pages). The private publishing workflow updates `docs/index.html` directly. No custom scraping or publishing workflow is needed in this repository; GitHub Pages handles its own deployment.

Files:
- `docs/index.html`: generated public job board.
- `docs/.nojekyll`: serve the static files directly.
- `.gitignore`: exclude local macOS metadata.

Do not edit the generated page by hand: the next publication replaces it. The site intentionally displays public job listings and approximate relevance indicators. No private profile, tracker workbook or internal diagnostics should be published here.
