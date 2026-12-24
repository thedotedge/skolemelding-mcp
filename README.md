<!-- mcp-name: io.github.thedotedge/skolemelding-mcp -->
<div align="center">

<img src="docs/assets/logo.png" alt="Skolemelding MCP logo: a clay envelope sealed with a school backpack" width="160" height="160">

<h1>Skolemelding MCP</h1>

<p>
  <strong>Unofficial, read-only access to your own messages in Oslo's Skolemelding parent app, from your own AI assistant.</strong>
  <br />
  Ask "what did the school send this week for Ola?" instead of scrolling through the app.
  <br />
  <br />
  <a href="#-getting-started">Getting started</a>
  ·
  <a href="#faq">FAQ</a>
  ·
  <a href="#norsk">Norsk</a>
  ·
  <a href="#-privacy-and-security">Privacy and security</a>
  ·
  <a href="#-usage">Usage</a>
  ·
  <a href="#-troubleshooting">Troubleshooting</a>
  ·
  <a href="#-disclaimer">Disclaimer</a>
</p>

<p>
  <a href="https://glama.ai/mcp/servers/thedotedge/skolemelding-mcp"><img src="https://glama.ai/mcp/servers/thedotedge/skolemelding-mcp/badges/score.svg" alt="thedotedge/skolemelding-mcp MCP server" height="28"></a>
  <a href="https://claude.ai/new?q=Help%20me%20install%20Skolemelding%20MCP%2C%20an%20unofficial%20read-only%20MCP%20server%20for%20Oslo%27s%20Skolemelding%20parent%20app.%20Read%20https%3A%2F%2Fgithub.com%2Fthedotedge%2Fskolemelding-mcp%2C%20ask%20which%20MCP%20client%20I%20use%2C%20then%20walk%20me%20through%20installing%20it%20and%20signing%20in%2C%20step%20by%20step."><img src="https://img.shields.io/badge/Install_with-Claude-D97757?style=for-the-badge" alt="Install with Claude" height="28"></a>
  <a href="https://chatgpt.com/?q=Help%20me%20install%20Skolemelding%20MCP%2C%20an%20unofficial%20read-only%20MCP%20server%20for%20Oslo%27s%20Skolemelding%20parent%20app.%20Read%20https%3A%2F%2Fgithub.com%2Fthedotedge%2Fskolemelding-mcp%2C%20ask%20which%20MCP%20client%20I%20use%2C%20then%20walk%20me%20through%20installing%20it%20and%20signing%20in%2C%20step%20by%20step."><img src="https://img.shields.io/badge/Install_with-ChatGPT-10A37F?style=for-the-badge" alt="Install with ChatGPT" height="28"></a>
</p>

<sub>Unofficial project by a parent. Not affiliated with, endorsed by or supported by Oslo kommune, Utdanningsetaten or CGI. It may break at any time. You use it at your own risk and are responsible for your own account. See the <a href="#-disclaimer">Disclaimer</a>.</sub>

</div>

