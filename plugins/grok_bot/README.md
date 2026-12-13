# Grok Bot webhook

Tells an outside bot app (your "Grok Bot") that its OrchestraOS mailbox has new mail, so the bot
can come and read it. It is a notifier, not a chat channel: it never sends or reads message text.

## What it sends

When the agent (default `grok-bot`) has pending messages it has not reported yet, one HTTPS POST:

```json
{"agent": "grok-bot", "pending": 2, "new_ids": ["msg_...", "msg_..."]}
```

with `Authorization: Bearer <key>`. No subject, no body: someone who learns the URL learns only
that mail is waiting. A failed POST is retried (3 tries, backoff) and the ids stay unreported
until one is accepted. A redirect is never followed (it could carry the key elsewhere). Delivery
is at least once: an id is reported again if the process stops between the POST and recording
it, or if the message becomes pending again; a repeated wake is harmless.

## Turn it on

1. In `orchestra.toml`:

   ```toml
   [plugins.grok_bot]
   enabled = true
   agent = "grok-bot"      # the seat / mailbox your bot reads
   ```

2. Run `orchestra up` (or restart it). It creates `<data dir>/state/grok-bot-webhook.env`
   (mode 600) with placeholders.
3. Put the webhook URL and key your bot app gives you in that file:

   ```
   GROKBOT_WEBHOOK_URL=https://...
   GROKBOT_WEBHOOK_KEY=...
   ```

   The URL must be `https://`, and the file must stay mode 600 (if anyone else can read it,
   nothing is posted). The key is never logged and never goes in `orchestra.toml`.
   While either value is a placeholder, nothing is posted.
4. `orchestra doctor` shows `plugin:grok_bot`: off, on but not configured, or ready.

Pause it without editing config: `touch <data dir>/state/GROK_BOT_WEBHOOK_DISABLED`.
Sent ids are kept in `<data dir>/state/grok-bot-webhook.json`.

Where inotify is not available (macOS), it re-counts every 10 seconds instead.

## Several bots, one doorbell

```toml
[plugins.grok_bot]
enabled = true
agents = ["grok-bot", "runday"]   # one process; each seat has its own <seat>-webhook.env (URL + key)
alarm_to = "gm"                   # optional: who hears about failing rings and unread mail
```

- Each POST also carries `ring_id` and the same value in an `Idempotency-Key` header. The same seat and id set always ring with the same id, so a bot can drop a repeat.
- A seat whose POST keeps failing is tried again with a growing wait (`--retry-s`, doubling up to 60 s). Other seats keep ringing.
- Every accepted ring is one line in `<data dir>/logs/doorbell-rings.jsonl` (`{ts, agent, ids}`, millisecond times). `scripts/mail_loop_latency.py --ring-log` reads it to time mail, ring, read and reply.
- With `alarm_to`, that seat gets one message (ids only) when a seat's POST has failed 3 passes in a row. It also gets one message per message still unread 5 minutes after its ring.
