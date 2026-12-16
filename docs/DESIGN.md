# Design: daily chat digest for ETM

An EFB middleware that, once a day, summarizes yesterday's bridged group chat in each Telegram Topic and posts a
short overview of the whole group in General. It runs inside the EFB bot next to EFB Telegram Master (ETM) and
reads the messages ETM already stores in PostgreSQL.

All numbers below come from the production database over the 30 Beijing days up to 2026-12-14 (read-only
queries) and from OpenAI's published GPT-6 Luna prices and vision rules, read on 2026-12-15.

## 1. What the summary is for

Someone who did not follow a busy day in dozens of bridged QQ/WeChat groups wants to learn in about a minute what
happened, and to jump to the original messages when a point interests them. Everything else follows from that:

- One summary per Topic, posted in that Topic, so each conversation gets its own digest where it happened.
- One summary per Telegram group, posted in General, that names each Topic's main points and links to that
  Topic's summary.
- Only where the user asked for it: nothing is posted until an admin switches a Topic or a group on in the chat.
- Every point links back to the messages it is based on.
- It costs under 50 USD a month in the worst case, not the typical case.
- It never posts the same day twice and never posts a link the plugin did not take from the chat itself.

The style copies [telegram-summary-bot](https://github.com/asukaminato0721/telegram-summary-bot) (section 7). That
bot summarizes whole groups; this one adds the Topic level.

## 2. What is read

**Source.** The `msglog` table of ETM's database, through ETM's own models and connection
(`coordinator.master.db`). The plugin opens no database connection and needs no database password of its own.
Rows hold the last edited state of each message, so the summary reads final text.

**Day.** One Beijing calendar day: `msglog.time` is naive UTC, so day D is `[D-1 16:00, D 16:00)` UTC.

**Which Telegram chats and Topics.** Only those switched on with `/digest on` (section 3); by default nothing.
Why: posting into a group is visible to everyone in it, so each Topic or group is switched on deliberately, by the
user, where it happens. General's own rows (no thread) follow the group's switch.

**Which messages in those chats.** Rows in both directions: messages from the bridged chat and messages people send
from Telegram into it (`sent_to` is the QQ/WeChat channel, not ETM). A summary missing one side of a conversation is
wrong. A newer ETM stores the sender's Telegram name in the row's `pickle['telegram_sender_name']`; rows without it
(older ETM versions) are labelled `Telegram 用户`. Only rows whose source chat (`slave_origin_uid`) is a QQ/WeChat
*group* according to ETM's `slavechatinfo`. Rows from private chats (DMs) and from sources of unknown type are left out.
Why: one Telegram forum often holds DM Topics next to group Topics (the largest has 35 group, 144 private and 121
unknown-type sources). Sending someone's private messages to a model and summarizing them into a group's General
would leak them. Leaving out unknown types errs on the side of privacy.

**Which Topic a row belongs to.** `master_message_thread_id` when present; otherwise the Topic that `topicassoc`
binds to (Telegram chat, `slave_origin_uid`); otherwise General. Why: photos, stickers and plain-text rows written
by older ETM versions carry no thread id. On 2026-12-14, 15,298 of 15,581 rows got a Topic this way, 9,155 of them
only through `topicassoc`, and no row in a forum chat was left without one. Newer ETM versions store the thread id
on every row; the fallback then simply finds nothing to do.

**Aggregated messages.** Most text arrives as one Telegram message that collects 1 to 35 source messages. Its
`pickle['aggregate']` lists the children (author, time, status) and their UTF-16 offsets into the text. The plugin
keeps only children with status `active` and slices their text by those offsets. Why: removed and redirected
children stay in `msglog.text`; reading the plain text would summarize retracted messages.

**Other rows.** Text is the message body. The author name comes from the day's aggregates: each child carries
`author_uid` (the format of `msglog.slave_member_uid`) and `author_name`, so one pass over the chat's aggregates maps
uid to name for photo, sticker and link rows too (`slavechatinfo` has no row for QQ group members). A member who wrote
no aggregated message that day keeps the number from the uid. `[CQ:image,…]` codes in the text become `[图片]`: their
URLs cost tokens and the model cannot use them. A shared link card (`pickle['attributes']`) adds its title and URL as
text; many link cards have no body at all, so without this they would be invisible. Media rows are handled in section 5.

**Not read.** The plugin's own summaries are sent outside `msglog`, so they never come back as chat the next day.
A Topic-day with 10 rows or fewer gets no summary, the same cut-off the reference bot uses for groups: a summary of two
messages is noise.

## 3. When it runs

A daemon thread, started in the middleware's `__init__`, waits until `run_at` (Beijing time, default `00:30`)
and then summarizes the previous day. It sleeps with `Event.wait`, the same pattern ETM uses for its daily chat
sweep. Why inside the bot: installing is one package plus one config line, there is no host timer to keep in step
with the bot, and the thread can use ETM's database and bots directly. The middleware passes every message through
unchanged; it only needs to be loaded.

On start, if yesterday is not marked done and `run_at` has passed, it runs at once. That is the whole catch-up:
only yesterday, never older days. The daily run covers every chat that has something switched on.

**Switching on and off.** `/digest on` or `/digest off`, typed by one of ETM's `admins`:

| typed in | `on` | `off` |
|---|---|---|
| a Topic | this Topic | this Topic is left out, even if the group is on |
| General, or a Topic-less group | all Topics (new too), General's rows, overview | whole group; Topic choices reset |

A message counts as in a Topic when `message.is_topic_message` is true, the rule ETM uses to store a thread. The
group overview is posted only for a group switched on in General: a single Topic switched on has no group to sum up.
The switches are stored in `state.json` as, per chat, the group switch plus the Topics that differ from it. They
replace the earlier `chats` config list, which is ignored.

The command handler sits on ETM's PTB `Application` in its own group `-3` and always ends with
`ApplicationHandlerStop`, also on an error. Why: PTB runs one handler per group, ETM's observers match every update
in groups -2 and -1, and ETM's group 0 forwards every text (commands included) to the bridged chat; a handler in
group 0 or a missing stop would send "/digest on" to the QQ group. The stop skips ETM's observers for this one
message. The handler filters on ETM's `admins`, so another user's command is not handled and goes on to ETM, which
drops messages from non-admins. It is added even without an `api_key`, so the command is still answered and never
forwarded. The work runs in a thread (`asyncio.to_thread`, like ETM's own callbacks) and replies in the same Topic.

`on` also summarizes yesterday for what it switched on, in a background thread, so Telegram updates are not held up.
The reply comes first and says what will happen: how many Topics have more than 10 rows, whether an overview follows,
or why nothing does (10 rows or fewer; a Topic bound to a private chat, whose rows are never read; no `api_key`; all
already posted, the group overview included). Only a new message runs the command, not an
edit of an old one. That run and the daily run take one lock, so they never interleave; both reuse the day's posted
message ids (section 9), so a repeat `on` or the daily run posts nothing twice. The `on` run does not mark the day
done: typed before `run_at`, the daily run still covers everything else that is on. An `on` run that waited past
midnight for the lock does nothing, so it cannot reset the next day's progress. The command changes only the
switches; saving `state.json` takes a second lock so two threads never write it at once.

## 4. Reading a long day: calls of about 50k tokens

Each model call gets at most **49,000 input tokens**. Why: the model accepts far more, but very long prompts are
where models lose detail, and a fixed size keeps each call's cost and worst case predictable.

The output cap (`max_output_tokens`) is a total that includes the model's reasoning tokens, and it follows what the call
has to write: a Topic summary gets **3,300 + 4 per row + 0.05 per token of the day**, a note **600 + 0.22 per token of
its part** (counted at the measured rates below; about 11,000 for a full part), both **at most 16,000**, and the group
overview **400 + 300 per summarized Topic**. A first version allowed 1,000 tokens in all, and a busy Topic-day came back
with too few points; the next one allowed a flat 3,000, sized so that a summary fits one Telegram message, which long
summaries no longer need to (section 8). Reasoning is on (`medium`, section 11) and spends part of the cap before the
first word: on the real Topic of 233 rows (then capped at 6,330) a call took 1,100 to 2,500 output tokens, of which 250
to 1,200 were reasoning. An overview of 2 real Topics took 227 (about 113 per Topic), so a flat 1,000 would have cut the
overview of a group with 9 or more Topics; hence the cap grows with the Topics it covers. Notes had a flat 5,200 until
five busy real days of one Topic, run as one day of 2,586 rows, cut 3 of 11 notes of about 230 rows (1,900 to 2,900 of
it reasoning) and all 3 notes of parts of 750 to 890 rows; given room, notes of these parts used up to 8,097 (3,431
reasoning), and one of 211 rows was cut at 8,330 (2,000 + 30 per row). The same part needed 6,246 in one run and more
than 8,330 in another, while parts of 3 to 4 times the rows needed no more than 9,936: a note's length follows its
content, so its room grows with the part's tokens. The cost bound (section 6) multiplies a note's base by up to 189
notes a day, but its per-token part only by the day's tokens, so the base stays small. A summary in one call needs less:
on real Topic-days of 49 to 238 rows it used 1,327 to 3,538 (153 rows, 1,974 of it reasoning; the 49-row day once used
3,221, 2,443 of it reasoning), which is what its base is for. A summary written from notes needs more than one call on
the same rows, and its need follows what the notes hold, which is the day's text more than its row count: with 12 per
row and nothing per token, a two-part day of 49 long rows (68,467 tokens) got 4,088, and its final call then used 5,496
(three parts of 71 such rows: 6,483 against 4,352). Rows still count, because every point cites them. The per-row and
per-token terms are both bounded by the day (section 6). The prompt asks for one point per subject, no merging of
unrelated subjects, the whole day in time order, and every point ending with at least two citations; each point stays
short.

If a reply stops at its cap, the API says `status: incomplete` and the text may end mid-sentence. The plugin logs it at
ERROR (the only level that reaches the journal), uses the text it has and ends it with a line saying that it was cut.
The exception is a note: a note cut at its cap goes on to the final call without that line, because the line is for the
reader of the post and a note is not posted; the final call then writes from what the note has. A reply with no text
fails the call, except a note: an empty note is logged at ERROR and left out, and the final call writes from the others,
so the Topic still gets its summary (only when every note is empty does it get none). Neither is retried: a second call
with the same cap would cut at the same place and cost the same again.

The plugin counts tokens locally, with two sets of rates. Cutting a day into parts uses the rates measured on
gpt-6-luna: **0.7 token per character** of text (measured 0.46 to 0.69 on real chunks; the o200k tokenizer gave 0.729),
**12 tokens per row** for key, name and time, **216 per image** (measured 198 to 216, section 5), and 300 for the
instructions. A call that left no usage (section 6) is counted at an upper bound: **1 token per character** and **308 per image**, the
most a 512×512 image can take. Why two: with the upper bound alone a Topic-day of about 44,000 tokens at the measured
rates was estimated at 67,000 and cut in two, with each half's note held to a short size; the upper bound is right for a
worst-case cost and wrong for sizing a call. It does not call a token-counting endpoint first; the real counts come back
in each answer's `usage` and are what the month's spend records.

- A Topic-day that fits in one call is summarized in one call.
- Otherwise rows are cut, in time order, into as few parts of up to 49,000 tokens as fit, as even as they can be: the
  plugin uses the smallest part size that needs no more parts. Cut at the limit instead, the last part could hold a
  single row, and its note, sized by its tokens, got less room than reasoning alone takes. Each part gets a note call
  (at most 600 output tokens + 0.22 per token of the part) that lists every discussion, with times and message keys. A
  final call reads all notes and writes the summary. Notes keep the times so a later correction wins over an earlier
  statement.

In the 30 days before this was written the most parts of one Topic-day was 10 (2,404 rows, 1,812 images), the densest
part held 500 rows of short messages (742 when cut at the limit), and a busy day of all chats had 43 to 54 notes. Of the
502 Topic-days that took more than one part, cut at the limit, the shortest part held 239 tokens (one row); cut evenly,
24,382, which gives its note about 5,960. Run with the real model, the tail parts of four real Topic-days (1, 9, 9 and
22 rows cut at the limit; cut evenly, parts of 24,504 to 28,045 tokens) gave notes of 2,819 to 5,939 of caps 5,990 to
6,769, all complete. A note's text is shorter than its cap, which also holds its reasoning: run as one day of 11 parts,
the five busy days above gave notes of 2,200 to 5,000 tokens of text (up to 7,700 for parts of 750 to 890 rows), and the
final call read 36,635 to 38,333 tokens of notes and wrote 6,064 to 12,497 of its 16,000 in three runs. That fits one
call, so there is no second merge level.

The group overview reads the finished Topic summaries of that chat (typically 1,000 to 2,500 tokens each, never more
than the summary cap; 11 active Topics at 2,500 tokens: 27,500 tokens), which fits in one call. The cost bound in
section 6 counts every summary at its cap as overview input.

## 5. Images

These chats are full of stickers and memes, and every image costs tokens, so images are read but
cheaply and only once.

- **Which:** Photo, static Sticker, and Document rows with an `image/*` MIME type. Animated and video stickers
  (`.tgs`, `.webm`) and Animations (GIF/MP4) become a text placeholder such as `[动图]`: the model does not accept
  animated images, and taking a frame with ffmpeg is a feature cut to stay small.
- **Dedup:** within one Topic-day, the first row with a given `file_unique_id` sends the image; later rows with
  the same id get the text `[同 m17 的图片]` (same image as message m17). Dedup covers the whole Topic-day before
  it is cut into parts, so an image is never sent twice. Over 30 days, removing same-file repeats per Topic-day
  cut 29,170 of 175,340 static image sends (16.6%).
- **Size:** the image is fetched through ETM (`bot_manager.get_file` with the bot that sent it), shrunk with Pillow to
  fit 512×512, re-encoded as JPEG and sent inline as base64 with `detail: low`. At that size an image is at most 16×16 =
  256 patches of 32 px; with the 1.2 multiplier listed for GPT-5.6 Luna that is **308 tokens** at most. On real chunks
  GPT-6 Luna took 198 to 216 tokens per image (multiplier 1.2, so 308 is the ceiling). The Telegram file URL contains
  the bot token, so the plugin sends bytes, never the URL, and never logs it. It downloads with `urllib`, not `httpx`,
  because `httpx` logs every request URL at INFO.
- **Failure:** if an image cannot be fetched or decoded, the row gets `[图片无法读取]` and the summary goes on.

## 6. Cost target: 50 USD a month, no automatic stop

**Worst case.** Assume every day of a 31-day month is the busiest day seen (16,718 rows, 1.93 M characters, 7,114
distinct images over 244 Topic-days), at the upper-bound rates (1 token per character, 308 per image, 12 per row) and
with every answer as long as its cap, reasoning included. The summaries' caps add up to at most 244 × 3,300 + 4 × 16,718
rows + 0.05 × 3.09 M tokens = 0.805 + 0.067 + 0.155 = 1.027 M tokens and the notes' caps to at most 189 × 600 + 0.22 ×
3.09 M = 0.793 M (a row is in one summary and one note at most, and the day has 3.09 M tokens at the measured rates; the
16,000 maximum only lowers both); overviews cap at 400 + 300 per Topic.

At most 189 notes a day. A day is cut into as many parts as cutting at the limit of 48,700 tokens makes (cutting evenly
makes no more), and that cut starts a new part only when the next row does not fit, so any two neighbouring parts hold
more than 48,700 tokens together. A Topic of 2k or 2k + 1 parts therefore holds more than k × 48,700 tokens and has at
most 3k notes. Over all Topics the k add up to at most 63, since 64 × 48,700 = 3.117 M is more than the day's 3.09 M
tokens, so at most 189 notes, reached only by 63 Topics of just over 48,700 tokens cut into 3 parts each. Real busy days
have 43 to 54. With at most 122 overviews (one per two Topics) that makes 555 calls:

| per day | tokens | USD |
|---|---:|---:|
| input: text 1.93 M + images 7,114 × 308 = 2.19 M + row overhead 16,718 × 12 = 0.20 M | 4.32 M | 0.4320 |
| input: instructions 555 × 300 = 0.167 M, notes read 0.793 M, summaries read 1.027 M | 1.986 M | 0.1986 |
| output: summaries 1.027 M, notes 0.793 M, overviews 122 × 400 + 244 × 300 = 0.122 M | 1.942 M | 0.9709 |
| total | | 1.6015 |

The overview line: at most 122 overviews and 244 Topics a day, so 122 × 400 + 244 × 300 = 48,800 + 73,200 = 122,000
tokens, the same as 122 × 1,000 with a flat cap. A group with more Topics per overview has fewer overviews, so this
is the highest it gets.

At GPT-6 Luna prices (0.10 USD per 1 M input, 0.01 cached, 0.50 output; reasoning is output and sits inside every cap,
so it is counted) that is about **49.65 USD a month** (1.6015 × 31 = 49.65), under the 50 USD target. (This bound
counted 127 notes before, twice the day's tokens over 48,700; a day whose very long rows leave parts half empty can have
more: at 189 notes a summary base of 3,500 gives 50.55 USD, hence 3,300, which still leaves every measured summary room
(section 4). The other figures here were counted with 127 notes. Summaries at 12 per row with nothing per token gave
49.4 USD but cut the final call of a day of few long rows (section 4); notes at 4,000 + 20 per row with summaries at
2,500 + 20 gave 49.0 USD but left a summary of 49 real rows 259 tokens under its cap, and notes at 2,000 + 30 per row
gave the notes the same total as 600 + 0.22 per token but cut a note (section 4); a flat note cap of 5,200 with
summaries at 4,000 + 10 per row gave 49.3 USD but cut notes of busy parts (section 4); a note cap of 2,000 gave 42.7 USD
but ran out at medium reasoning on real data, and a flat 6,000 would give 52 USD with a flat overview cap of 1,500, so
the overviews' total is held to 122,000 tokens; earlier caps gave 33 USD with a flat 3,000 / 1,500 / 1,000, 19 USD with
1,000 / 400 / 600, and 12.60 USD on the real 30 days; a flat 6,000 / 2,000 / 1,500 would give 48.6 and a flat 8,000 /
3,000 / 2,000 would give 61, over the target.) In normal use the target is far away: the real Topic of 233 rows cost
about 0.005 USD a day with reasoning on.

**No automatic stop.** The 50 USD is the target the caps above are sized to, not a limit the plugin enforces: it keeps
summarizing when a month's spend passes it, and `monthly_budget_usd` is no longer a setting (a config file that still
has it loads fine; the key is ignored). What remains is the record: after every call the real `usage` (input, cached
input, output including reasoning) is priced at the configured prices and added to the month's spend, which is saved to
disk at once and shown on the web page. A call that left no usage (a transport error after the request was sent, a
reply without `usage`) is added at its maximum cost: input at the upper-bound rates plus the full output allowance.
Retries are counted like any call. A price change, another model in the config or a bug that loops is therefore seen
on the page, not stopped.

## 7. Links back to the original messages

The model never sees or writes a URL. Each row in a Topic-day gets a short key in time order (`m1`, `m2`, …; all
children of one aggregated message share its key, since they are one Telegram message). The model cites keys,
`[引用1](m17)`; the plugin replaces each key with `https://t.me/c/<chat>/<thread>/<message>`, built from the
row's `master_msg_id` (`<chat id>.<message id>`, with `-100` stripped from the chat id) and its Topic. A key that
was not in the input is dropped and its label stays as plain text.

Why: the model cannot invent or garble a link (the reference bot has to repair `tme.cat` in its answers), and keys
are cheaper than URLs: in a test over 30 days of rows, full URLs added 2.5 M tokens, about 7% of all text.

The group overview gives each Topic summary a key `t1`, `t2`, …, mapped to the link of the summary's first message
just posted in that Topic (its id comes from ETM's send receipt). A point in General leads to the Topic summary, and
that summary leads to the messages. Telegram `t.me/c/` links work for members of the group; chats that are not
supergroups have no such link, so their keys render as plain labels.

## 8. Output format

The same shape as the reference bot: a header line, then the whole summary folded in an expandable quote; a long
summary takes several such messages.

```
下面由 gpt-6-luna 概括群聊信息
┃ 本日群聊总结如下：
┃ 1. 集合时间改到九点半，下午发了新海报。有人问下雨怎么办，还没定。[引用1] [新海报]
┃ 2. 有人翻出去年迷路的照片，大家开始刷「我到了，你们在哪」的表情包。[引用2]
```

- The instructions are the reference bot's prompt (one numbered point per subject, describe images inside the
  point, cite as `[引用1]` / `[关键字1]`, start with "本日群聊总结如下："), with three changes: cite keys instead of
  URLs, write plain text without other markup, and end every point with at least two citations. The last one is there
  because with reasoning on the model often left the citations out altogether (no link in 2 of 4 runs on one Topic-day
  with the earlier wording; 3 of 3 runs kept 33 to 56 with this one).
- The plugin HTML-escapes the answer, turns `[label](key)` into `<a href>`, wraps the body in
  `<blockquote expandable>` and sends with `parse_mode=HTML` through ETM's `bot_manager.send_message`. Why HTML
  rather than MarkdownV2: the only markup is links and one quote, and HTML escaping is three characters instead of
  eighteen.
- The group overview has the same header and shape; its points name Topics and link with `t` keys. If some
  Topics could not be summarized it ends with a fixed line, `（另有 N 个 Topic 未能生成总结）`.
- The group overview is posted only when the chat had at least two Topic summaries that day; otherwise it would
  repeat the only one.
- Length: Telegram takes 1-4,096 characters per message after entities are parsed, counted in UTF-16 units
  ([sendMessage](https://core.telegram.org/bots/api#sendmessage)). ETM's `send_message` is stricter: a text whose
  HTML is 4,096 characters or longer goes out as its first and last 100 characters plus an `.html` file, and
  the cut breaks the markup. The HTML is much longer than what shows: a citation is about 55 characters of HTML
  for 6 visible. So `render` measures each message's HTML, which bounds both limits, and keeps it under 4,096
  UTF-16 units. A summary that does not fit goes out whole as consecutive messages, cut between lines (points),
  each its own expandable quote, the header only on the first. A single line longer than a message (points are
  100-300 characters, so it is not expected) is cut between characters, never inside a link or an escape.
  Nothing is dropped. Telegram states no maximum number of links per message; the HTML limit keeps one message
  to about 70.
- The messages of one summary go out one after another through ETM's queue; a group takes about 20 messages a
  minute from a bot ([FAQ](https://core.telegram.org/bots/faq#my-bot-is-hitting-limits-how-do-i-avoid-this)),
  far above one summary per Topic a day.

## 9. Failures and re-runs

**State file.** `state.json` in the middleware's data directory records, per day, the message id of each summary
posted (per Telegram chat and Topic) and whether the day is done, plus the spend per month and the switches. It is
rewritten (write to a temp file, then rename) right after each send, each model call and each switch. ETM's tables
are never written.

- **Restart mid-day:** the day resumes; Topics with a recorded message id are skipped, so nothing is posted twice.
  The id is recorded after a summary's last message, so a crash while its messages go out, or between the last
  one and the state write, posts that summary again from its first message; that window is the few seconds of
  sending plus one file write.
- **Model call fails:** timeouts, HTTP 429 and 5xx are retried up to two more times with a pause. After that the
  Topic is skipped for the day, logged, and counted in the group overview's closing line.
- **Send fails** (no rights in that Topic or General, Topic closed): logged, recorded as failed, not retried. The
  group overview leaves that Topic out. If a later message of a long summary fails, the rest are not sent and the
  ones already sent stay.
- **Re-running a day:** delete that day from `state.json` and restart EFB; this works only for yesterday. Older
  days are not re-run.

## 10. History and the web page

**History.** `Digest._post` appends one JSON line to `<data dir>/history.jsonl` for every summary it produces, real
or dry run, Topic summary or overview: day, chat, Topic id and name, the rendered HTML (its messages joined), the
first message's id (null for a dry run or a failed first send), `dry_run`, the time, and `usage`: the sum over every
model call behind the summary (a long day's notes and its final call count together) of calls, input, cached, output
and reasoning tokens, cost and how many replies were cut at the cap. A call that was charged but left no usage (a
transport error after the request was sent, a reply without `usage`) counts as a call with no tokens, at the cost
charged to the month's spend, and as cut. The journal keeps only errors, so this is where a summary's cost and cut replies
can be read afterwards; `Model._call` adds to a tally that `Digest` passes in. The month's spend is kept in
`state.json`, not read from here. A record from before `usage` existed has none. The history is a separate file from `state.json`: the
state is the plugin's memory of what is done and is overwritten each day, the history is what the user reads and only
grows (about 13 summaries of a few KB per busy chat-day, a few MB a year, so no retention or database).
The rendered HTML is stored rather than the model's answer so the page shows exactly what Telegram got;
`render` escapes everything but the links it builds, which is why the page may embed it unescaped. Topics whose
model call failed produce no message and no record. A history write that fails is logged and ignored: it must
not make the plugin post the same summary again after a restart.
`read_history` returns the latest record per (day, chat, Topic or overview, dry run), so a re-run shows its newest
result and a dry run never hides a real post; a line cut by a crash is skipped. The old `dry-run/<date>.html` file
is gone: the history holds the same text, structured.

**Web page** (`web.py`). Python's `ThreadingHTTPServer` in a daemon thread, so no dependency. It is bound to
127.0.0.1 in code; the host is not configurable, so no setting can expose the history of private groups to a network.
A request whose `Host` header is not `127.0.0.1` or `localhost` gets 403, which stops a web page open in the user's
browser from reading it after pointing its own name at 127.0.0.1. Only GET is served (others get 405), the page runs
no action that spends money or posts, and the response carries a CSP that forbids scripts. Each request reads
`history.jsonl` and `state.json` anew, so there is no state shared with the digest thread. All text is escaped except
the stored message HTML. Pages: `/` (status line from `state.json` including what is switched on, search box, days
newest first with counts) and `/day/<date>` (per chat: overview first, then Topics; dry-run badge; link to the
Telegram message; under each title one line of `usage`: calls, tokens in and cached, out and reasoning, cost, and
"incomplete" if a reply was cut; nothing for an old record). `?q=` filters by substring on Topic name and message text.

The server is started in the middleware's `__init__` before the `api_key` check, so the history stays
readable while the plugin is idle. Cost: a plugin that is installed but not configured still opens the port. If the
port is taken the error is logged and ignored; the digest never depends on the page. No login: anyone who can reach
a local port of the machine can read the summaries (on a remote host the user tunnels with `ssh -L`).

Left out on purpose: buttons that run, re-run or post (they spend money and need CSRF protection), editing the
config, showing the original messages (private text on an unauthenticated page), live logs, usage charts (the
per-summary line is all there is).

## 11. Configuration

`<profile>/chat.digest/config.yaml`, read once at start:

```yaml
api_key: sk-...                 # required; without it the plugin logs an error and stays idle
base_url: https://api.openai.com/v1
model: gpt-6-luna               # also shown in the header line
reasoning_effort: medium        # sent as reasoning.effort; null leaves the field out for gateways that reject it
run_at: "00:30"                 # Beijing time
price_per_million: {input: 0.10, cached_input: 0.01, output: 0.50}   # must match model
dry_run: false                  # true: record the messages in history.jsonl instead of sending
web_port: 8765                  # history page on 127.0.0.1; null = off
```

The default `reasoning_effort: medium` rests on three things: reasoning was asked for, the cost bound does not depend
on the level (reasoning sits inside every output cap, section 6), and with the current prompt `medium` kept 30 to 56
citations per Topic-day in real runs.

Enable it with `chat.digest` under `middlewares:` in the profile's `config.yaml`. `dry_run` exists so the output
can be checked on real chats before anything is posted; a dry run records spend and its messages (marked dry run)
in the history, but nothing as posted in `state.json`, and its group overview has no links to Topic summaries since
none were sent.

The model is called through the Responses API with `httpx`, which the EFB environment already has, so no OpenAI
SDK is added. Text and images go in one `input` list, each image right after its row's text.

## 12. Size, and what was left out

Target: about **500 lines of plugin code** at most, cutting features rather than going over. The history page and
the `/digest` command were added after that target was set.

Measured as non-blank lines that are not comments, docstrings included:

| file | holds | lines |
|---|---|---:|
| `__init__.py` | config, thread, schedule, state, rendering, sending, overview, `/digest` command, switches | 331 |
| `model.py` | parts, model calls, spend | 241 |
| `rows.py` | reading rows, Topic resolution, aggregates, link cards, images: fetch, dedup, resize | 150 |
| `web.py` | web page | 110 |
| `history.py` | history file and its reader | 29 |
| **plugin code** (813 without docstrings) | | **861** |
| tests (ETM's real models on SQLite, model and Telegram faked at the HTTP/bot edge) | | 732 |
| README (install, enable, dry run, web page) | | 97 |

Proposed, not built:

- a frame from GIFs and animated stickers instead of a placeholder;
- skipping near-identical images (same meme re-encoded), beyond identical files;
- more bot commands (summarize a chosen date, re-run), a command menu, backfilling older days;
- reply and forward context in the input;
- memory across days;
- OpenAI Batch or Flex (half price, but answers can take hours);
- editing the group overview after a failed Topic is redone.

## 13. Dependence on ETM

No ETM change is required (the Telegram sender name above only appears once ETM stores it). The plugin reads ETM's
models (`msglog`, `topicassoc`, `slavechatinfo`), the aggregate payload in `pickle`, and uses `bot_manager.get_file` and
`bot_manager.send_message`. The cost of not owning these is that an ETM refactor can break the plugin; the tests build
ETM's own tables, so a schema change fails them rather than production. The README names the oldest ETM commit tested.
Python 3.10 or newer, matching the production environment.