Skolemelding MCP is an unofficial, read-only [MCP](https://modelcontextprotocol.io) server and CLI for Oslo's **Skolemelding foresatte** — the parent messaging app for Oslo-skolen. It runs on your machine: you sign in yourself with BankID or MinID via ID-porten, then Claude Desktop, Cursor, ChatGPT or another MCP client can read your messages, children, teachers and attachments such as ukeplan PDFs. Nothing is ever sent back to the school — no replies, absence reports or settings changes.

## 👋 About the project

I'm a parent in Oslo, and most of what the school tells us arrives through Skolemelding. That's a lot of messages to keep up with, and the app is built for reading them one by one. I wanted to ask "is there anything I need to answer this week?" and get an answer.

Skolemelding MCP is an [MCP](https://modelcontextprotocol.io) server and CLI that lets an MCP client (Claude Desktop, Claude Code, Cursor and others) read your messages in **Skolemelding foresatte**, the parent app, using your own ID-porten sign-in. It runs on your machine, under your account, with nothing in between. It shows only what your own account can already see in the app, after you sign in yourself.

What it does:

- Reads messages, threads and attachments for each of your children, including text from PDFs.
- Lists the children and teachers linked to your account.
- Keeps children apart. With several children you pick one, and results are never mixed.
- Signs in the normal way: BankID or MinID in your usual browser, no tokens to copy into config files.

It doesn't send anything: no replies, absence reports, confirmations or settings changes. It's read-only on purpose, and I intend to keep it that way.

The privacy parts I cared about most:

- Recipient lists don't name other families. A message to the whole class shows your child's family and counts the rest ("+ 16 other families"), so browsing your inbox doesn't send the class list to your AI provider. Names inside message text and attachments still go through, see [Where your data goes](#where-your-data-goes).
- Your national identity number stays in the credential store and goes only to the portal, when the session is refreshed. It's not shown, logged or passed to the model.
- No server of mine, no telemetry. It talks to the Skolemelding portal, ID-porten and the app's Google Play page, nothing else.
- Credentials live in your OS keychain, and the session token is only ever sent to the portal.

More in [Privacy and security](#-privacy-and-security).

### Built with

- [Python 3.14](https://www.python.org/) and [uv](https://docs.astral.sh/uv/)
- [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)
- [httpx](https://www.python-httpx.org/), [pydantic](https://docs.pydantic.dev/), [keyring](https://github.com/jaraco/keyring), [filelock](https://github.com/tox-dev/filelock), [pypdf](https://github.com/py-pdf/pypdf)

## 🔒 Privacy and security

These messages are about our kids: absence, other families. Below is where the data goes and what can go wrong.

### Where your data goes

```mermaid
flowchart LR
    A[Skolemelding portal] --> B[Skolemelding MCP on your machine]
    C[ID-porten sign-in] --> B
    D[Google Play, app version only] -.-> B
    B --> E[Your MCP client]
    E --> F[Your LLM provider]
```

- **There's no server of mine in between, and no telemetry or analytics.** The program talks to three places only:
  1. the Skolemelding portal
  2. ID-porten, to sign you in
  3. the public Google Play page of the app, only to look up the current app version (see [App version](#app-version)).
- Other families' names are left out of recipient lists, with limits. The portal lists every participant of a message, so a class-wide message carries each child in the class with their guardians. In the sender, `From:` line and reply headings, Skolemelding MCP:
  - names your own family: you and all your children, matched by full name as whole words
  - names class groups, like a whole class's guardians
  - names one other family when it's the only one, since that's a conversation, not a mailing list
  - names up to three people listed without a family (usually staff), so a list of pupils alone can still show three names
  - replaces the rest with a count ("+ 16 other families")
  - hides the whole list if it's malformed and can't be split safely.

  "Confirmed by" names only your own family and counts everyone else ("2 others").
- Message text and attachments are passed on as they are, since that's what you asked to read. If a teacher writes names in a message or attaches a schedule for the whole class, those names reach your LLM provider when you open it.
- Your LLM provider sees what you open. A message you ask about is sent to the model your MCP client uses, under that provider's terms, so pick your client and provider with that in mind.
- The portal uses your national identity number (fødselsnummer) as your user name. Skolemelding MCP keeps it in the credential store, because refreshing the session needs it, and never displays it, logs it or returns it to the model.
- Very little is kept, and only on your machine. The access token lives in memory only, results are cached in memory for 60 seconds, and nothing from your messages is written to disk unless you ask for an attachment too large to return inline.
- Logs go to stderr and never contain tokens, codes or message bodies.

### Security model

- **Read-only by construction.**
  - Every request goes through one allowlist of permitted endpoints, checked on the requested path and again on the final URL.
  - Write endpoints aren't on the list and can't be called. That covers replies, absence reports, marking as read and the internet controls for children.
  - The session token is only ever sent to the Skolemelding portal origin.
- **One side effect.** Opening a message (`get_message` or `get_attachment`) marks it as read in the Skolemelding app, the same as opening it in the app.
- **Credentials stay in your OS keychain.**
  - That's the macOS Keychain, Windows Credential Manager, or Secret Service on Linux.
  - The optional file store (`credentials.json`) is only read if it's a 0600 regular file owned by you, in a directory only you can write to.
  - Signing out in one process (`skolemelding-mcp logout`, for example) signs out every other running process on its next data call.
- **Sign-in uses PKCE.**
  - If you finish a sign-in by hand, the `com.cgi.oslomelding.foresatte://oauth?code=...` link can pass through the link handler's command line, or through your MCP client's transcript.
  - I think that's acceptable. The code is single-use, expires within minutes and is useless without the PKCE verifier, which never leaves the waiting Skolemelding MCP process.
  - A forged link from a web page is ignored, because its `state` won't match.
- **Treat messages as untrusted.**
  - Message bodies, subjects, attachments and PDF text come from teachers and other guardians.
  - Skolemelding MCP tells the model to treat them as data and renders them inert: no Markdown images, no raw HTML, links only as plain text, and only PNG, JPEG, GIF and WebP shown as images.
  - It can't fully prevent prompt injection. If your MCP client also has tools that send, post or change things (email, chat, files), keep it asking for your confirmation before it uses them, especially right after it has read school messages.
- **Proxies.** The standard `HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY` and `SSL_CERT_FILE` variables are honoured. A proxy you configure can see your traffic, tokens included.

### Files written to disk

| What | Where |
| --- | --- |
| Credentials | OS keychain, or `credentials.json` (0600) in the config directory if you opt in |
| Coordination files | `auth.lock`, `relay.json`, `relay.json.lock` in the config directory |
| App version state | `app_version.json` in the config directory (the last version the portal accepted) |
| Large attachments | `~/Downloads/skolemelding/<child>/`, only when you ask for one (directories 0700, files 0600, symlinked directories refused, existing files never overwritten) |
| Sign-in link handler | Linux: `~/.local/share/applications/skolemelding-mcp-handler.desktop` (set with `xdg-mime`) and the launcher it runs, `~/.local/share/skolemelding-mcp/login-handler` (under `$XDG_DATA_HOME` instead of `~/.local/share` when that's set) · macOS: `~/Library/Application Support/skolemelding-mcp/SkolemeldingLogin.app` · Windows: `HKCU\Software\Classes\com.cgi.oslomelding.foresatte` |

The config directory is `~/.config/skolemelding-mcp` on macOS and Linux, and `%APPDATA%\skolemelding-mcp` on Windows.

## 🚀 Getting started

### Prerequisites

- Your own parent account in Skolemelding (Oslo), with BankID or MinID.
- [uv](https://docs.astral.sh/uv/getting-started/installation/). It installs Python 3.14 for you if needed.
- An MCP client, for example [Claude Code](https://docs.claude.com/en/docs/claude-code/overview), Claude Desktop or Cursor.

### Installation

1. Sign in once from a terminal:
   ```sh
   uvx skolemelding-mcp login
   ```
   Your browser opens ID-porten. After BankID or MinID, let the browser open "Skolemelding MCP login" and the terminal confirms you're signed in.

2. Add the server to your MCP client.

   **Claude Code:**
   ```sh
   claude mcp add skolemelding -- uvx skolemelding-mcp
   ```

   **Claude Desktop / Cursor** (same shape in `claude_desktop_config.json` or Cursor's MCP settings):
   ```json
   {
     "mcpServers": {
       "skolemelding": {
         "command": "uvx",
         "args": ["skolemelding-mcp"]
       }
     }
   }
   ```

3. Check that it works:
   ```sh
   uvx skolemelding-mcp doctor
   ```

## FAQ

### How do I connect Skolemelding to Claude or Cursor?

Sign in once with `uvx skolemelding-mcp login`, then point the client at `uvx skolemelding-mcp`. Claude Code is one command (`claude mcp add skolemelding -- uvx skolemelding-mcp`). Claude Desktop and Cursor take the same `command` / `args` in their MCP config — see [Getting started](#-getting-started). ChatGPT and other MCP clients work the same way once they can run a local stdio server.

### Where do BankID and my session live?

Sign-in happens in your own browser through ID-porten (BankID or MinID). Credentials sit in your OS keychain (or an optional locked-down `credentials.json` on headless Linux). There is no server of mine, no telemetry, and the session token is only ever sent to the Skolemelding portal. What you open still goes to your LLM provider — details in [Privacy and security](#-privacy-and-security).

### Is it read-only? Does fetching a message mark it as read?

Read-only on purpose: replies, absence reports, confirmations and settings changes are not on the allowlist and cannot be called. Listing with `list_messages` does not mark anything as read. Opening one with `get_message` or `get_attachment` does — same side effect as opening it in the app.

### Which platform does this cover?

Only **Skolemelding foresatte** for Oslo (Oslo kommune / Utdanningsetaten). Other kommuner and the teacher-facing apps are out of scope.

## Norsk

Skolemelding MCP er en uoffisiell, skrivebeskyttet MCP-server (og CLI) for Skolemelding foresatte i Oslo-skolen. Den kjører lokalt på maskinen din: du logger inn selv med BankID eller MinID via ID-porten, og så kan Claude Desktop, Cursor, ChatGPT eller en annen MCP-klient lese meldingene dine, barna, lærerne og vedlegg — inkludert ukeplan-PDF-er.

Den svarer aldri, melder ikke fravær og endrer ingen innstillinger. Pålogging og økt ligger hos deg (OS-nøkkelring), og jeg har ingen server eller telemetri i mellom.

Kom raskt i gang:

```sh
uvx skolemelding-mcp login
claude mcp add skolemelding -- uvx skolemelding-mcp
```

Personvern, merking som lest, og resten av detaljene står på engelsk under.

## 💬 Usage

The things I actually ask:

- "What did the school send this week for Ola?"
- "Is there anything I need to answer?"
- "Summarise the PDF the teacher sent about the trip."
- "Who are Kari's teachers?"

### Tools

All tools are read-only.

| Tool | What it does |
| --- | --- |
| `login` | Starts signing in (opens the browser). Optionally finishes with a pasted redirect URL. |
| `auth_status` | Reports whether you're signed in and what to do next. |
| `list_children` | Lists the linked children with their ids. |
| `list_messages` | Lists one child's messages, newest first (`since`, `query`, `unread_only`, `limit`, paging `cursor`). |
| `get_message` | Reads one message thread in full. **Marks it as read in the app.** |
| `get_attachment` | Fetches one attachment: an image, a PDF with extracted text, or a saved file path when it's large. **Marks the message as read.** |
| `list_teachers` | Lists the teachers and contacts for one child. |

With more than one child linked, the `child` argument (first name or id) is required on the child-scoped tools.

### CLI

| Command | What it does |
| --- | --- |
| *(none)* | Serves MCP over stdio. This is what your MCP client runs. |
| `login` | Signs in with ID-porten in your browser. |
| `logout` | Signs out and removes the stored credentials. |
| `status` | Shows whether you're signed in, your children and the app version in use. |
| `doctor` | Checks token refresh, reading data and the app version against the live portal. |

### How sign-in works

1. `login` opens ID-porten in your default browser, and you sign in with BankID or MinID.
2. ID-porten redirects to the app's address (`com.cgi.oslomelding.foresatte://oauth?...`). Skolemelding MCP registers itself as the handler for that address, so the browser hands the result straight back.
3. The tool exchanges it for a Skolemelding session and keeps the refresh token in your keychain.

If the handoff doesn't happen (the browser doesn't offer to open the link, or the official app grabs it), paste the link instead:

1. Open the browser's developer tools before signing in (Network tab, and in Chrome tick "Preserve log").
2. Sign in.
3. Find the failed request or blocked navigation to `com.cgi.oslomelding.foresatte://oauth?code=...` and copy its full URL.
4. Paste it when the terminal asks (the input is hidden).

The `login` tool's `redirect_url` argument works the same way. Only a URL that starts with exactly `com.cgi.oslomelding.foresatte://oauth?` and carries one `state` and one `code` (or `error`) is accepted.

Your assistant can also start a sign-in itself with the `login` tool and follow it with `auth_status`.

## 🔧 Configuration

| Variable | Required | Meaning |
| --- | --- | --- |
| `SKOLEMELDING_APP_VERSION` | Optional | App version to send to the portal, e.g. `6.0.7`. Overrides the default and any discovered version, and turns discovery off. |
| `SKOLEMELDING_AUTO_VERSION` | Optional | Set to `0` to turn off app-version discovery and ignore a previously discovered version. |
| `SKOLEMELDING_BASE_URL` | Optional | Portal origin (default `https://portal.skoleplattform.no`). Only `https://portal.skoleplattform.no`, `https://skoleplattform2025.no` or an `https://….skoleplattform2025.no` origin is accepted, with no path, port or query. |
| `SKOLEMELDING_TOKEN_STORE` | Optional | Set to `file` to keep credentials in `credentials.json` (0600) in the config directory instead of the OS keychain. Useful on headless Linux. |
| `SKOLEMELDING_LOG_LEVEL` | Optional | Log level on stderr (default `WARNING`). |

### App version

The portal checks which version of the Skolemelding app you're on. Skolemelding MCP sends `6.0.7` by default, and `status` and `doctor` show the version in use and where it came from (`env`, `discovered` or `default`).

When the portal says a newer app exists, Skolemelding MCP looks up the current version on the app's public Google Play page. It's a plain page view with no token, cookie or personal data. It runs:

1. at most once a day, or an hour after a failed lookup
2. in the background when the server starts, after `login`, and in `doctor`
3. right away (at most once an hour) if the portal refuses the version at sign-in or refresh, and then the step is retried.

A newer version, at most one major version up, is tried at once. It's saved to `app_version.json` only after the portal accepts it, and if the portal rejects it Skolemelding MCP goes back to the last version that worked. It never moves to an older version on its own.

Precedence: `SKOLEMELDING_APP_VERSION`, then the discovered version, then the built-in default.

## 🩺 Troubleshooting

- **Something's off:** run `uvx skolemelding-mcp doctor`. If the portal says a newer app exists, you get a ⚠ warning rather than a failure, and it tries discovery and checks again.
- **App version rejected:** let discovery update it, or set `SKOLEMELDING_APP_VERSION` to the version shown on Google Play and restart.
- **Session expired:** run `uvx skolemelding-mcp login` again.
- **macOS, the browser doesn't hand the sign-in back:** the official Skolemelding app may have claimed the link. Use the paste fallback from [How sign-in works](#how-sign-in-works).
- **Linux without a keychain** (headless, WSL, containers): set `SKOLEMELDING_TOKEN_STORE=file`.

## 📍 Roadmap

- [x] Read-only messages, threads, attachments, children and teachers
- [x] Browser sign-in with link handler and paste fallback (macOS, Linux, Windows)
- [x] Automatic app-version discovery
- [x] Published on PyPI
- [ ] Show inline images posted in messages

Writing to Skolemelding (replies, absence reports, confirmations) isn't on the roadmap. This stays read-only.

## 🤝 Contributing

Contributions are welcome, especially fixes for when the portal changes under us.

1. Fork the repo and create a branch (`git checkout -b fix/something`).
2. Set up and run all checks (lint, strict type check, tests, the same as CI):
   ```sh
   make install
   make check
   ```
   `make help` lists the other targets (`test`, `typecheck`, `lint`, `format`).
3. Commit with a [Conventional Commits](https://www.conventionalcommits.org/) subject, e.g. `fix: handle missing thread id`.
4. Open a pull request.

Three rules I'd ask you to keep:

1. No write endpoints in the allowlist.
2. No real responses in fixtures. Sanitise names, ids and message text.
3. Never print the portal user name (it's a national identity number).
4. Only your own work. Don't add code, text or images you don't have the right to contribute under the MIT license.

## 📜 Disclaimer

- **Unofficial.** This is my own hobby project. It isn't made, endorsed, supported or reviewed by Oslo kommune, Utdanningsetaten, CGI, Digdir or anyone else who runs Skolemelding or ID-porten. Don't contact them for help with it.
- **How it connects.** Skolemelding MCP uses the same sign-in client and portal as the parent app, with your own BankID or MinID. It has no agreement or approval of its own from the service.
- **Names.** Skolemelding, ID-porten, BankID, MinID and Google Play are names and trademarks of their owners. I use them only to say what this works with.
- **Your account, your responsibility.** Using the service is subject to its terms, and to ID-porten's. I can't tell you whether they allow a tool like this. Check for yourself and decide. If the service changes, stops working with this tool or restricts your account, that's not something I can fix or answer for.
- **Your data, your responsibility.** These are messages about children and other families. Skolemelding MCP is meant for private use in your own family, on your own account. Which AI provider you send messages to, and what you do with them afterwards, is up to you. I never receive any of it.
- **No warranty.** The software is provided as is, under the MIT license, without warranty or liability of any kind. Nothing in this README is legal advice.
- **If you run the service or own rights here.** If you represent Oslo kommune, Utdanningsetaten, CGI or another rights holder and want something changed or removed, open an [issue](https://github.com/thedotedge/skolemelding-mcp/issues).

## 📄 License

MIT. See [`LICENSE`](LICENSE).
