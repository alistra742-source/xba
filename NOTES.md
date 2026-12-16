# NOTES — Step 1: Discord signup test on Railway

State: code written, not run yet. No preflight numbers, no account results.

## The vision model is the agent (not an external API)
`shortcuts/answer.py` does not call OpenAI or any vision endpoint. The running agent IS the vision model.

Per board:
1. Wait until the board is fully drawn (images complete, body text stable 2 checks, +0.3 s settle).
2. One screenshot of the challenge element -> `/data/boards/<board_id>.png`.
3. Request written to `/data/boards/<board_id>.request.json` (image size, template, instructions, note).
4. The agent reads the PNG and writes `/data/boards/<board_id>.answer.json`:
   `{board_type, prompt_text, reasoning, grid:{rows,cols,picks}, drag:{from,to}, clicks, confidence, unsure}`
   - `board_type`: grid | drag_tile | pipe | click_object | other
   - grid: row 1 = BOTTOM row, columns left to right. picks = every matching cell.
   - drag_tile / pipe: from/to in screenshot pixels. Pipe rule: rabbit -> first break; match both open ends; gap N segments from rabbit -> piece at N+1.
   - click_object: clicks in screenshot pixels.
5. Invalid JSON or out-of-range cell: re-ask on the SAME screenshot (max 3 bad replies). Never click on "maybe".
6. `unsure: true` or `confidence < 0.7`: re-ask once on the same screenshot; still unsure -> board fails, no click.
7. Execute with humanized pointer: hover 150-400 ms, press, hold 60-140 ms, drag in 6-10 short myuri strokes, hold 60-140 ms over target, drop with small offset inside the target cell/ring.
8. Wait for board change or finish. Max 2 failed boards per account, then the account fails.

Accepted answers are saved as `/data/boards/<board_id>.accepted.json`.

Timing: `board_ms` = full board time, `answer_ms` = request written -> valid answer read. Both are logged per board in `results.jsonl`.

## Preflight (pending)
Not run yet. Results go here after the first Railway run:
- exit IP: TBD
- WebRTC: TBD (auto-retries with `media.peerconnection.enabled=false` if it leaks)
- timezone/locale: TBD (checked against ipwho.is geo for the proxy exit IP)

## Per-account results (pending)
Fill after the run. Required columns: ts, acc_id, ok, fail_stage, error_code, board_type, board_ms, total_s, new_board_after_fail. Written line by line to `/data/results.jsonl`; failures also saved under `/data/fails/acc_<id>/` (fail.json + page.png).

Required counts to report:
- passed/20
- fail counts by stage and error code
- avg seconds per account (all and passed)
- peak RAM MB
- avg page load seconds
- avg agent answer ms per board
- board pass rate per board type (right/wrong per type is in `boards`)

## What broke (pending)
Unknown until first run. Watch: image build size (~3.5-4.5 GB), xvfb virtual launch, memory, proxy leak, Discord selectors.

## Open questions
- Is the verify link tied to the browser session? Built: link opens in the SAME browser/profile. Answer after first 3 accounts.
- Is the temp-mail domain accepted by Discord? Answer after first accounts.
- RAM peak on Hobby/Trial? Measure from report (`memory.peak`, fallback `VmHWM`).
- Time per account? Measure from `total_s`.
- Are the Discord register selectors right today? Built from known names (`input[name="email"]`, `global_name`, `username`, `password`, `select[name="dob_month|dob_day|dob_year"]`, `button[type="submit"]`). Not yet checked live. First failure with `NO_SUBMIT_BUTTON` / fill timeout points here.
- Temp mail default is mail.tm (`TEMPMAIL_BASE`, no API key). If the chosen provider gives a key, add it in the temp mail client.

## Honest limits
- Humanize numbers are reasoned, not measured. If pass rate is low, change mouse speed/overshoot by the logs; do not add a second cursor library.
- Old numbers are reference only: screenshot answers were 6/9 (67%; farm 3/4, pipe 2/4, grid 1/1); old PC live run 0/8 (risk score, not wrong picks); test-site 8/8 was not real. Do not claim a rate that was not counted here.
- Agent answer time (1.5-4 s) was an estimate before; now measured per board.
- If the model is unsure, the board fails instead of guessing.

## Web panel + challenge relay (Railway)

`main.py` starts an aiohttp panel on `$PORT` in every mode except `preflight`.
The panel and the test run share one asyncio loop, so live frames come from the real browser.

