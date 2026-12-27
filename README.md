# Termux Manager

**Your Termux, in the browser.** Manage files, packages, storage, a full screen terminal and GitHub from one touch friendly page that runs on your own phone.

Repository: <https://github.com/HYDRA-TERMUX/termux-manager>

## Contents

- [Features](#features)
- [Requirements](#requirements)
- [Installation](#installation)
- [Usage](#usage)
- [GitHub](#github)
- [Update and uninstall](#update-and-uninstall)
- [Troubleshooting](#troubleshooting)
- [Security](#security)
- [Project layout](#project-layout)

## Features

| Area | What you can do |
|---|---|
| Files | Browse, search, edit, create, rename, copy, move, upload, download |
| Zip | Extract a zip, download a folder as a zip |
| Safe delete | Risk warning, Trash, restore |
| Packages | Install, list, uninstall, find unused, clean cache |
| Storage | Free space, largest folders, files over 5 MB |
| Terminal | Full screen, extra keys, zoom, paste, quick commands |
| Run | Start a Node, Python or HTML project in one tap |
| GitHub | Sign in with a code, create repos, add files, clone, push |

## Requirements

- Android phone with [Termux](https://github.com/termux/termux-app)
- A modern browser such as Chrome
- Internet for installing packages and for GitHub

## Installation

```sh
pkg update
pkg install -y git
git clone https://github.com/HYDRA-TERMUX/termux-manager.git
cd termux-manager
bash install.sh
```

To reach your phone storage, run this once:

```sh
termux-setup-storage
```

## Usage

```sh
tmx
```

The browser opens automatically. Press `Ctrl+C` in Termux to stop.

| Command | Meaning |
|---|---|
| `tmx` | Start and open the browser |
| `tmx --no-open` | Start and only print the link |
| `TMX_PORT=9000 tmx` | Use another port |

### Terminal

Tap **Terminal** to go full screen. The two rows of keys work like the Termux extra keys.
`CTRL` and `ALT` apply to the next key you type. **Back** returns to the app.

One shell is shared by all browser tabs, and it closes when `tmx` stops.

### Run button

Open a project folder and tap **Run**. It looks for `package.json`, `server.js`,
`main.py`, `app.py` or `index.html`.

## GitHub

1. Open the **GitHub** tab. Tap **Install** if `git` and `gh` are missing.
2. Tap **Get sign-in code**.
3. Copy the code, tap **Open GitHub**, paste it and authorize.

No password is typed into this app.

- **New repository** creates a private or public repo.
- **Add files** uploads files or a project zip as one commit.
- **Clone to phone** downloads a repo into your home folder.
- **Push to GitHub** (in Files) publishes the open project folder.

## Update and uninstall

Update:

```sh
cd termux-manager && git pull && bash install.sh
```

Uninstall:

```sh
rm -rf "$PREFIX/bin/tmx" "$PREFIX/lib/tmx"
```

If you turned on usage tracking, also delete the `.tmx_hook.sh` line from `~/.bashrc`.

## Troubleshooting

| Problem | Fix |
|---|---|
| Browser does not open | Open the printed link. Allow Termux to "Display over other apps". |
| "Port is busy" | Stop the old server, or use another port. |
| "Open the link shown in Termux" | The link changes on every start. Use the new one. |
| GitHub sign-in fails | Check the internet connection and get a new code. |

## Security

- The server listens on `127.0.0.1` only.
- A new secret link is created on every start.
- The link gives **full shell access**. Never share it.
- Possible password and key files are flagged before a GitHub upload.

## Project layout

```
termux_manager.py   server and web interface
install.sh          installs the tmx command
static/             xterm.js terminal library (MIT, see static/LICENSE-xterm)
```

## Notes

"Unused" packages are detected from commands typed in Bash after you turn on usage
tracking. Check before uninstalling. Zip extract and zip download skip `node_modules`.
