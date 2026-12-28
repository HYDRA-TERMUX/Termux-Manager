<div align="center">

# Termux Manager

**Your Termux in the browser.**

Files, packages, storage, a full screen terminal and GitHub, all on your own phone.

![Platform](https://img.shields.io/badge/platform-Android%20%7C%20Termux-3DDC84)
![Python](https://img.shields.io/badge/python-3-3776AB)
![Interface](https://img.shields.io/badge/interface-web-3B82F6)

[Features](#features) • [Screenshots](#screenshots) • [Installation](#installation) • [Usage](#usage) • [GitHub](#github) • [Troubleshooting](#troubleshooting)

</div>

---

## About

Termux Manager turns common Termux tasks into taps. Type `tmx`, and a local web app
opens in your browser. Changes you make there happen directly in Termux.

## Features

| Area | What you can do |
|---|---|
| 📁 **Files** | Browse, search, create, edit, rename, copy, move, upload, download |
| 🗜️ **Zip** | Extract a zip, or download a folder as a zip |
| 🛡️ **Safe delete** | Risk warning, Trash and restore |
| 📦 **Packages** | Install, list, uninstall, find unused, clean cache |
| 💾 **Storage** | Free space, largest items, files over 5 MB |
| 💻 **Terminal** | Full screen, extra keys, zoom, paste, quick commands |
| ▶️ **Run** | Start a Node, Python or HTML project in one tap |
| 🐙 **GitHub** | Sign in with a code, create repos, upload files and folders, clone, push |

## Screenshots

| Files | Terminal |
|:---:|:---:|
| <img src="docs/screenshots/files.png" width="300" alt="File manager"> | <img src="docs/screenshots/terminal.png" width="300" alt="Full screen terminal"> |
| **Packages** | **Storage** |
| <img src="docs/screenshots/packages.png" width="300" alt="Package list"> | <img src="docs/screenshots/storage.png" width="300" alt="Storage overview"> |

<div align="center">
<b>GitHub</b><br>
<img src="docs/screenshots/github.png" width="300" alt="GitHub repositories">
</div>

## Requirements

- Android phone with [Termux](https://github.com/termux/termux-app)
- A modern browser such as Chrome
- Internet connection for installation, packages and GitHub

## Installation

```sh
pkg update
pkg install -y git
git clone https://github.com/HYDRA-TERMUX/Termux-Manager.git
cd Termux-Manager
bash install.sh
```

To manage your phone storage too, run this once and tap **Allow**:

```sh
termux-setup-storage
```

## Usage

```sh
tmx
```

The browser opens automatically. Press `Ctrl+C` in Termux to stop.

| Command | Description |
|---|---|
| `tmx` | Start and open the browser |
| `tmx --no-open` | Start and only print the link |
| `TMX_PORT=9000 tmx` | Use a different port |

### Files

Tap a folder to open it, or a text file to edit it (up to 1 MB). The **⋮** menu has
rename, copy, move, download, extract and delete.

Deleted items can go to **Trash** and be restored. Space is freed only after you empty it.

### Terminal

Tap **Terminal** to go full screen.

| Control | Action |
|---|---|
| Extra keys | `ESC` `TAB` `CTRL` `ALT`, arrows, `HOME` `END` `PGUP` `PGDN` |
| `CTRL` / `ALT` | Applies to the next key you type |
| **Commands** | Save and run your frequent commands |
| **A-** / **A+** | Change the text size |
| **Back** | Return to the app |

All browser tabs share one shell. It closes when `tmx` stops.

### Run a project

Open the project folder and tap **Run**. It looks for `package.json`, `server.js`,
`main.py`, `app.py` or `index.html`.

## GitHub

### Sign in

1. Open the **GitHub** tab. Tap **Install** if `git` or `gh` is missing.
2. Tap **Get sign-in code**.
3. Tap **Copy code**, then **Open GitHub**.
4. Paste the code and tap **Authorize**.

Your password is never typed into Termux Manager.

### Upload files and folders

1. Tap the upload arrow beside a repository.
2. Tap **Select files and folders**.
3. Tick what you need, then tap **Next** and **Upload**.

Folder structure is kept. `node_modules`, `.git` and empty folders are not uploaded.
You can also pick a project zip, which is extracted before upload.

Tap a repository name to clone it to your phone. In **Files**, **Push to GitHub**
publishes the open project folder.

## Update

```sh
cd Termux-Manager
git pull
bash install.sh
```

## Uninstall

```sh
rm -rf "$PREFIX/bin/tmx" "$PREFIX/lib/tmx"
```

If you turned on usage tracking, also remove the `.tmx_hook.sh` line from `~/.bashrc`.

## Troubleshooting

| Problem | Solution |
|---|---|
| Browser does not open | Open the printed link. Allow Termux to *Display over other apps*. |
| `Port is busy` | Stop the old server with `Ctrl+C`, or use another port. |
| `Open the link shown in Termux` | A new link is made on every start. Use the latest one. |
| Phone storage is not listed | Run `termux-setup-storage`, then restart `tmx`. |
| Folders cannot be selected | Use **Select files and folders**, not the Android file picker. |
| GitHub sign-in fails | Check your connection and request a new code. |

## Security

> [!WARNING]
> The link printed by `tmx` gives **full shell access** to your Termux. Never share it.

- The server listens on `127.0.0.1` only.
- A new secret token is created on every start.
- Likely password and key files are flagged before a GitHub upload. Still check what you upload.

## Project structure

```
Termux-Manager/
├── termux_manager.py   # server and web interface
├── install.sh          # installs the tmx command
├── static/             # xterm.js terminal library
└── docs/screenshots/   # images used in this README
```

## Good to know

- **Packages** means Termux packages, not Android apps.
- **Unused** packages are detected from commands typed in Bash after you turn on
  usage tracking. Check before uninstalling.

## Credits

The terminal uses [xterm.js](https://github.com/xtermjs/xterm.js), MIT licensed.
See [`static/LICENSE-xterm`](static/LICENSE-xterm).

---

<div align="center">

Made by [HYDRA-TERMUX](https://github.com/HYDRA-TERMUX)

If this project helps you, give it a ⭐

</div>
