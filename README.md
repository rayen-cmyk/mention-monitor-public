# Mention Monitor

Finds new articles that mention a person or brand and sends them to Telegram, and optionally to a WhatsApp group. It runs on GitHub Actions, so no computer has to stay on.

## What it does

- Searches Google News RSS, Bing News RSS, GDELT and your own Google Alerts feeds
- Opens each candidate and checks that the name really appears in the headline, description or article text
- Sends each new article to Telegram once, with its thumbnail when the page has one
- Can also post new items to a WhatsApp group through a linked WhatsApp account
- Can queue Instagram links listed in `ig_found.txt` for a second WhatsApp group
- Remembers what was sent in `seen.json`, committed back to the repository after each run

`monitor.py` uses only the Python standard library.

## Setup

1. Copy this repository into a **private** repository of your own. The state files it commits include your Telegram chat id and, if you use WhatsApp, an encrypted WhatsApp session.
2. Edit `DEFAULT_NAMES` and `DEFAULT_MATCH_TERMS` at the top of `monitor.py`.
3. Create a Telegram bot with @BotFather, open the bot and press **Start**.
4. In **Settings → Secrets and variables → Actions**, add:

| Secret | Value |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | The token from BotFather |
| `GOOGLE_ALERT_FEEDS` | Optional: Google Alerts RSS links, separated by commas |
| `TELEGRAM_CHAT_ID` | Optional: by default it sends to the first person who pressed Start |
| `WA_SESSION_KEY` | Optional: passphrase that encrypts the WhatsApp session |

5. In `.github/workflows/monitor.yml`, uncomment the `schedule` lines to run every 30 minutes.
6. Open the **Actions** tab, choose **Mention monitor** and press **Run workflow** to test.

## WhatsApp (optional)

Run the **Link WhatsApp** workflow with your number to link an account; the pairing code is sent to your Telegram bot. Set the repository variable `WA_GROUP_NAME` to the exact name of the group to post in, and `IG_WA_GROUP_NAME` for the Instagram group.

This uses Baileys, an unofficial WhatsApp library. WhatsApp's terms do not allow unofficial clients, so there is some risk to the linked account.

## Try it locally without sending

```
DRY_RUN=1 python3 monitor.py
```

## Settings

All of these are environment variables read by `monitor.py`:

| Variable | Default | Meaning |
| --- | --- | --- |
| `NAMES` | `DEFAULT_NAMES` | Search names, separated by `\|` |
| `MATCH_TERMS` | `DEFAULT_MATCH_TERMS` | Terms that must appear in the article, separated by `\|` |
| `LOCAL_UTC_OFFSET_HOURS` | `4` | Time zone used to decide what "today" is |
| `MAX_PER_RUN` | `10` | Telegram messages per run |
| `MAX_CHECKS_PER_RUN` | `30` | Pages opened per run |

An earlier Arabic guide for the basic Telegram-only setup is in `README.ar.md`.
