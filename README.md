# efb-chat-digest-middleware

EFB middleware that posts a daily summary of bridged group chat. For each Telegram Topic that had more than 10
messages on the previous day (Beijing time), it posts a short summary in that Topic, with links back to the
original messages. In General it posts an overview of the whole group that links to each Topic's summary.

- Reads the messages that [EFB Telegram Master](https://github.com/Ovler-Young/efb-telegram-master) (ETM) has
  already logged, through ETM's own database connection. Only messages from QQ/WeChat *group* chats are read;
  private chats and chats of unknown type are left out.
- Images are shrunk to 512×512 and sent once per Topic-day, however often they are reposted. Animated stickers and
  GIFs become a `[动图]` placeholder.
- Calls an OpenAI-compatible Responses API (`POST <base_url>/responses`) with `httpx`; no OpenAI SDK.
- Stops calling the model for the rest of the month before a call could take the month's spending past
  `monthly_budget_usd`.
- Remembers what it posted in `state.json`, so a restart never posts the same summary twice.
- Keeps every summary it produced in `history.jsonl` and shows them on a local web page.

The reasons behind each rule are in [docs/DESIGN.md](docs/DESIGN.md).

## Requirements

- Python 3.10 or newer, ehforwarderbot 2.1.1 or newer.
- ETM from the Ovler-Young fork, commit `2c88c8a` or newer (branch `dev`). The plugin reads ETM's message log
  models and its live-aggregate format, and posts through ETM's `bot_manager`, so it does not work with the ETM
  release on PyPI.

## Install

Install into the same Python environment that runs EFB:

```bash
uv pip install --python /path/to/efb-venv/bin/python \
    git+https://github.com/efbfork/efb-chat-digest-middleware
```

## Configure

Create `<EFB data dir>/profiles/<profile>/chat.digest/config.yaml` (usually
`~/.ehforwarderbot/profiles/default/chat.digest/config.yaml`):

```yaml
api_key: sk-...                 # or leave it out and set CHAT_DIGEST_API_KEY in EFB's environment
base_url: https://api.openai.com/v1   # any OpenAI-compatible endpoint that serves /responses
model: gpt-6-luna               # also shown in the header of every summary
reasoning_effort: none          # sent as reasoning.effort; write `null` to leave it out (see below)
chats: [-1001234567890]         # Telegram chat ids to summarize; empty = the plugin does nothing
run_at: "00:30"                 # Beijing time
monthly_budget_usd: 50
price_per_million: {input: 0.10, cached_input: 0.01, output: 0.50}   # must match the model
dry_run: false
web_port: 8765                  # the history page on 127.0.0.1 (see below); `null` turns it off
```

Only `api_key` and `chats` are required; the other values above are the defaults. Change `price_per_million`
whenever you change `model`, otherwise the monthly limit is computed with the wrong prices.

Some OpenAI-compatible gateways reject the `reasoning` field (HTTP 400, for example "reasoning effort is not
supported by this Codex model"). For those, set `reasoning_effort: null`; the request then has no `reasoning` field.

Some gateways also ignore `max_output_tokens`, so a call can produce more output than the cap. The monthly limit does
not rely on the cap: every call is priced from the `usage` in the response, and a response without `usage` is counted
at its highest possible cost.

## Enable

Add `chat.digest` to `middlewares` in the profile's `config.yaml` and restart EFB:

```yaml
middlewares:
  - chat.digest
```

The first summary is posted at the next `run_at`. If EFB starts after `run_at` and yesterday has not been
summarized yet, it starts a minute after EFB does.

To check the output before anything is posted, set `dry_run: true` first: the messages are only written to
`history.jsonl` (marked as a dry run on the web page) instead of being sent. A dry run still costs model calls and
counts them against the monthly limit.

## Disable

Remove `chat.digest` from `middlewares` and restart EFB. Setting `chats: []` also stops it.

## Web page

While EFB runs, `http://127.0.0.1:8765/` lists the days that have summaries, newest first. A day shows each chat's
overview and Topic summaries as they were posted, with a link to the Telegram message, and a "dry run" badge on
messages that were never sent. The top line shows this month's spending against `monthly_budget_usd`, the last day
worked on and whether it is done. `?q=text` (the search box) keeps only the summaries that contain the text.

- It is read-only, has no login, and listens on 127.0.0.1 only; there is no option to listen elsewhere. Requests whose
  `Host` is not `127.0.0.1` or `localhost` are refused. Anyone who can open a local port on the machine can read the
  summaries. On a remote host, reach it with `ssh -L 8765:127.0.0.1:8765 <host>`.
- It starts with EFB even when the plugin has no `api_key` or `chats`. If the port is taken, a warning is logged and
  the plugin runs without the page. Set `web_port: null` to turn it off.
- It shows only what the plugin has produced since `history.jsonl` exists; earlier days are empty. If a day is run
  again, the page shows the latest result for each Topic.

## Files and re-runs

`<profile>/chat.digest/state.json` holds the day being worked on, the message id of each summary posted that day,
and the spending per month. `history.jsonl` next to it gets one line per message the plugin produced (day, chat,
Topic, the message as sent, its Telegram message id, dry run or not); it is only appended to. To post yesterday's summaries again, stop EFB, delete the `day` key from `state.json`,
and start EFB. Older days cannot be re-run.

When the monthly limit is reached, `state.json` gets `"stopped": "<month>"` and a warning is logged; summaries
resume in the next Beijing month.

## Tests

The tests build ETM's real tables in SQLite and fake only the model's HTTP endpoint and the Telegram bot.

```bash
uv venv -p 3.10 && uv pip install ehforwarderbot \
    git+https://github.com/Ovler-Young/efb-telegram-master@dev -e '.[tests]'
.venv/bin/python -m pytest
```
