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
`[Image download failed]` (a QQ picture the bridge could not download) and the URLs of picture hosts (QQ share-card
covers on `ugcimg.cn`, QQ album photos on `photo.store.qq.com`, `qzonestyle.gtimg.cn`, bilibili's `hdslb.com`) are
taken out of the text, and an aggregated message that held nothing else is left out with its name and time. Why: the
model never sees those pictures, and with the marker or the URL in its input it wrote about them anyway ("附带图片链接但
图片未能加载"). The marker came 2 to 27 times a day in each switched-on chat; the failed downloads are left as they are.

**Shared links.** A URL in a message that is nothing but URLs gets its page's title and description on the next line, as
`[网页标题：…；简介：…]` (`og:title` or `<title>`, cut at 80 characters; `og:description` or `description`, at 150). Why: in the
30 days of the switched-on chats (309 Topic-days, 2,279 URLs), share cards already carry a title (715), the wiki bot
names its page before the link (247) and most other URLs sit in a sentence, but 101 distinct URLs were sent alone, and a
summary could only say "有人分享'应答专'相关网页". A plain fetch described 50 of 99 of those; readers for bilibili's API and
MediaWiki's `api.php` would have added 2, so there are none. The prompt says the line is what the plugin fetched, to say
what was shared, and never to claim the page was read. Each distinct URL (without `#…`) is fetched once per Topic-day,
before the day is cut into parts, one after another. A page adds nothing if it cannot be read.

- Safety: a link in a chat may point at this host's own services (the local Bot API, whose URLs hold the bot token;
  the web page of section 10) or its private network. So: `http`/`https` only; every address the name resolves to
  must be global (no loopback, private, link-local or shared 100.64/10 address, and no IPv6 address that carries an
  IPv4 one for a gateway to forward: NAT64, 6to4, IPv4-compatible), checked again on each redirect (at most 3), and the
  connection goes to the address that was checked, so a second DNS answer cannot move it; no proxy, no cookies, a fixed
  user agent; the URL is never logged.
- Limits: 5 s for any one socket operation; 10 s for a page with its redirects (name lookups aside), after which the
  connection is shut however slowly the server keeps sending; the first 256 KB; status 200 and `text/html` only
  (anything else is dropped after the headers). Measured from the production host on the bare URLs of 30 days: 1.3 s a
  page on average, 89 KB read; a title was found in the first 256 KB except where a script sets it.
- Not fetched: bilibili (`bilibili.com`, `b23.tv`, `bili2233.cn`), which answered 412 from the production host on first
  contact and is not retried; hosts whose page is a login or bot wall or a generic name (Xiaohongshu, Weibo, Taobao
  short links, Zhihu, Baidu Baike and others listed in `rows.py`); NetEase's audio links; and any URL whose query looks
  like a credential (a parameter named like token, key, sign, auth, ticket, session, code or address, or a value of 16
  or more mixed letters and digits), because opening it may act for the person who shared it.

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

The plugin sends **no output limit** (`max_output_tokens` is left out of every request), so reasoning tokens do not
use up room the summary needs. Limits were tried first and cut real replies: a first version allowed 1,000 tokens in all
and a busy Topic-day came back with too few points; later limits that grew with the day's rows and tokens still cut
notes and final calls, because reasoning sits inside a limit and a reply's length follows its content. Reasoning stays on
(`medium`, section 11) and is paid as output (section 6). Measured replies, reasoning included: a single-call summary of
49 to 238 real rows used 1,327 to 3,538 tokens (153 rows: 1,974 of it reasoning), a note up to 8,097 (3,431 reasoning),
a final call reading all notes of a long day 6,064 to 12,497, and an overview about 113 per Topic. The prompt asks for
one point per subject however far apart in the day it was discussed (ordered by the subject's first appearance), no
merging of unrelated subjects, a small subject of one or two messages as its own one-sentence point, and every point
ending with at least two citations (one for a one-message subject); each point stays short.

If a reply stops at the model's own output limit, the API says `status: incomplete` and the text may end mid-sentence.
The plugin logs it at ERROR (the only level that reaches the journal), uses the text it has and ends it with a line
saying that it was cut. The exception is a note: a cut note goes on to the final call without that line, because the
line is for the reader of the post and a note is not posted; the final call then writes from what the note has. A reply
with no text fails the call, except a note: an empty note is logged at ERROR and left out, and the final call writes
from the others, so the Topic still gets its summary (only when every note is empty does it get none). Neither is
retried: a second call would cut at the same place and cost the same again.

The plugin counts tokens locally, with two sets of rates. Cutting a day into parts uses the rates measured on
gpt-6-luna: **0.7 token per character** of text (measured 0.46 to 0.69 on real chunks; the o200k tokenizer gave 0.729),
**12 tokens per row** for key, name and time, each picture's exact size (section 5), and 300 for the instructions. A
call that left no usage (section 6) is counted at an upper bound: **1 token per character**, pictures at the same exact
size. Why two rates for text: with the upper bound alone a Topic-day of about 44,000 tokens at the measured
rates was estimated at 67,000 and cut in two, with each half's note held to a short size; the upper bound is right for a
worst-case cost and wrong for sizing a call. It does not call a token-counting endpoint first; the real counts come back
in each answer's `usage` and are what the month's spend records.

- A Topic-day that fits in one call is summarized in one call, and a check call then looks for subjects it left out
  (below).
- Otherwise rows are cut, in time order, into as few parts of up to 49,000 tokens as fit, as even as they can be: the
  plugin uses the smallest part size that needs no more parts. Cut at the limit instead, the last part could hold a
  single row and a note on almost nothing. Each part gets a note call that lists every discussion, with
  times and message keys. A final call reads all notes and writes the summary, and a check call then reads the notes
  and that summary (below). Notes keep the times so a later correction wins over an earlier statement.
- The final call is told to group the notes' items by subject before it writes: one point per subject, in order of the
  subject's first appearance, with the small subjects (one or two messages) as short clauses of a closing "另外：" point,
  each with its citation. Without it the final call copied the notes' time blocks, so one subject (earphones, albums)
  sat in four to seven points of a day. It is one paragraph in that call's prompt, with no extra call; a separate call that regroups the notes cost 2.5 times as much,
  still split one subject and lost the descriptive link labels. A single-call day is grouped by rule 1 of the summary
  prompt itself, which also asks for one sentence per small subject (15 to 16 points on an 82-row day, against 10 to 11
  before). The final call still skips some small subjects on a multi-part day: on a 436-row day, 2 to 8 of 27
  reference subjects were missing from a summary of 9 to 13 points (2 runs), and 3 to 10 in repeated final calls on
  the same notes, whatever the wording. A code step that added the note items the summary did not cite repeated a
  subject already written about in most of its additions, and made a second closing point, so the plugin leaves that
  judgement to the model: one more call after the final one gets the notes and the summary and lists the subjects of
  the notes that the summary does not mention at all, one short clause each with its own citations (reasoning effort
  `high` for that call only; it was not asked to return the whole summary: that version cost half as much again and
  reworded the closing point). The code appends the clauses to the summary's closing "另外：" point, numbered or not,
  or adds that point when there is none, so there is always one. A reply with no citation (the model's "无") changes
  nothing, a failed, empty or cut-off check is logged at ERROR and the summary is posted as it is, and a summary that ends with
  the cut notice is not checked. On the 436-row day and a 411-row day (4 runs, real model, nothing posted) the
  summaries missed 5, 1, 2 and 7 subjects of their notes before the check and 0, 0, 1 and 0 after it (read against the
  notes, not counted by keyword); the check repeated a subject already written in 1 of the 4 runs. It costs 0.0018 to
  0.0029 USD, 12 to 27% on top of the day's other calls. On a single-call day it costs 0.0051 to 0.0070 USD on days of
  42,000 to 49,000 tokens, 90 to 103% of the day's call at list price (the day's own call was a cache hit in these
  runs, so the recorded day cost 0.0018 to 0.0024), and 0.0006 to 0.0013 USD (62 to 75%) on days of 3,000 to 9,000 tokens: it reads
  the whole day again and writes 500 to 3,800 tokens, reasoning at `high` included.
  Asking the check in one more sentence not to list a subject the summary already writes about in other words or with other
  messages did not lower the repeats on 7 saved pairs (2 samples each, 1 clear repeat in 14 replies either way), still did not
  find one small subject and cost 15% more, so the wording stays.
  A single-call day gets the same check, since it too leaves out small subjects (2 of 18 reference subjects on the
  82-row day). It has no notes to read, so the check is a later turn of the day's own conversation: the day's call's
  instructions and messages (pictures included), the summary as the model's answer, then the check wording with
  “群聊记录” and “记录” where it says “分段笔记” and “笔记”. On the same summaries, the check wording with the messages
  and the summary in one turn, pictures or not, found none of the 4 absent reference subjects in 2 runs and this form
  found 3; the gateway did not reuse the day's cached prefix for it (0 cached tokens in every check
  call). In 6 real runs (3 each on the 82-row day and a 118-row day, nothing posted) the 82-row day lost 5, 1 and 2
  reference subjects before the check and 1, 0 and 0 after it; on the 118-row day, with no reference list, the check
  added 2 or 3 subjects each run (two in all 3 runs), each found in the rows. Repeats of a subject the summary already
  wrote: 1 clear one, and 1 pair of overlapping clauses within a check, in 6 runs; no citation key outside the day's
  rows and no “引用N” label. One reply came as 9 separate paragraphs instead of one run of clauses; the code joins the
  paragraphs of a reply with “；”, so they read as one closing point. On three small days (15 to 18 rows) the check
  found one trivial subject, then nothing twice.
- Every summary call, single-call days included, is told to label each citation with a few words on what it cites.
  With the reference's `[引用1](m12)` wording it labelled every citation "引用N" in 2 of the 3 runs with the paragraph
  above on a real 436-row day (90 of 90 in one); with this wording, 0 of 138 in 2 runs. On an 81-row single-call
  Topic-day the same wording gave 0 generic labels in 59 in 2 runs.

In the 30 days before this was written the most parts of one Topic-day was 10 (2,404 rows, 1,812 images), the densest
part held 500 rows of short messages (742 when cut at the limit), and a busy day of all chats had 43 to 54 notes. Of the
502 Topic-days that took more than one part, cut at the limit, the shortest part held 239 tokens (one row); cut evenly,
24,382, which gives its note about 5,960. The five busy days of one Topic, run as one day of 11 parts, gave notes of
2,200 to 5,000 tokens of text (up to 7,700 for parts of 750 to 890 rows), and the final call read 36,635 to 38,333
tokens of notes and wrote 6,064 to 12,497 tokens in three runs. That fits one call, so there is no second merge level.

The group overview reads the finished Topic summaries of that chat (typically 1,000 to 2,500 tokens each; 11 active
Topics at 2,500 tokens: 27,500 tokens), which fits in one call.

## 5. Images

These chats are full of stickers, memes and screenshots, many sent again and again. Every picture is read once per
Topic-day, at a size where screenshot text and meme captions can be read, whether or not the text mentions it.

- **Which:** Photo, Sticker and Document rows with an `image/*` MIME type, Animations (Telegram turns GIFs into MP4)
  and video stickers. An animation or GIF is sent as one still: its middle frame. Why the middle: in 10 sampled
  animations it showed the content at least as well as the first frame and clearly better in 6 (first frames are often
  black or blank, and captions such as "周五周五敲锣打鼓" appear mid-clip). GIF frames come from Pillow; a file Pillow
  cannot open (MP4, WebM) gets its frame from `ffprobe` and `ffmpeg`. Only GIF, PNG and WebP are seeked: a phone photo
  sent as a file often carries a second image (an HDR gain map or depth map; 16 of 200 sampled JPEG files), and the
  photo itself is sent. The kind is read from the bytes, not the MIME type
  ETM records: for an animation or video sticker sent from Telegram, ETM records `image/gif` (its converted copy) while
  the file id still names Telegram's MP4 or WebM, as all 10 video sticker rows of 2026-11-16 to 12-15 do. The prompt
  asks the model to take what a picture shows (scene and the text in it)
  as part of the conversation whether or not anyone writes about it.
- **Left out, with a placeholder** (counts from all bridged groups, 2026-11-16 to 12-15):
  - animated stickers (`.tgs`, `[动图]`): 0 rows; rendering Lottie is not worth a dependency.
  - HEIC and SVG documents (`[图片无法读取]`): 3 rows; Pillow cannot open them.
  - `[CQ:image,…]` codes inside text (`[图片]`): 169 of 212,200 text rows, almost all inside a quote of an earlier
    message; the code holds a QQ URL, not a file that ETM keeps.
  - videos (`[视频]`): not pictures; one frame does not say what a video is about.
- **Dedup:** within one Topic-day and across all kinds, a picture seen before becomes the text `[同 m17 的图片]`
  (same picture as message m17). A row whose `file_unique_id` was seen earlier that day is caught without a fetch.
  Every other picture is fetched before the day is cut into parts and is a repeat when its bytes (SHA-256) match an
  earlier one, or its look does: a 64-bit difference hash of the picture as sent (9×8 grey) at most 1 bit from an
  earlier one's. Why both: Telegram gives every Animation and image Document a new `file_unique_id` even when the same
  file is sent again (55,216 Animations in 30 days, 55,216 ids), so the id finds none of those repeats. On two
  picture-heavy Topic-days (497 picture rows) the bytes found 109 of 206 animations to be repeats (67 of one Topic's
  105 were one clip), and the look at 1 bit 21 more animations and 6 more photos (the same meme re-encoded). Checked
  by eye there, a 2-bit limit merged one pair of different memes (two colour variants of one template) and pairs 5 to
  10 bits apart were always different pictures; at 1 bit no different pictures were merged. On the same two days the
  plugin sends 331 of 497 picture rows: 31 are repeats by id and 135 by bytes or look (of 201 animations, 75 sent).
  Over 30 days, removing same-file repeats alone cut 29,170 of 175,340 static image sends (16.6%).
- **Size:** the picture is fetched through ETM (`bot_manager.get_file` with the bot that sent it), shrunk with Pillow
  to fit 768×768, re-encoded as JPEG and sent inline as base64 with `detail: high`. Why: on 30 real pictures (10
  screenshots, 10 memes, 5 photos, 5 GIF frames) the earlier 512 px with `detail: low` read the body text of 4 of 10
  screenshots and 8 of 10 meme captions; 768 px high read 9 and 10, at a median of 390 tokens a picture instead of 193.
  1,024 and 2,048 px were no better on memes and cost about 1.5 and 3.7 times as much. `detail` is always sent: left
  out, it means `original` on GPT-6 Luna, up to about 36,000 tokens for one picture. A picture's tokens are computed
  from its size as sent, by OpenAI's rule for this model (32×32 patches times 1.2, rounded up; it matched every
  measured picture): at most 692, for 768×768. Parts are cut with that exact count. The Telegram file URL contains the
  bot token, so the plugin sends bytes, never the URL, and never logs it. It downloads with `urllib`, not `httpx`,
  because `httpx` logs every request URL at INFO.
