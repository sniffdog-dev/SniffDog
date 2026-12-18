# sniffdog.dev

The website for [Sniffdog](https://github.com/sniffdog-dev/SniffDog): the home page, features, docs, guides, pricing and
the one-line installers (`public/install.sh` and `public/install.ps1`).

## Run it

```bash
npm install
npm run dev        # local dev server
npm run lint
npm run build      # type-check, build, and pre-render every page into dist/
npm run preview    # serve the build
```

## Where things live

| Path | What it is |
|---|---|
| `src/content.ts` | shared copy: install lines, the FAQ, the features and the Team plan price |
| `src/pages/` | the pages: Home, Features, Docs, Pricing, Guides |
| `public/` | static files: installers, `llms.txt`, `robots.txt`, images and the recorded demo |
| `scripts/` | the build's pre-render step |
| `tests/` | the site's tests |

## Editing copy

Put wording that appears in more than one place in `src/content.ts` so the pages and the structured data stay in step.
Keep `public/llms.txt` and the docs in line with the product: commands and flags must match the CLI.
