# Relay: Slack as another way to talk to one live Claude session

A small daemon that joins a private Slack channel to a Claude Code session you already have open.
It never runs a model: no `claude -p`, no Agent SDK, no Docker. Writing in the channel reaches the
same session as typing in its terminal.

```
Slack  ->  relay.py  ->  inbox/evt_*.json  ->  relayctl wait  ->  your session
Slack  <-  relay.py  <-  outbox/*.json     <-  relayctl reply <-  your session
```

Use this when you want one session and a person you may not fully trust in the channel. Use the
Docker bridge in `../src` when you want Claude started on demand, or many channels.

## Which messages reach the session

Only messages meant for the bot, the same rule as the bridge in `../src`:

- A new message must @mention the bot.
- A reply in a thread needs no mention while the thread is just the bot and one person. Once
  someone else joins it, mention the bot again.
- A message that @mentions someone else and not the bot is left alone.

Everything else is ignored: no reaction, no wake-up. For a channel where every message is for the
bot, add `"answer_all": true` to it in the config.

## How it differs from brain mode in `../src`

| | Brain mode | Relay |
|---|---|---|
| Can start a second Claude | Yes, for unmapped channels and DMs | No, there is no Claude code in it |
| Waiting on the session | Reply timeout, then late answers are lost | None: late answers still post, even after hours offline |
| Messages while busy | Merged into one, files dropped | Separate events, files kept |
| Machine asleep or offline | Messages missed | Read back from channel history, oldest first; threads up to 14 days old |
| Who is relayed | Everyone, unless `SECURITY_*` is set | Only people in the config |
| Ear's singleton lock | Lock directory, can go stale | `flock`, released however the process dies |

## Setup

1. **Slack app.** At <https://api.slack.com/apps>, Create New App, From a manifest, paste
   `manifest.json`. Generate an app-level token with `connections:write`, install the app, and save
   the two tokens in two files readable only by you. Every relay needs its own app: two processes
   sharing one app's Socket Mode split the messages between them.
2. **Channel.** Make a private channel and add the bot and yourself.
3. **Config.** Copy `config.example.json`. Use raw channel and user IDs. Guest and Slack Connect
   accounts have different IDs for the same person, so take the ID from the `unknown_user` event
   the relay raises when they first speak.
4. **Run.** `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`, then
   `.venv/bin/python relay.py --config config.json`. To keep it running on macOS, use the plist.
5. **Session.** Have the session run `relayctl.py wait` as a tracked background task. It exits when
   a message arrives, which wakes the session. Reply, then arm it again.

`relayctl.py status` exits 0 only when the daemon is connected, the ear is armed and nothing is
waiting. A Stop hook that runs it is a good way to make sure the session never goes idle deaf.

## Safety

- The relay does not limit what the session can do. It marks each event with the sender's `role`,
  and the session decides what that role may ask for, so write that down in its instructions.
- A person who is not in `users` is never relayed. The session learns their name, not their words.
- Posts that look like they contain a credential are refused, and files are only sent from
  `file_roots`. These catch accidents; they are not a sandbox.
- `relayctl.py` never reads the tokens.

## Tests

`.venv/bin/pip install pytest && .venv/bin/pytest tests`