- **Read twice:** the first pass keeps only each picture's hashes and size; the picture is fetched and encoded again
  when its part's call is built. Why: the busiest Topic-day of 30 days had 1,812 images, and holding all of them encoded
  would hold the whole day in memory at once; the second read is from the local Bot API server's disk. On a Topic-day of
  486 rows with 201 pictures sent (about 11 MB encoded) the first pass took 15 s and the second 12 s.
- **Failure:** if a picture cannot be fetched or decoded, the row gets `[图片无法读取]` and the summary goes on.

## 6. Cost target: 50 USD a month, no automatic stop

**Cost estimate.** The earlier worst-case bound (about 49.65 USD a month) was built on output limits, which are
gone: every answer was counted at its limit, reasoning included. With no limit, output is what the model writes, so the
estimate rests on measured runs. Input is bounded: a day is cut into parts of at most 49,000 tokens, so a Topic-day of
2k or 2k + 1 parts has at most 3k notes, and a busy day has at most 189.

**Measured, with pictures at 768 px and `detail: high`.** Prices as above (0.10 USD per 1 M input, 0.50 output;
reasoning is output); the cost is the `usage` the plugin recorded.
- Four chats are switched on: one Topic of one group and three whole groups. Over the 30 Beijing days to 2026-12-15 they
  had 308 Topic-days of more than 10 rows (35,921 rows) and 74 group overviews. The mean day was 1,197 rows over 10.3 Topic-days;
  the busiest, 2026-11-23, 1,971 rows over 13.
