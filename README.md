# efb-chat-digest-middleware

EFB middleware that posts a daily summary of bridged group chat. For each Telegram Topic that is switched on and had
more than 10 messages on the previous day (Beijing time), it posts a summary in that Topic, with links back to
the original messages (only supergroups have such links; elsewhere the citations are plain text). For a group switched
on as a whole it also posts, in General, an overview that links to each Topic's summary. Everything is off until
an ETM admin types `/digest on` (see [Switch on and off](#switch-on-and-off)).

- Reads the messages that [EFB Telegram Master](https://github.com/Ovler-Young/efb-telegram-master) (ETM) has
  already logged, through ETM's own database connection. Only messages from QQ/WeChat *group* chats are read;
  private chats and chats of unknown type are left out.
- Pictures (photos, stickers, image files, and GIFs and animations as their middle frame) are shrunk to 768×768 and
  sent with `detail: high`, once per Topic-day: a repeat (same file, same bytes, or the same meme sent again as a new
  file) becomes a note that points to the first. Animated `.tgs` stickers become a `[动图]` placeholder. A QQ picture
  the bridge failed to download, and the URL of a QQ or bilibili picture host, are left out of the text.
- A link sent on its own gets its page's title and description, fetched once per Topic-day from public addresses
  only (no loopback or private network, also after a redirect), with short timeouts, the first 256 KB, no cookies.
  Links that look like they carry a login or key, and some sites (such as bilibili, Weibo and Zhihu), are not opened.
- Calls an OpenAI-compatible Responses API (`POST <base_url>/responses`) with `httpx`; no OpenAI SDK.
- Adds up what each call cost (from the `usage` the API returns) per month; it does not stop at any amount.
- Cost on four switched-on chats (about 36,000 rows a month): about 2 USD a month, at most about 4, measured before
  the check on single-call days (below), which adds up to the day's own cost: expect 3 to 4 USD, at most about 7
  (an estimate from measured runs, not a month's record).
- Remembers what it posted in `state.json`, so a restart never posts the same summary twice.
- Keeps every summary it produced in `history.jsonl` and shows them on a local web page.

## Requirements

- Python 3.10 or newer, ehforwarderbot 2.1.1 or newer.
- `ffmpeg` and `ffprobe` on the `PATH`, for the frame of an animation (ETM needs them too).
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
reasoning_effort: medium        # sent as reasoning.effort; write `null` to leave it out (see below)
run_at: "00:30"                 # Beijing time
price_per_million: {input: 0.10, cached_input: 0.01, output: 0.50}   # must match the model
dry_run: false
web_port: 8765                  # the history page on 127.0.0.1 (see below); `null` turns it off
```

Only `api_key` is required; the other values above are the defaults. Which chats are summarized is no longer
configured here: a `chats` list from an older version is ignored, and nothing runs until `/digest on`. Change
`price_per_million` whenever you change `model`, otherwise the cost it records is computed with the wrong prices.

Some OpenAI-compatible gateways reject the `reasoning` field (HTTP 400, for example "reasoning effort is not
supported by this Codex model"). For those, set `reasoning_effort: null`; the request then has no `reasoning` field.

The plugin sends no output limit, so the model's reasoning does not use up room the summary needs; reasoning is still
paid as output. A long day is cut into as few parts as fit 49,000 tokens, of about equal size, summarized from
notes on each part. One more call then adds most of the subjects the summary left out to its last point (“另外：”),
for a day of one call too. There it reads the day's messages again, pictures included, and costs 62 to 103% of the
day's call: 0.005 to 0.007 USD on days of 42,000 to 49,000 tokens, 0.0006 to 0.0013 on days of 3,000 to 9,000. A reply
that the model itself cuts off is logged as an error and posted with a line saying it was cut (a cut note is passed on to the final
call without that line, and an empty note is left out).

Every call is priced from the `usage` in the response, and a response without `usage` is counted at a stated bound:
its input plus 32,000 output tokens.

## Enable

Add `chat.digest` to `middlewares` in the profile's `config.yaml` and restart EFB:

```yaml
middlewares:
  - chat.digest
```

Nothing is summarized yet: switch Topics or groups on with the command below.

## Switch on and off

An ETM admin (a user in ETM's `admins`) types in a Telegram group the bot is in:

- `/digest on` in a **Topic**: that Topic is summarized every day. In **General** (or in a group without Topics): every
  Topic of the group, including new ones, plus General's own messages and, on a day with at least two summaries, the
  overview in General.
- `/digest off` does the reverse: in a Topic it leaves out that Topic, even if the whole group is on; in General it
  switches the whole group off and forgets the choices made in its Topics.

The bot answers in place. `on` also summarizes the previous Beijing day right away for what was switched on; the answer
says how many Topics that is, or why nothing comes (10 messages or fewer, or a Topic that holds a private chat, which is
never summarized, or no `api_key`). Summaries already posted are not posted again, by
`on` or by the daily run. After that, each day's summary is posted at `run_at`; if EFB starts after `run_at` and
yesterday has not been summarized yet, it starts a minute after EFB does.

The command is never forwarded to the bridged QQ/WeChat chat. Messages from other users are left to ETM, which ignores
them. The switches are kept in `state.json` and survive restarts.

To check the output before anything is posted, set `dry_run: true` first: the messages are only written to
`history.jsonl` (marked as a dry run on the web page) instead of being sent. A dry run still costs model calls, and
they are added to the month's spending.

## Disable

`/digest off` in General stops a group. To remove the plugin, remove `chat.digest` from `middlewares` and restart
EFB.

## Web page

While EFB runs, `http://127.0.0.1:8765/` lists the days that have summaries, newest first. A day shows each chat's
overview and Topic summaries as they were posted, with a link to the Telegram message, and a "dry run" badge on messages
that were never sent. Under each title is one line of what its model calls used: number of calls, tokens in (and how
many were cached), tokens out (and how many of them were reasoning), cost in USD, and "incomplete" if a reply was cut off
or a call was charged but left no usage; summaries made before this was kept show no line. The top line
shows this month's spending, the last day worked on and whether it is done, and what is
switched on (per chat: the whole group except some Topics, or single Topics). `?q=text` (the search box) keeps only the
summaries that contain the text.

- It is read-only, has no login, and listens on 127.0.0.1 only; there is no option to listen elsewhere. Requests whose
  `Host` is not `127.0.0.1` or `localhost` are refused. Anyone who can open a local port on the machine can read the
  summaries. On a remote host, reach it with `ssh -L 8765:127.0.0.1:8765 <host>`.
- It starts with EFB even when the plugin has no `api_key`. If the port is taken or is not a port number, a
  warning is logged and the plugin runs without the page. Set `web_port: null` to turn it off.
- It shows only what the plugin has produced since `history.jsonl` exists; earlier days are empty. If a day is run
  again, the page shows the latest result for each Topic.

## Files and re-runs

`<profile>/chat.digest/state.json` holds the switches, the day being worked on, the message id of each summary posted
that day, and the spending per month. `history.jsonl` next to it gets one line per summary the plugin produced (day,
chat, Topic, the messages as sent, the first one's Telegram message id, dry run or not, the model calls' tokens and
cost); it is only appended to. A long summary is posted as several messages in a row. A Topic whose summary
failed (the model gave no answer, or Telegram refused the message) is logged and not tried again for that day; the
overview, if there is one, ends with the number of such Topics. To post yesterday's summaries again, stop EFB, delete
the `day` key from `state.json`, and start EFB. Older days cannot be re-run.

## Tests

The tests build ETM's real tables in SQLite and fake only the model's HTTP endpoint and the Telegram bot.

```bash
uv venv -p 3.10 && uv pip install ehforwarderbot \
    git+https://github.com/Ovler-Young/efb-telegram-master@dev -e '.[tests]'
.venv/bin/python -m pytest
```
