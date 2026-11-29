# Soma results website

A static page (no build step) that presents the M33 skull and scalp results.
Every number lives in `data/results.json`; `index.html` and `assets/` only render it.

## Preview locally

```bash
python -m http.server -d site 8000   # then open http://localhost:8000
```

Opening `index.html` directly from disk will not load the data, because browsers block
`fetch` on `file://` pages.

## Add a new result (for example CERMEP)

1. Add the aggregate JSON under `experiments/milestone33/` as usual.
2. In `site/data/results.json`:
   - change the `cermep` entry in `studies` from `pending` to `sealed` (or `inconclusive`),
     with its outcome, summary and source;
   - if it replaces a headline number, update that tile in `headline` and set its
     `evidence` to `sealed`, with `ci95_mm`;
   - update `status_note` and `updated`.
3. Set `license` and `version_label` once they are decided (both are `null` now).
4. Run `pytest tests/unit/test_site_results.py`. It checks the sealed numbers on the page
   against the committed aggregates; extend it to cover the new aggregate.

## Publish

Nothing is published automatically. To publish on GitHub Pages, set **Settings → Pages →
Source** to "GitHub Actions", then run the **Results website** workflow by hand from the
Actions tab.
