# Craft Apps on the web

A collection of the web builds of the open-source [ArtCraft](https://github.com/storytold)
Craft apps (PhotoCraft, VectorCraft, PdfCraft, ...), each in its own folder, with an index page.

A GitHub Actions workflow runs daily. It checks every app's latest release, and when any
app has a new version it downloads the web builds and redeploys the site to GitHub Pages.

## Run locally

```bash
python3 fetch_apps.py           # download/update all apps into ./site
python3 fetch_apps.py --serve   # http://localhost:8000
```

Other options: `--pre` (allow release candidates), `--force`, `--index-only`, and app names
to fetch only those (`python3 fetch_apps.py pdfcraft wordcraft`). Set `GITHUB_TOKEN` to avoid
GitHub's anonymous API limit (the script falls back to release feeds without it).

## Deployment

`.github/workflows/update-pages.yml`:

- **Daily (04:23 UTC):** compares the latest releases with the live site's `apps.json` and
  rebuilds and deploys only if something changed.
- **Manual:** *Actions → Update apps and deploy Pages → Run workflow* (tick *force* to
  redeploy regardless).
- **Push** to `main` that changes the script or workflow: always rebuilds.

If any app fails to download, the run fails and the live site stays as it was.

The site (~760 MB) is built in CI and deployed as a Pages artifact, not committed to git.
GitHub Pages limits sites to 1 GB; the workflow warns above 900 MB.
