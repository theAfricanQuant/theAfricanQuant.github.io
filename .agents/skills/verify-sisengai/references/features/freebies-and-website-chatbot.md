# Freebies hub, Website Chatbot, and Job Seeker Studio

The Freebies section showcases SisengAI's no-signup public tools: the hub page lists every live freebie plus a permanent coming-soon card, the Free Website Chatbot page connects visitors to a URL-grounded chat session, and the Job Seeker Studio page explains and launches the CV tailoring workspace.

## Sub-features

- `freebies-hub` renders `/freebies.html` with cards for `Free Website Chatbot`, `Job Seeker Studio`, `Quant Terminal`, `Amber Terminal`, the permanent `More free tools on the way` coming-soon card as the last card in `.service-grid`, and the `Suggest a freebie` CTA linking to `contact.html`.
- `website-chatbot-ui` renders `/free-website-brief.html` with `#website-brief-form`, `#website-url`, submit button (`Connect to website`), hidden wait panel (`#website-brief-wait`), live status region (`#website-brief-status`), and hidden chat workspace (`#website-brief-chat`, `#brief-messages`, `#website-brief-chat-form`, `#brief-reset`).
- `website-chatbot-query-handoff` reads `?url=...` from `location.search`, populates `#website-url`, normalizes missing `https://`, and submits to `${API}/analyse`.
- `job-studio-page` renders `/free-job-studio.html` with the studio overview, 3-step `.service-grid`, external launch button (`https://bot.sisengai.com/studio/`), and Google Meet closing CTA.

## How to get to it (user POV)

- Click `Freebies` in the top navbar to open `/freebies.html`.
- From `/freebies.html`, click `Try the website chatbot` to open `/free-website-brief.html` or `Open the studio` to open `/free-job-studio.html`.
- From `/` (homepage), submit a URL in the inline `.free-tool-form` to land on `/free-website-brief.html?url=...`.

## Driving it with verify-sisengai

Preconditions:

- `_site/` is freshly rendered via `quarto render`.
- `python3 .agents/skills/verify-sisengai/scripts/verify_sisengai.py doctor` exits `0`.

- **Automated route & console check.** Run `python3 .agents/skills/verify-sisengai/scripts/verify_sisengai.py check --routes /freebies.html /free-website-brief.html /free-job-studio.html`. Output reports `0` console/runtime errors, `0` broken images, and `0` broken internal links across all three pages.
- **Verify permanent coming-soon card on `/freebies.html`.** Serve `_site/` via `preview`, open `/freebies.html` in `$PAGE_ID`, and run `orca eval --page "$PAGE_ID" --expression "JSON.stringify(Array.from(document.querySelectorAll('.service-grid .service-card h3')).map(h => h.textContent.trim()))" --json`. The last element of the returned array must be `"More free tools on the way"`.
- **Verify Website Chatbot initial DOM state on `/free-website-brief.html`.** Navigate `$PAGE_ID` to `/free-website-brief.html` (no query string) and run `orca eval --page "$PAGE_ID" --expression "JSON.stringify({hasForm: Boolean(document.querySelector('#website-brief-form')), hasInput: Boolean(document.querySelector('#website-url')), waitHidden: document.querySelector('#website-brief-wait')?.hidden, chatHidden: document.querySelector('#website-brief-chat')?.hidden, hasReset: Boolean(document.querySelector('#brief-reset'))})" --json`. Result shows `hasForm: true`, `hasInput: true`, `waitHidden: true`, `chatHidden: true`, `hasReset: true`.
- **Visual proof.** Run `python3 .agents/skills/verify-sisengai/scripts/verify_sisengai.py screenshot --route /freebies.html --out /tmp/sisengai-freebies.png` and `--route /free-website-brief.html --out /tmp/sisengai-chatbot.png`, then visually inspect both PNGs.

## Gotchas

- Never remove the `"More free tools on the way"` card from `freebies.qmd`; repo policy requires it to remain permanently as the final card in the grid.
- Opening `/free-website-brief.html?url=https://example.com` automatically triggers a live `POST https://bot.sisengai.com/research/analyse` call that can take 30–120 seconds on the free model; only pass `?url=` when explicitly testing the live backend.
- `Quant Terminal`, `Amber Terminal`, and `Open Job Seeker Studio` open external subdomains (`terminal.sisengai.com`, `bot.sisengai.com/studio/`) in new tabs (`target="_blank" rel="noopener"`), which are outside static `_site/` link resolution.