- A Topic-day costs about 5.4e-5 USD per row (single-call Topic-days: 465 rows, 0.0252 USD); the merged Topic-day of 436
  rows cost 5.0e-5 per row (0.0216 USD, 4 calls). Per Topic-day the range was 3.2e-5 to 1.0e-4 per row, high for small
  ones (17 rows: 0.0017 USD). A group overview cost 0.00028 USD. Output, reasoning included, varies most from run
  to run: a prediction from the rows and measured output ratios was 20% high for one day (0.0239 against 0.0198 USD recorded), within
  0.73 to 1.45 times per Topic-day.
- **Month for these four chats: about 2 USD before the check on single-call days** (35,921 rows at 5.4e-5 plus 74 overviews at 0.0003); about 1.4 USD by the
  prediction scaled to the recorded day and 3.6 USD at 1.0e-4 per row, the highest seen. A mean day is about 0.065 USD, the busiest
  day about 0.11 (at most 0.20). The check on single-call days costs up to the day's own call again (see its
  measurement above), so these figures at most double: about 3 to 4 USD a month, at most about 7, an estimate and not
  a month's record. The 50 USD target is still seven times the high figure.
- Pictures raise input, not cost in proportion: against the 512 px, `detail: low` setting (216 tokens each), the same
  Topic-day sent about 19 to 20% more input tokens where pictures dominate and 80% more on a 13-row Topic-day with
  8 pictures; cost changed by -13% to +19% (one sample per version, inside run-to-run noise). Pictures were about 39% of
  the row tokens of the 436-row Topic-day.