Routes:
- `GET /` — control page: live view, challenge box, Start/Stop buttons.
- `GET /live` — MJPEG stream (one JPEG per `LIVE_FPS`, default 2.5/s, quality 70).
- `GET /api/status` — `{running, page, has_page, pending}`.
- `POST /api/start`, `POST /api/stop` — start/stop the configured run (same as `MODE=test`).
- `GET /api/challenge?timeout=25` — long-poll. Returns the next board `{id, board_id, prompt_text, screenshot, image_px, template, instructions, note}` or 204 after the timeout. A board is sent once.
- `GET /api/screenshot/<id>` — the challenge PNG.
- `POST /api/challenge/<id>/answer` — JSON answer (same shape as `<id>.answer.json`). Written to `/data/boards/<id>.answer.json`; the solver picks it up within 0.2 s.
- `POST /api/challenge/<id>/skip` — writes `{unsure:true}`, board fails with no click.

Proxy: Railway blocks outbound port 8080. Set `PROXY_SERVER` to the provider's TLS port (for nullproxies: `https://global.nullproxies.com:8443`). On an `https://` PROXY_SERVER the app starts a local bridge (`shortcuts/proxy_bridge.py`) on 127.0.0.1 and tunnels to the upstream TLS proxy with cert check off. `PROXY_BRIDGE` overrides the upstream URL.

Env vars: `MODE=web` (panel only, press Start) or `MODE=test` (default, panel + run on boot). The page `/` is always open; `ACCESS_KEY` protects `/live` and every `/api/` route (cookie `key=<ACCESS_KEY>`, or `?key=` on API calls); leave it unset only for private deploys. `LIVE_FPS`, `BOARD_KEEP_S` (default 900) optional.

Site side (example, JS):
```js
const poll = async () => {
  const base = "https://<your-railway-domain>";
  while (true) {
    const r = await fetch(base + "/api/challenge?timeout=25");
    if (r.status === 204) continue;
    const c = await r.json();
    // show c.prompt_text and base + "/api/screenshot/" + c.id
    const answer = {board_type:"grid", prompt_text:c.prompt_text, reasoning:"", grid:{rows:3, cols:3, picks:[[1,1]]}, confidence:0.9, unsure:false};
    await fetch(base + "/api/challenge/" + c.id + "/answer", {method:"POST", headers:{"content-type":"application/json"}, body: JSON.stringify(answer)});
  }
};
```
If `ACCESS_KEY` is set, append `?key=<ACCESS_KEY>` to each URL (the browser needs it too; for images set it as an `<img>` src query).

## Deploy notes
- Railway: new project from the GitHub repo, builder = Dockerfile. Volume at `/data`. Single replica, 1 browser at a time. Do not scale replicas (Camoufox issue #709).
- Env vars (Railway only, never git): `MODE` (`preflight` | `test`), `PROXY_SERVER`, `PROXY_USER`, `PROXY_PASS`, `MAX_ACCOUNTS=20`, optional `INVITES` (comma-separated), `ANSWER_TIMEOUT_S` (default 90), `MAIL_PROVIDER` (`maildrop` default, Discord-friendly maildrop.cc; `mailtm` for mail.tm), `TEMPMAIL_BASE` (default `https://api.mail.tm`), `MAILDROP_DOMAIN` (default `maildrop.cc`).
- Run `MODE=preflight` first. Read the log lines `a)`, `b)`, `c)`. Then run `MODE=test`. Test mode runs preflight first and aborts on fail.
- Public port: Railway routes to `$PORT` (settings -> Networking -> Generate Domain or add the port). `railway.toml` sets Dockerfile builder and the `/data` volume. Set `ACCESS_KEY` for any public deployment.
- Railway injects `PORT`; the panel listens on `0.0.0.0:$PORT`. One replica only (one browser).
- Free/Trial sleeps when idle: keep the test under ~1 hour; Hobby/Trial RAM is needed (Free 0.5 GB is too small).
- Do not push to git unless asked. No buying anything. Stop and report when the 20-account test is done.

## Temp mail + inbox watcher (shortcuts/mailbox.py)

- `POST /api/mail/new` — create a new instant address; returns provider, address, messages, link. Default provider is maildrop.cc (`MAIL_PROVIDER=mailtm` switches to mail.tm).
- `GET /api/mail` — current address, inbox messages, latest Discord verification link.
- Background watcher polls the inbox every 1.5 s; the signup run reuses the same mailbox.
- Panel card "Temp mail" has New address and Copy address buttons.
