# Blog listing, Resume PDF, and static utility pages

The Blog section lists SisengAI's technical articles and frozen Jupyter notebooks with grid cards, category filters, and text filtering; the Resume page embeds and links the master 2026 PDF CV; and static utility pages cover Privacy, About, and 404 handling.

## Sub-features

- `blog-listing` renders `/blog/index.html` as a 2-column Quarto grid sorted newest-first with `filter-ui` input and category links.
- `blog-posts` renders all `.qmd` and frozen `.ipynb` posts under `/blog/<slug>/` without broken internal asset or code-highlight references.
- `resume-cv` renders `/resume/index.html` with a download button (`a.cv-download`) and responsive `<iframe>` both referencing `RickyMacharm_CV_2026.pdf`, which must exist in `_site/resume/RickyMacharm_CV_2026.pdf`.
- `utility-pages` renders `/privacy.html`, `/about.html`, and `/404.html` (including `/img/ricky_404.jpg`).

## How to get to it (user POV)

- Click `Blog` in the top navbar to open `/blog/index.html`, then click any post card or category chip.
- Click `Resume` in the top navbar to open `/resume/index.html` and view or download the CV PDF.
- Click `Privacy` in the page footer on any page to open `/privacy.html`, or visit `/about.html` and `/404.html` directly.

## Driving it with verify-sisengai

Preconditions:

- `_site/` is freshly rendered via `quarto render`.
- `python3 .agents/skills/verify-sisengai/scripts/verify_sisengai.py doctor` exits `0`.

- **Automated route & static link check.** Run `python3 .agents/skills/verify-sisengai/scripts/verify_sisengai.py check --routes /blog/index.html /resume/index.html /privacy.html /about.html`. Output confirms `0` console/runtime errors, `0` broken images, `0` server 404s, and `0` broken internal refs across all 26 rendered HTML files (including every individual blog post).
- **Verify Blog listing cards & filter UI.** Serve `_site/` via `preview`, open `/blog/index.html` in `$PAGE_ID`, and run `orca eval --page "$PAGE_ID" --expression "JSON.stringify({cards: document.querySelectorAll('.quarto-grid-item').length, hasFilter: Boolean(document.querySelector('.listing-actions-group input, input.search')), categories: document.querySelectorAll('.quarto-listing-category .category').length})" --json`. `cards` is greater than `0`, `hasFilter` is `true`, and `categories` is greater than `0`.
- **Verify Resume PDF download link and embed.** Navigate `$PAGE_ID` to `/resume/index.html` and run `orca eval --page "$PAGE_ID" --expression "JSON.stringify({downloadHref: document.querySelector('a.cv-download')?.getAttribute('href'), iframeSrc: document.querySelector('.embed-container iframe')?.getAttribute('src')})" --json`. Both point to `RickyMacharm_CV_2026.pdf` (and `verify_sisengai.py check` confirms HTTP `200`).
- **Visual proof.** Run `python3 .agents/skills/verify-sisengai/scripts/verify_sisengai.py screenshot --route /blog/index.html --out /tmp/sisengai-blog.png` and `--route /resume/index.html --out /tmp/sisengai-resume.png`, then inspect both PNGs.

## Gotchas

- `404.qmd` contains `<meta http-equiv="refresh" content="7;url=https://www.sisengai.com/blog/">`; if you open `/404.html` in a browser tab and wait more than 7 seconds, it redirects away from localhost to the live production site. Verify `/404.html` statically or capture within the first 2 seconds.
- Earlier CV files (`resume/RickyMacharm_EU-CV_2025.pdf`) stay in the repo, but the published master CV in `resume/index.qmd` must remain `RickyMacharm_CV_2026.pdf`.
- Blog notebooks rely on `execute: freeze: true` and `eval: false` in `_quarto.yml`; never remove freeze settings without verifying Jupyter execution in CI.