- Grouping by subject in the merge adds no call, only instructions. A link card adds its title and description to the
  input: in the sample only the merged Topic-day had links with a readable page (2 cards). The grouped text was
  shorter (12 points against 48) and dropped some small subjects. The check call after it (notes and summary in,
  a few clauses out) cost 0.0018 to 0.0029 USD on the 436-row and 411-row days, about a fifth of their other calls.

**No automatic stop.** The 50 USD is the target, not a limit the plugin enforces: it keeps
summarizing when a month's spend passes it, and `monthly_budget_usd` is no longer a setting (a config file that still
has it loads fine; the key is ignored). What remains is the record: after every call the real `usage` (input, cached
input, output including reasoning) is priced at the configured prices and added to the month's spend, which is saved to
disk at once and shown on the web page. A call that left no usage (a transport error after the request was sent, a
reply without `usage`) is added at a stated bound: input at the upper-bound rates plus 32,000 output tokens, more than
twice the longest reply measured. Retries are counted like any call. A price change, another model in the config or a
bug that loops is therefore seen on the page, not stopped.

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
  point, cite as `[引用1]` / `[关键字1]`, start with "本日群聊总结如下："), with four changes: cite keys instead of
  URLs, write plain text without other markup, end every point with at least two citations, and read every picture
  whether or not the text mentions it (section 5; the reference asks for pictures only when the chat mentions them).
  The citations rule is there because with reasoning on the model often left the citations out altogether (no link in
  2 of 4 runs on one Topic-day with the earlier wording; 3 of 3 runs kept 33 to 56 with this one).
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
model call behind the summary (a long day's notes, its final call and its check call, or a short day's call and its check call, count together) of calls, input, cached, output
and reasoning tokens, cost and how many replies were cut off. A call that was charged but left no usage (a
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
on the level (reasoning is paid as output, section 6), and with the current prompt `medium` kept 30 to 56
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
| `__init__.py` | config, thread, schedule, state, rendering, sending, overview, `/digest` command, switches | 335 |
| `model.py` | parts, model calls, check call, spend | 270 |
| `rows.py` | reading rows, Topic resolution, aggregates, link cards, pictures: fetch, frame, dedup, resize; shared links | 365 |
| `web.py` | web page | 110 |
| `history.py` | history file and its reader | 29 |
| **plugin code** (1,038 without docstrings) | | **1,109** |
| tests (ETM's real models on SQLite, model and Telegram faked at the HTTP/bot edge, a local web server for links) | | 967 |
| README (install, enable, dry run, web page) | | 116 |

Proposed, not built:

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
