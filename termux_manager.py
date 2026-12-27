#!/usr/bin/env python3
"""Termux Manager: manage Termux files and packages in your phone's browser.
Run: python termux_manager.py      Stop: Ctrl+C
"""
import base64, fcntl, json, os, pty, re, secrets, shutil, signal, struct, subprocess, sys
import tempfile, termios, threading, time, zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote

HOME = os.path.realpath(os.path.expanduser("~"))
PREFIX = os.path.realpath(os.environ.get("PREFIX", "/data/data/com.termux/files/usr"))
SD = os.path.realpath("/sdcard")
PORT = int(os.environ.get("TMX_PORT", "8765"))
TOKEN = secrets.token_urlsafe(24)
USAGE_LOG = os.path.join(HOME, ".tmx_usage.log")
HOOK_FILE = os.path.join(HOME, ".tmx_hook.sh")
BASHRC = os.path.join(HOME, ".bashrc")
TRASH = ".tmx_trash"

ROOTS = {"Home": HOME}
if os.path.isdir(PREFIX):
    ROOTS["System (usr)"] = PREFIX
if os.access(SD, os.R_OK):
    ROOTS["Phone storage"] = SD

PROTECTED_PKGS = {"apt", "bash", "coreutils", "dpkg", "libc++", "python", "termux-am",
                  "termux-exec", "termux-keyring", "termux-tools", "openssl", "libcurl", "gpgv"}

HOOK = r'''# Termux Manager: command usage tracker
__tmx_log() {
  local line n c
  line=$(HISTTIMEFORMAT= history 1)
  read -r n c _ <<< "$line"
  if [ -n "$__tmx_last" ] && [ "$n" != "$__tmx_last" ] && [ -n "$c" ]; then
    printf '%s %s\n' "$(date +%s)" "${c##*/}" >> "$HOME/.tmx_usage.log"
  fi
  __tmx_last="${n:-0}"
}
case "$PROMPT_COMMAND" in *__tmx_log*) ;; *) PROMPT_COMMAND="__tmx_log${PROMPT_COMMAND:+;$PROMPT_COMMAND}" ;; esac
'''
HOOK_LINE = '[ -f "$HOME/.tmx_hook.sh" ] && . "$HOME/.tmx_hook.sh"'


class Err(Exception):
    pass


def inside(p, base):
    return p == base or p.startswith(base.rstrip("/") + "/")


def safe(path, follow=True):
    """Make sure the path stays inside an allowed folder."""
    if not path or not os.path.isabs(path):
        raise Err("Invalid path")
    path = os.path.normpath(path)
    if follow or path in ROOTS.values():
        real = os.path.realpath(path)
    else:
        real = os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))
    if not any(inside(real, r) for r in ROOTS.values()):
        raise Err("Access to this location is not allowed")
    return real


def tree_size(path):
    total, count = 0, 0
    try:
        st = os.lstat(path)
    except OSError:
        return 0, 0
    if not os.path.isdir(path) or os.path.islink(path):
        return st.st_size, 1
    for root, dirs, files in os.walk(path, onerror=lambda e: None):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
                count += 1
            except OSError:
                pass
    return total, count


def risk(path):
    """(level, reason). level: blocked / high / medium / low"""
    critical = list(ROOTS.values()) + [PREFIX + "/" + d for d in
                                       ("bin", "lib", "etc", "var", "share", "libexec", "include")]
    critical.append(os.path.dirname(HOME))
    if path in critical or inside(HOME, path) or inside(PREFIX, path):
        return "blocked", "Termux needs this folder to work, so it is protected."
    if inside(path, PREFIX):
        return "high", "System file. Deleting it can break packages or Termux itself."
    name = os.path.basename(path)
    if name in (".bashrc", ".profile", ".bash_profile", ".zshrc", ".termux", ".ssh", ".gnupg", ".gitconfig", "storage"):
        return "high", "Important settings or key file."
    if SD in ROOTS.values() and path in [SD + "/" + d for d in ("DCIM", "Pictures", "Download", "Documents", "Android")]:
        return "high", "This is a main folder on your phone."
    if name.startswith("."):
        return "medium", "Hidden file. It may hold an app's settings."
    if os.path.isdir(path) and os.path.exists(os.path.join(path, ".git")):
        return "medium", "This folder is a git project."
    if os.path.isdir(path) and not os.path.islink(path) and os.listdir(path):
        return "medium", "Everything inside this folder will be removed."
    return "low", "Regular file. Low risk."


def list_dir(path):
    path = safe(path)
    items = []
    with os.scandir(path) as it:
        for e in it:
            try:
                st = e.stat(follow_symlinks=False)
                items.append({"name": e.name, "path": os.path.join(path, e.name), "dir": e.is_dir(),
                              "link": e.is_symlink(), "size": st.st_size, "mtime": int(st.st_mtime)})
            except OSError:
                pass
    items.sort(key=lambda i: (not i["dir"], i["name"].lower()))
    parent = os.path.dirname(path)
    if not any(inside(parent, r) for r in ROOTS.values()):
        parent = None
    return {"path": path, "parent": parent, "items": items}


def read_file(path):
    path = safe(path)
    if not os.path.isfile(path):
        raise Err("This is not a regular file")
    if os.path.getsize(path) > 1024 * 1024:
        raise Err("Files over 1 MB cannot be edited here. Download it instead.")
    with open(path, "rb") as f:
        data = f.read()
    try:
        if b"\0" in data:
            raise ValueError
        text = data.decode("utf-8")
    except ValueError:
        raise Err("This is not a text file. You can download it.")
    return {"path": path, "text": text.replace("\r\n", "\n"), "crlf": "\r\n" in text,
            "mtime": str(os.stat(path).st_mtime_ns)}


def save_file(d):
    path = safe(d["path"])
    if str(os.stat(path).st_mtime_ns) != d["mtime"]:
        raise Err("This file changed in Termux. Open it again.")
    text = d["text"].replace("\r\n", "\n")
    if d.get("crlf"):
        text = text.replace("\n", "\r\n")
    # write in place so permissions are kept
    with open(path, "wb") as f:
        f.write(text.encode("utf-8"))
    return {"mtime": str(os.stat(path).st_mtime_ns)}


def child(folder, name):
    if not name or "/" in name or name in (".", ".."):
        raise Err("Invalid name")
    return os.path.join(safe(folder), name)


def make(d):
    p = child(d["dir"], d["name"])
    if os.path.lexists(p):
        raise Err("That name already exists")
    if d.get("folder"):
        os.mkdir(p)
    else:
        open(p, "x").close()
    return {}


def rename(d):
    src = safe(d["path"], follow=False)
    if risk(src)[0] == "blocked":
        raise Err(risk(src)[1])
    dst = child(os.path.dirname(src), d["name"])
    if os.path.lexists(dst):
        raise Err("That name already exists")
    os.rename(src, dst)
    return {}


def paste(d):
    """Copy or move a file or folder into another folder."""
    src = safe(d["src"], follow=False)
    if d.get("move") and risk(src)[0] in ("blocked", "high"):
        raise Err("This item is protected and cannot be moved")
    dst = child(d["dir"], os.path.basename(src))
    if os.path.lexists(dst):
        raise Err("That name already exists here")
    if inside(dst, src):
        raise Err("A folder cannot be put inside itself")
    if d.get("move"):
        shutil.move(src, dst)
    elif os.path.isdir(src) and not os.path.islink(src):
        shutil.copytree(src, dst, symlinks=True)
    else:
        shutil.copy2(src, dst, follow_symlinks=False)
    return {}


def extract(d):
    path = safe(d["path"])
    dst = os.path.splitext(path)[0]
    if os.path.lexists(dst):
        raise Err("The folder " + os.path.basename(dst) + " already exists")
    os.mkdir(dst)
    try:
        unzip(path, dst)
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError) as e:
        shutil.rmtree(dst)
        raise Err("Cannot extract: %s" % e)
    return {}


def make_zip(path, out):
    """Zip a folder without node_modules and links."""
    total = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as z:
        for root, dirs, files in os.walk(path):
            dirs[:] = [x for x in dirs if x not in ("node_modules", "__pycache__")]
            for f in files:
                full = os.path.join(root, f)
                if os.path.islink(full) or not os.path.isfile(full):
                    continue
                total += os.path.getsize(full)
                if total > 500 * 1024 * 1024:
                    raise Err("This folder is over 500 MB")
                z.write(full, os.path.join(os.path.basename(path), os.path.relpath(full, path)))


def check_delete(path):
    path = safe(path, follow=False)
    level, why = risk(path)
    size, count = (0, 0) if level == "blocked" else tree_size(path)
    return {"path": path, "level": level, "why": why, "size": size, "count": count}


def trash_dirs():
    dirs = [os.path.join(HOME, TRASH)]
    if SD in ROOTS.values():
        dirs.append(os.path.join(SD, TRASH))
    return dirs


def delete(d):
    path = safe(d["path"], follow=False)
    level, why = risk(path)
    if level == "blocked":
        raise Err(why)
    if level == "high" and d.get("confirm") != "DELETE":
        raise Err("Type DELETE to confirm")
    if d.get("permanent") or any(inside(path, t) for t in trash_dirs()):
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.remove(path)
    else:
        base = trash_dirs()[-1] if SD in ROOTS.values() and inside(path, SD) else trash_dirs()[0]
        box = os.path.join(base, "%d_%s" % (time.time(), secrets.token_hex(3)))
        os.makedirs(box)
        with open(os.path.join(box, "meta.json"), "w") as f:
            json.dump({"from": path, "when": int(time.time())}, f)
        os.mkdir(os.path.join(box, "data"))
        shutil.move(path, os.path.join(box, "data", os.path.basename(path)))
    return {}


def trash_list():
    out = []
    for base in trash_dirs():
        if not os.path.isdir(base):
            continue
        for name in os.listdir(base):
            box = os.path.join(base, name)
            try:
                with open(os.path.join(box, "meta.json")) as f:
                    m = json.load(f)
                out.append({"box": box, "from": m["from"], "when": m["when"], "size": tree_size(box + "/data")[0]})
            except (OSError, ValueError, KeyError):
                pass
    return {"items": sorted(out, key=lambda x: -x["when"])}


def check_box(box):
    box = safe(box)
    if os.path.dirname(box) not in trash_dirs():
        raise Err("Invalid trash item")
    return box


def restore(d):
    box = check_box(d["box"])
    with open(os.path.join(box, "meta.json")) as f:
        dst = safe(json.load(f)["from"], follow=False)
    if os.path.lexists(dst):
        raise Err("A file with the same name is at the original location")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.move(os.path.join(box, "data", os.path.basename(dst)), dst)
    shutil.rmtree(box)
    return {}


def empty_trash(d):
    for item in trash_list()["items"]:
        shutil.rmtree(check_box(item["box"]))
    return {}


GIT_SETTINGS = [("url.https://github.com/.insteadOf", "git@github.com:"),
                ("url.https://github.com/.insteadOf", "ssh://git@github.com/"),
                ("credential.https://github.com.helper", ""),
                ("credential.https://github.com.helper", "!gh auth git-credential")]


def clean_env():
    env = dict(os.environ, DEBIAN_FRONTEND="noninteractive", LC_ALL="C", GIT_TERMINAL_PROMPT="0",
               GIT_CONFIG_COUNT=str(len(GIT_SETTINGS)))
    for i, (key, value) in enumerate(GIT_SETTINGS):
        env["GIT_CONFIG_KEY_%d" % i], env["GIT_CONFIG_VALUE_%d" % i] = key, value
    return env


def run(cmd, timeout=600):
    env = clean_env()
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                           timeout=timeout, stdin=subprocess.DEVNULL, text=True, errors="replace")
    except FileNotFoundError:
        raise Err(cmd[0] + " not found")
    return p.returncode, p.stdout


def usage():
    last = {}
    try:
        with open(USAGE_LOG, errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) == 2 and parts[0].isdigit():
                    last[parts[1]] = max(int(parts[0]), last.get(parts[1], 0))
    except OSError:
        pass
    return last


def tracking():
    try:
        with open(BASHRC, errors="replace") as f:
            if HOOK_LINE not in f.read():
                return None
        return int(os.path.getmtime(HOOK_FILE))
    except OSError:
        return None


def enable_tracking(d):
    if not tracking():
        with open(HOOK_FILE, "w") as f:
            f.write(HOOK)
        with open(BASHRC, "a") as f:
            f.write("\n" + HOOK_LINE + "\n")
    return {}


def package_commands():
    info = None
    for c in (PREFIX + "/var/lib/dpkg/info", "/var/lib/dpkg/info"):
        if os.path.isdir(c):
            info = c
            break
    cmds = {}
    if info:
        for fn in os.listdir(info):
            if fn.endswith(".list"):
                with open(os.path.join(info, fn), errors="replace") as f:
                    cmds[fn[:-5].split(":")[0]] = [os.path.basename(l) for l in f.read().splitlines()
                                                  if re.search(r"/(s?bin|games)/[^/]+$", l)]
    return cmds


def is_protected(name, essential, priority):
    return name in PROTECTED_PKGS or essential == "yes" or priority == "required"


def packages():
    fmt = "${Package}\t${Installed-Size}\t${Essential}\t${Priority}\t${db:Status-Abbrev}\t${binary:Summary}\n"
    code, out = run(["dpkg-query", "-W", "-f=" + fmt])
    if code:
        raise Err(out)
    manual = set(x.split(":")[0] for x in run(["apt-mark", "showmanual"])[1].split())
    cmds, last, out_list = package_commands(), usage(), []
    for line in out.splitlines():
        p = line.split("\t")
        if len(p) < 6 or not p[4].startswith("ii"):
            continue
        name = p[0].split(":")[0]
        mine = cmds.get(name, [])
        out_list.append({"name": name, "size": int(p[1] or 0) * 1024, "desc": p[5],
                         "manual": name in manual, "protected": is_protected(name, p[2], p[3]),
                         "commands": len(mine), "last": max([last.get(c, 0) for c in mine] or [0])})
    return {"items": out_list, "tracking": tracking()}


def pkg_name(name):
    if not re.fullmatch(r"[a-z0-9][a-z0-9+.\-]*", name or ""):
        raise Err("Invalid package name")
    return name


def pkg_check(name):
    name = pkg_name(name)
    code, out = run(["apt-get", "-s", "remove", name])
    if code:
        raise Err(out[-800:])
    removed = [l.split()[1].split(":")[0] for l in out.splitlines() if l.startswith("Remv ")]
    protected = {p["name"] for p in packages()["items"] if p["protected"]}
    return {"removed": removed, "blocked": sorted(protected.intersection(removed))}


def pkg_remove(d):
    info = pkg_check(d["name"])
    if info["blocked"]:
        raise Err("This would remove essential packages: " + ", ".join(info["blocked"]))
    if info["removed"] != d.get("expected"):
        raise Err("The list changed. Try again.")
    code, out = run(["apt-get", "remove", "-y", pkg_name(d["name"])])
    if code:
        raise Err(out[-800:])
    return {"log": out[-1500:]}


def pkg_install(d):
    code, out = run(["apt-get", "install", "-y", "--no-remove", pkg_name(d.get("name", "").strip())], timeout=900)
    if code:
        raise Err(out.strip()[-600:])
    return {}


def clean_cache(d):
    code, out = run(["apt-get", "clean"])
    if code:
        raise Err(out[-800:])
    return {}


def storage(path):
    path = safe(path)
    disk = shutil.disk_usage(path)
    folders, big = [], []
    for e in os.scandir(path):
        folders.append({"name": e.name, "path": e.path, "size": tree_size(e.path)[0],
                        "dir": e.is_dir(follow_symlinks=False)})
    for root, dirs, files in os.walk(path, onerror=lambda e: None):
        for f in files:
            p = os.path.join(root, f)
            try:
                if not os.path.islink(p) and os.path.getsize(p) > 5 * 1024 * 1024:
                    big.append({"path": p, "size": os.path.getsize(p)})
            except OSError:
                pass
    return {"total": disk.total, "free": disk.free,
            "folders": sorted(folders, key=lambda x: -x["size"])[:30],
            "big": sorted(big, key=lambda x: -x["size"])[:30]}


class Terminal:
    """One shell on a pseudo-terminal, shared by every browser tab."""
    LIMIT = 200000

    def __init__(self):
        self.cond = threading.Condition()
        self.fd = self.pid = None
        self.buf, self.start, self.alive, self.id = bytearray(), 0, False, 0

    def open(self, cwd):
        with self.cond:
            if self.alive:
                return
            shell = shutil.which("bash") or "/bin/sh"
            env = dict(os.environ, TERM="xterm-256color")
            pid, fd = pty.fork()
            if pid == 0:
                try:
                    os.chdir(cwd)
                    os.execve(shell, [shell, "-i"], env)
                finally:
                    os._exit(127)
            self.pid, self.fd, self.alive = pid, fd, True
            self.buf, self.start = bytearray(), 0
            self.id += 1
            threading.Thread(target=self.pump, args=(fd, pid), daemon=True).start()

    def pump(self, fd, pid):
        while True:
            try:
                data = os.read(fd, 4096)
            except OSError:
                data = b""
            with self.cond:
                if data:
                    self.buf += data
                    extra = len(self.buf) - self.LIMIT
                    if extra > 0:
                        del self.buf[:extra]
                        self.start += extra
                else:
                    self.alive = False
                    os.close(fd)
                    os.waitpid(pid, 0)
                self.cond.notify_all()
            if not data:
                return

    def read(self, pos, ident):
        with self.cond:
            if ident != self.id:
                pos = 0
            self.cond.wait_for(lambda: self.start + len(self.buf) > pos or not self.alive, timeout=20)
            data = bytes(self.buf[max(0, pos - self.start):])
            return {"id": self.id, "data": base64.b64encode(data).decode(),
                    "pos": self.start + len(self.buf), "alive": self.alive}

    def write(self, text):
        data = text.encode()
        while data and self.alive:
            data = data[os.write(self.fd, data):]

    def resize(self, rows, cols):
        if self.alive:
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


TERM = Terminal()


def term_open(d):
    TERM.open(safe(d.get("cwd") or HOME))
    TERM.resize(int(d["rows"]), int(d["cols"]))
    return {}


def term_input(d):
    TERM.write(d["text"])
    return {}


IGNORE = ["node_modules/", "__pycache__/", ".env", ".tmx_*"]
SECRET = re.compile(r"(^|/)(\.env(\.(?!example$)[^/]*)?|id_rsa|id_ed25519|\.npmrc|\.netrc|credentials\.json|"
                    r"[^/]*\.(pem|key|jks|keystore))$")


def git(path, *args):
    code, out = run(["git", "-C", path] + list(args), timeout=300)
    if code:
        raise Err(out.strip()[-600:])
    return out


def git_check(path):
    path = safe(path)
    if not os.path.isdir(path) or path in ROOTS.values() or inside(HOME, path) or inside(path, PREFIX):
        raise Err("Open your project folder first. Home and system folders cannot be uploaded.")
    if not shutil.which("git") or not shutil.which("gh"):
        raise Err("Open the Terminal tab and run: pkg install git gh")
    if run(["gh", "auth", "status"])[0]:
        raise Err("Open the Terminal tab and run: gh auth login")
    remote, extra = "", []
    with tempfile.TemporaryDirectory() as tmp:
        if os.path.isdir(os.path.join(path, ".git")):
            base = ["git", "-C", path]
            code, out = run(base + ["remote", "get-url", "origin"])
            remote = "" if code else out.strip()
        else:
            # list files through a throwaway repository, so checking changes nothing
            run(["git", "init", "-q", "--bare", tmp])
            base = ["git", "-C", path, "--git-dir=" + tmp, "--work-tree=" + path]
        if not os.path.exists(os.path.join(path, ".gitignore")):
            extra = [a for p in IGNORE for a in ("-x", p)]
        code, out = run(base + ["ls-files", "-z", "-c", "-o", "--exclude-standard"] + extra)
    if code:
        raise Err(out.strip()[-600:])
    files = sorted(set(f for f in out.split("\0") if f))
    if not files:
        raise Err("There are no files to upload")
    big = [f for f in files if os.path.isfile(os.path.join(path, f))
           and os.path.getsize(os.path.join(path, f)) > 100 * 1024 * 1024]
    if big:
        raise Err("GitHub rejects files over 100 MB: " + ", ".join(big[:5]))
    return {"path": path, "remote": remote, "count": len(files), "files": files[:100],
            "secrets": [f for f in files if SECRET.search(f)]}


def git_upload(d):
    info = git_check(d["path"])
    path = info["path"]
    if info["secrets"] and not d.get("secrets_ok"):
        raise Err("Private files found: " + ", ".join(info["secrets"][:5]))
    name = d.get("name", "")
    if not info["remote"] and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,99}", name):
        raise Err("Use only letters, numbers, dot, dash and underscore in the name")
    if not os.path.isdir(os.path.join(path, ".git")):
        git(path, "init", "-q")
        git(path, "symbolic-ref", "HEAD", "refs/heads/main")
    ignore = os.path.join(path, ".gitignore")
    if not os.path.exists(ignore):
        with open(ignore, "w") as f:
            f.write("\n".join(IGNORE) + "\n")
    if run(["git", "-C", path, "config", "user.email"])[0]:
        code, out = run(["gh", "api", "user"])
        if code:
            raise Err(out[-600:])
        user = json.loads(out)
        git(path, "config", "user.name", user["login"])
        git(path, "config", "user.email", "%s+%s@users.noreply.github.com" % (user["id"], user["login"]))
    git(path, "add", "-A")
    if git(path, "status", "--porcelain").strip():
        git(path, "commit", "-q", "-m", d.get("message") or "Update")
    if info["remote"]:
        git(path, "push", "-u", "origin", "HEAD")
    else:
        flag = "--public" if d.get("public") else "--private"
        code, out = run(["gh", "repo", "create", name, flag, "--source=" + path, "--remote=origin", "--push"])
        if code:
            raise Err(out.strip()[-600:])
    return {"remote": git(path, "remote", "get-url", "origin").strip()}


STAGE = os.path.join(HOME, ".tmx_stage")


def gh(*args, timeout=300):
    code, out = run(["gh"] + list(args), timeout=timeout)
    if code:
        raise Err(out.strip()[-600:])
    return out


def gh_ready():
    return bool(shutil.which("git") and shutil.which("gh")) and run(["gh", "auth", "status"])[0] == 0


def repo_id(name):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+", name or ""):
        raise Err("Invalid repository name")
    return name


def gh_repos():
    if not gh_ready():
        return {"ready": False, "installed": bool(shutil.which("git") and shutil.which("gh")), "items": []}
    out = gh("repo", "list", "--limit", "100", "--json", "nameWithOwner,visibility,updatedAt,url")
    return {"ready": True, "user": json.loads(gh("api", "user"))["login"], "items": json.loads(out)}


LOGIN = {"proc": None, "code": "", "log": ""}


def watch_login(proc):
    for line in proc.stdout:
        LOGIN["log"] = (LOGIN["log"] + line)[-600:]
        found = re.search(r"\b[A-Z0-9]{4}-[A-Z0-9]{4}\b", line)
        if found:
            LOGIN["code"] = found.group()
    proc.wait()


def gh_login(d):
    """Start GitHub's device sign-in and return the one-time code."""
    proc = LOGIN["proc"]
    if not (proc and proc.poll() is None and LOGIN["code"]):
        if proc and proc.poll() is None:
            proc.kill()
        proc = subprocess.Popen(["gh", "auth", "login", "--hostname", "github.com", "--git-protocol", "https", "--web"],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, errors="replace", env=dict(clean_env(), GH_BROWSER="true"))
        LOGIN.update(proc=proc, code="", log="")
        threading.Thread(target=watch_login, args=(proc,), daemon=True).start()
    for _ in range(150):
        if LOGIN["code"]:
            return {"code": LOGIN["code"]}
        if proc.poll() is not None:
            break
        time.sleep(0.1)
    raise Err(LOGIN["log"].strip() or "GitHub did not send a code. Check your internet connection.")


def gh_login_state():
    proc = LOGIN["proc"]
    code = proc.poll() if proc else None
    return {"done": code == 0, "error": "" if code in (None, 0) else LOGIN["log"].strip()}


def gh_logout(d):
    user = json.loads(gh("api", "user"))["login"]
    gh("auth", "logout", "--hostname", "github.com", "--user", user)
    return {}


def gh_create(d):
    name = d.get("name", "")
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,99}", name):
        raise Err("Use only letters, numbers, dot, dash and underscore in the name")
    gh("repo", "create", name, "--public" if d.get("public") else "--private", "--add-readme")
    return {}


def gh_clone(d):
    repo = repo_id(d["repo"])
    dst = os.path.join(HOME, repo.split("/")[1])
    if os.path.lexists(dst):
        raise Err(dst + " already exists")
    gh("repo", "clone", repo, dst)
    return {"path": dst}


def gh_stage(d):
    os.makedirs(STAGE, exist_ok=True)
    return {"dir": tempfile.mkdtemp(dir=STAGE)}


def unzip(archive, dest):
    """Extract a project zip, without node_modules, .git or paths that leave dest."""
    with zipfile.ZipFile(archive) as z:
        items = [i for i in z.infolist() if not i.is_dir()
                 and not {"..", ".git", "node_modules", "__pycache__"} & set(i.filename.split("/"))
                 and not i.filename.startswith("/")]
        if sum(i.file_size for i in items) > 500 * 1024 * 1024:
            raise Err("The zip is over 500 MB when extracted")
        # drop the single wrapper folder that most project zips have
        tops = {i.filename.split("/")[0] for i in items}
        cut = len(tops) == 1 and all("/" in i.filename for i in items)
        for i in items:
            name = i.filename.split("/", 1)[1] if cut else i.filename
            target = os.path.join(dest, name)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with z.open(i) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)


def gh_push(d):
    """Add the staged files to a repository as one commit."""
    repo = repo_id(d["repo"])
    stage = safe(d["dir"])
    if os.path.dirname(stage) != STAGE:
        raise Err("Invalid upload")
    folder = d.get("folder", "").strip("/")
    if set(folder.split("/")) & {"..", ".git"}:
        raise Err("Invalid folder")
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "src")
        os.mkdir(src)
        for name in os.listdir(stage):
            path = os.path.join(stage, name)
            if d.get("unzip") and name.lower().endswith(".zip"):
                unzip(path, src)
            else:
                shutil.copy(path, os.path.join(src, name))
        files = [os.path.relpath(os.path.join(r, f), src) for r, _, fs in os.walk(src) for f in fs]
        secrets_found = [f for f in files if SECRET.search(f)]
        if secrets_found and not d.get("secrets_ok"):
            return {"secrets": secrets_found}
        work = os.path.join(tmp, "work")
        gh("repo", "clone", repo, work, "--", "--depth", "1")
        dest = os.path.join(work, folder)
        # a link inside the repository must not send files outside it
        for r, _, fs in os.walk(src):
            for f in fs:
                target = os.path.join(dest, os.path.relpath(os.path.join(r, f), src))
                if not inside(os.path.realpath(target), os.path.realpath(work)):
                    raise Err("The repository has a link that points outside it")
                os.makedirs(os.path.dirname(target), exist_ok=True)
                shutil.copyfile(os.path.join(r, f), target)
        if run(["git", "-C", work, "config", "user.email"])[0]:
            user = json.loads(gh("api", "user"))
            git(work, "config", "user.name", user["login"])
            git(work, "config", "user.email", "%s+%s@users.noreply.github.com" % (user["id"], user["login"]))
        git(work, "add", "-A")
        changed = git(work, "status", "--porcelain").strip()
        if changed:
            git(work, "commit", "-q", "-m", d.get("message") or "Add files")
            git(work, "push", "-q", "origin", "HEAD")
    shutil.rmtree(stage)
    return {"count": len(changed.splitlines())}


PAGE = r'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><meta name="theme-color" content="#0d1117">
<title>Termux Manager</title><style>
:root{--bg:#0d1117;--panel:#161b22;--line:#262d37;--text:#e6edf3;--dim:#8b949e;--accent:#3b82f6;--red:#f85149;--amber:#d29922;--green:#3fb950}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.4 system-ui,Roboto,sans-serif;padding-bottom:80px}
svg{width:20px;height:20px;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round;flex:none}
button,select,input,textarea{font:inherit;color:inherit}
button{display:inline-flex;align-items:center;justify-content:center;gap:6px;background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:8px 12px;cursor:pointer;white-space:nowrap}
button.primary{background:var(--accent);border-color:var(--accent)}button.danger{color:var(--red)}button.ghost{background:none;border:0;padding:8px}
button:disabled{opacity:.35}
input,select{background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:9px 12px;width:100%;min-width:0}
header{position:sticky;top:0;z-index:3;background:var(--panel);border-bottom:1px solid var(--line);padding:12px 14px}
.title{display:flex;align-items:center;gap:10px;font-weight:600;font-size:17px}.title svg{color:var(--green)}
.title small{margin-left:auto;font-weight:400}
small{color:var(--dim);font-size:12.5px}
.bar.wrap{flex-wrap:wrap}.bar{display:flex;gap:8px;margin-top:10px;overflow-x:auto;align-items:center;scrollbar-width:none}
.crumbs button{border:0;background:none;padding:2px 4px;color:var(--accent)}.crumbs{gap:2px;margin-top:8px}
main{max-width:860px;margin:auto;padding:12px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:14px;overflow:hidden;margin-bottom:14px}
.row{display:flex;align-items:center;gap:12px;padding:11px 12px;border-bottom:1px solid var(--line)}.row:last-child{border:0}
.grow{flex:1;min-width:0;cursor:pointer}.name{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.sub{display:block;color:var(--dim);font-size:12.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.ic{width:38px;height:38px;border-radius:10px;display:grid;place-items:center;background:#21262d;color:var(--dim);flex:none}
.ic.folder{color:#58a6ff;background:#13233a}.ic.code{color:var(--green);background:#12261a}.ic.pkg{color:#bc8cff;background:#221a35}.ic.media{color:var(--amber);background:#2b2111}
h4{margin:4px 4px 8px;font-size:12px;letter-spacing:.08em;text-transform:uppercase;color:var(--dim)}
.empty{padding:40px 16px;text-align:center;color:var(--dim)}
.meter{height:8px;background:var(--line);border-radius:9px;overflow:hidden;margin:10px 0 6px}.meter i{display:block;height:100%;background:var(--accent)}
.pad{padding:14px}
nav{position:fixed;left:0;right:0;bottom:0;z-index:3;display:flex;background:var(--panel);border-top:1px solid var(--line);padding:6px 4px calc(6px + env(safe-area-inset-bottom))}
nav button{flex:1;min-width:0;padding:6px 0;flex-direction:column;gap:3px;background:none;border:0;color:var(--dim);font-size:12px}nav button.on{color:var(--accent)}
.chip{border-radius:99px;padding:5px 14px;font-size:13.5px}.chip.on{background:var(--accent);border-color:var(--accent)}
dialog{background:var(--panel);color:var(--text);border:1px solid var(--line);border-radius:16px;width:min(94vw,820px);max-height:92vh;padding:18px}
dialog::backdrop{background:#000a}dialog h3{margin:0 0 8px;font-size:17px;overflow-wrap:anywhere}dialog p{margin:8px 0;overflow-wrap:anywhere}
.actions{display:flex;gap:8px;justify-content:flex-end;flex-wrap:wrap;margin-top:14px}
.menu button{width:100%;justify-content:flex-start;margin-top:8px;padding:12px}
textarea{width:100%;height:62vh;background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:10px;font:13px/1.5 ui-monospace,monospace;white-space:pre}
.high,.blocked{color:var(--red)}.medium{color:var(--amber)}.low{color:var(--green)}
#toast{position:fixed;left:50%;transform:translateX(-50%);bottom:90px;background:#21262d;border:1px solid var(--line);border-radius:10px;padding:10px 16px;z-index:9;width:max-content;max-width:92vw;max-height:45vh;overflow:auto;overflow-wrap:anywhere}
#toast:empty{display:none}
body.term{padding:0;overflow:hidden}.term header,.term nav{display:none}.term #list{max-width:none;padding:0}
#screen{position:fixed;left:0;right:0;top:0;height:100dvh;display:flex;flex-direction:column;background:#000}
#xt{flex:1;min-height:0;padding:2px 4px}
.tbar{display:flex;gap:4px;padding:4px;background:#111;overflow-x:auto}.tbar button{padding:5px 10px;font-size:13px}
.keys{display:grid;grid-template-columns:repeat(7,1fr);background:#111;padding-bottom:env(safe-area-inset-bottom)}
.keys button{background:none;border:0;border-radius:0;padding:10px 0;font:13px ui-monospace,monospace;min-width:0}
</style><link rel="stylesheet" href="/static/xterm.css"><script src="/static/xterm.js"></script><script src="/static/addon-fit.js"></script></head><body>
<header><div class="title" id="title"></div><div id="tools"></div></header>
<main id="list"></main><nav id="tabs"></nav><dialog id="dlg"></dialog><div id="toast"></div><input type="file" id="up" multiple hidden><input type="file" id="ghup" multiple hidden>
<script>
const $=id=>document.getElementById(id);
const P={folder:"M3 6h6l2 2h10v11H3z",file:"M6 3h8l4 4v14H6zM14 3v5h4",code:"M8 8l-4 4 4 4M16 8l4 4-4 4",box:"M12 3l8 4v10l-8 4-8-4V7zM4 7l8 4 8-4M12 11v10",
disk:"M4 5h16v14H4zM4 14h16M8 17h.01",trash:"M5 7h14M10 7V4h4v3M7 7l1 13h8l1-13",up:"M12 19V5M6 11l6-6 6 6",plus:"M12 5v14M5 12h14",
upload:"M12 16V4M7 9l5-5 5 5M4 20h16",refresh:"M20 11a8 8 0 1 0-2 7M20 4v7h-7",more:"M12 5h.01M12 12h.01M12 19h.01",term:"M4 5h16v14H4zM8 10l3 2-3 2M13 15h4",
edit:"M4 20h4L19 9l-4-4L4 16z",down:"M12 4v12M7 11l5 5 5-5M4 20h16",image:"M4 5h16v14H4zM4 16l5-5 4 4 3-3 4 4"};
function icon(n){const s=document.createElementNS("http://www.w3.org/2000/svg","svg"),p=document.createElementNS(s.namespaceURI,"path");
 s.setAttribute("viewBox","0 0 24 24");p.setAttribute("d",P[n]);s.append(p);return s}
function el(tag,props,...kids){const e=Object.assign(document.createElement(tag),props||{});e.append(...kids.filter(k=>k!=null));return e}
const fail=e=>toast(e.message||e);
const run=f=>Promise.resolve().then(f).catch(fail);
function btn(text,fn,cls,ic){return el("button",{className:cls||"",onclick:()=>run(fn),ariaLabel:text||ic},ic?icon(ic):null,text||null)}
let timer;function toast(m){$("toast").textContent=m;clearTimeout(timer);timer=setTimeout(()=>$("toast").textContent="",4000)}
const sz=n=>{const u=["B","KB","MB","GB","TB"];let i=0;while(n>=1024&&i<4){n/=1024;i++}return n.toFixed(i?1:0)+" "+u[i]};
const day=t=>new Date(t*1000).toLocaleDateString("en-GB",{day:"2-digit",month:"short",year:"numeric"});
async function api(url,body){
 const o=body===undefined?{}:{method:"POST",headers:{"X-TMX":"1"},body:JSON.stringify(body)};
 const r=await fetch(url,o).catch(()=>{throw new Error("Server is not running. Start it again in Termux.")});
 const j=await r.json();if(!r.ok)throw new Error(j.error);return j}
const q=encodeURIComponent;
let ROOTS={},cwd="",tab="files",pk=null,dirty=false,hidden=false,find="",listing=null;

function dialog(...kids){const d=$("dlg");d.replaceChildren(...kids.filter(k=>k!=null));if(!d.open)d.showModal()}
const close=()=>{dirty=false;$("dlg").close()};
const actions=(...k)=>el("div",{className:"actions"},...k);
function ask(title,text,ok,cls,value){return new Promise(done=>{
 const i=value===undefined?null:el("input",{value});const end=v=>{d.close();d.remove();done(v)};
 const d=el("dialog",{oncancel:()=>end(null)},el("h3",{textContent:title}),text?el("p",{textContent:text}):null,i,
  actions(btn("Cancel",()=>end(null)),btn(ok,()=>end(i?i.value.trim():true),cls||"primary")));
 document.body.append(d);d.showModal();if(i)i.select()})}
async function leave(){if(!dirty||await ask("Discard changes?","Your edits have not been saved.","Discard","danger"))close()}
$("dlg").addEventListener("cancel",e=>{e.preventDefault();run(leave)});

function row(ic,kind,title,sub,onclick,...acts){
 return el("div",{className:"row"},el("div",{className:"ic "+kind},icon(ic)),
  el("div",{className:"grow",onclick:()=>onclick&&run(onclick)},el("span",{className:"name",textContent:title}),el("span",{className:"sub",textContent:sub})),...acts)}
const card=rows=>el("div",{className:"card"},...(rows.length?rows:[el("div",{className:"empty",textContent:"Nothing here"})]));
function screen(tools,content){$("tools").replaceChildren(...tools.filter(t=>t));$("list").replaceChildren(...content)}
const bar=(...k)=>el("div",{className:"bar"},...k);
const loading=t=>[el("div",{className:"empty",textContent:t||"Loading..."})];
function rootSelect(go){const s=el("select",{onchange:()=>run(()=>go(s.value))});
 for(const[n,p]of Object.entries(ROOTS))s.append(el("option",{value:p,textContent:n,selected:cwd===p||cwd.startsWith(p+"/")}));return s}
function kind(i){if(i.dir)return["folder","folder"];if(/\.(js|ts|py|sh|c|cpp|java|html|css|json|md|php|go|rs)$/i.test(i.name))return["code","code"];
 if(/\.(png|jpe?g|gif|webp|mp4|mkv|mp3|wav)$/i.test(i.name))return["image","media"];return["file",""]}
function crumbs(){const root=Object.entries(ROOTS).filter(([n,p])=>cwd===p||cwd.startsWith(p+"/")).pop();if(!root)return null;
 const out=[btn(root[0],()=>files(root[1]))];let path=root[1];
 for(const part of cwd.slice(root[1].length).split("/").filter(Boolean)){path+="/"+part;const p=path;out.push(el("small",{textContent:"/"}),btn(part,()=>files(p)))}
 const c=el("div",{className:"bar crumbs"},...out);requestAnimationFrame(()=>c.scrollLeft=c.scrollWidth);return c}

async function files(path){
 const d=await api("/api/list?path="+q(path||cwd));if(d.path!==cwd)find="";cwd=d.path;listing=d;if(tab==="files")drawFiles()}
function drawList(){
 const items=listing.items.filter(i=>(hidden||!i.name.startsWith("."))&&i.name.toLowerCase().includes(find));
 $("list").replaceChildren(card(items.map(i=>{const[ic,k]=kind(i);
  return row(ic,k,i.name+(i.link?" (link)":""),(i.dir?"Folder":sz(i.size))+"  ·  "+day(i.mtime),()=>i.dir?files(i.path):edit(i.path),btn("",()=>menu(i),"ghost","more"))})))}
function drawFiles(){
 const s=el("input",{type:"search",placeholder:"Search this folder",value:find,oninput:()=>{find=s.value.toLowerCase();drawList()}});
 const up=btn("",()=>files(listing.parent),"","up");up.disabled=!listing.parent;
 const pasteBar=clip?el("div",{className:"bar"},btn((clip.move?"Move ":"Copy ")+clip.name.slice(0,18)+" here",async()=>{await api("/api/paste",{src:clip.src,dir:cwd,move:clip.move});clip=null;toast("Done");await files()},"primary"),btn("Cancel",()=>{clip=null;drawFiles()})):null;
 screen([crumbs(),pasteBar,bar(up,rootSelect(files),btn("",()=>files(),"","refresh")),bar(s),
  el("div",{className:"bar wrap"},btn("Upload",()=>$("up").click(),"primary","upload"),btn("File",()=>create(false),"","plus"),btn("Folder",()=>create(true),"","plus"),btn("Run",runProject,"","term"),btn("Push to GitHub",github,"","up"),
   btn(hidden?"Hide dotfiles":"Show dotfiles",()=>{hidden=!hidden;drawFiles()}))],[]);drawList()}
async function create(folder){const name=await ask(folder?"New folder":"New file","","Create","primary","");if(!name)return;await api("/api/make",{dir:cwd,name,folder});await files()}
let clip=null;
function menu(i){
 dialog(el("h3",{textContent:i.name}),el("div",{className:"menu"},
  btn("Rename",async()=>{close();const name=await ask("Rename","","Rename","primary",i.name);if(!name)return;await api("/api/rename",{path:i.path,name});await files()},"","edit"),
  btn(i.dir?"Download as zip":"Download",()=>{location.href=(i.dir?"/api/zip?path=":"/api/download?path=")+q(i.path);close()},"","down"),
  !i.dir&&/\.zip$/i.test(i.name)?btn("Extract",async()=>{close();await api("/api/extract",{path:i.path});toast("Extracted");await files()},"","folder"):null,
  btn("Copy",()=>{clip={src:i.path,name:i.name,move:false};close();drawFiles()},"","file"),
  btn("Move",()=>{clip={src:i.path,name:i.name,move:true};close();drawFiles()},"","folder"),
  btn("Delete",()=>askDelete(i.path,files),"danger","trash")),actions(btn("Close",close)))}
async function edit(path){
 const f=await api("/api/read?path="+q(path));const t=el("textarea",{value:f.text,spellcheck:false,oninput:()=>dirty=true});
 dialog(el("h3",{textContent:f.path.split("/").pop()}),t,actions(btn("Close",leave),
  btn("Save",async()=>{const r=await api("/api/save",{path:f.path,text:t.value,mtime:f.mtime,crlf:f.crlf});f.mtime=r.mtime;dirty=false;close();toast("Saved");await files()},"primary")))}
async function askDelete(path,after){
 const c=await api("/api/check?path="+q(path));const ok=c.level!=="blocked";
 const label={blocked:"Cannot be deleted",high:"High risk",medium:"Caution",low:"Low risk"}[c.level];
 const word=el("input",{placeholder:"Type DELETE to confirm",autocapitalize:"characters"});
 const go=async permanent=>{if(permanent&&!await ask("Delete permanently?","This cannot be undone.","Delete","danger"))return;
  await api("/api/delete",{path:c.path,permanent,confirm:word.value.trim()});close();toast(permanent?"Deleted":"Moved to Trash");await after()};
 dialog(el("h3",{textContent:label,className:c.level}),el("p",{textContent:c.why}),
  el("p",{},el("small",{textContent:c.path+(ok?"  ·  "+sz(c.size)+"  ·  "+c.count+" file(s)":"")})),
  c.level==="high"?word:null,actions(btn("Cancel",close),ok?btn("Delete forever",()=>go(true),"danger"):null,ok?btn("Move to Trash",()=>go(false),"primary"):null))}
$("up").onchange=async e=>{
 try{for(const f of e.target.files){
  const send=o=>fetch("/api/upload?dir="+q(cwd)+"&name="+q(f.name)+"&overwrite="+o,{method:"POST",headers:{"X-TMX":"1"},body:f});
  toast("Uploading "+f.name+"...");let r=await send(0);
  if(r.status===409){if(!await ask("Replace file?",f.name+" already exists.","Replace","danger"))continue;r=await send(1)}
  if(!r.ok)throw new Error((await r.json()).error);toast("Uploaded "+f.name)}}catch(x){fail(x)}
 e.target.value="";run(files)};

let filter="all",days=30,search="";
async function apps(){screen([],loading("Reading packages..."));pk=await api("/api/packages");if(tab==="apps")drawApps()}
function drawPk(){
 const now=Date.now()/1000,t=pk.tracking,enough=t&&now-t>=days*86400;
 let list=pk.items.filter(p=>p.name.includes(search));
 if(filter==="manual")list=list.filter(p=>p.manual);
 if(filter==="unused")list=enough?list.filter(p=>p.manual&&!p.protected&&p.commands&&now-p.last>days*86400):[];
 list.sort((a,b)=>b.size-a.size);
 let info=list.length+" packages  ·  "+sz(list.reduce((a,p)=>a+p.size,0));
 if(filter==="unused"&&!enough)info=t?"Still collecting usage: "+Math.floor((now-t)/86400)+" of "+days+" days.":"Turn on usage tracking to find unused packages.";
 $("list").replaceChildren(el("h4",{textContent:info}),card(list.map(p=>row("box","pkg",p.name,sz(p.size)+"  ·  "+(p.last?"Used "+day(p.last):p.desc),
  ()=>dialog(el("h3",{textContent:p.name}),el("p",{textContent:p.desc}),actions(btn("Close",close))),
  p.protected?el("small",{textContent:"System"}):btn("",()=>uninstall(p.name),"ghost danger","trash")))))}
function drawApps(){
 const chip=(k,n)=>btn(n,()=>{filter=k;drawApps()},"chip"+(filter===k?" on":""));
 const s=el("input",{type:"search",placeholder:"Search packages",value:search,oninput:()=>{search=s.value.toLowerCase();drawPk()}});
 const n=el("input",{type:"number",min:1,value:days,style:"width:90px",onchange:()=>{days=+n.value||30;drawPk()}});
 screen([bar(s),bar(chip("all","All"),chip("manual","Installed by me"),chip("unused","Unused"),filter==="unused"?n:null,filter==="unused"?el("small",{textContent:"days"}):null),
  bar(pk.tracking?null:btn("Track usage",async()=>{await api("/api/track",{});toast("Tracking on. Open a new Termux session.");await apps()}),
   btn("Install package",async()=>{const name=await ask("Install package","Type the exact name, for example: nodejs","Install","primary","");if(!name)return;
    toast("Installing "+name+"...");await api("/api/pkginstall",{name});toast("Installed "+name);await apps()},"primary","plus"),
   btn("Clean cache",async()=>{if(await ask("Clean package cache?","Removes downloaded .deb files.","Clean")){await api("/api/clean",{});toast("Cache cleared")}}))],[]);drawPk()}
async function uninstall(name){
 const c=await api("/api/pkgcheck?name="+q(name));const ok=!c.blocked.length;
 const go=btn("Uninstall",async()=>{go.disabled=true;go.textContent="Removing...";
  try{await api("/api/pkgremove",{name,expected:c.removed});toast("Removed "+name)}finally{close()}await apps()},"danger");
 dialog(el("h3",{textContent:ok?"Uninstall "+name+"?":"Cannot uninstall",className:ok?"":"blocked"}),
  el("p",{textContent:(ok?"This will remove: ":"This would remove essential packages: ")+(ok?c.removed:c.blocked).join(", ")}),actions(btn("Cancel",close),ok?go:null))}

async function store(path){
 screen([],loading("Calculating sizes..."));const p=path||cwd;const d=await api("/api/storage?path="+q(p));if(tab!=="store")return;cwd=p;
 const used=d.total-d.free;
 const item=x=>row(x.dir?"folder":"file",x.dir?"folder":"",x.name||x.path.split("/").pop(),sz(x.size)+(x.name?"":"  ·  "+x.path),x.dir?()=>store(x.path):null,
  btn("",()=>askDelete(x.path,()=>store()),"ghost danger","trash"));
 screen([bar(rootSelect(store),btn("",()=>store(),"","refresh"))],[
  el("div",{className:"card pad"},el("b",{textContent:sz(d.free)+" free"}),el("div",{className:"meter"},el("i",{style:"width:"+(100*used/d.total)+"%"})),
   el("small",{textContent:sz(used)+" used of "+sz(d.total)+"  ·  "+p})),
  el("h4",{textContent:"Largest items here"}),card(d.folders.map(item)),el("h4",{textContent:"Files over 5 MB"}),card(d.big.map(item))])}
async function trash(){
 const d=await api("/api/trash");if(tab!=="trash")return;
 const empty=btn("Empty Trash",async()=>{if(await ask("Empty Trash?","Everything in it is deleted forever.","Empty","danger")){await api("/api/empty",{});await trash()}},"danger","trash");
 empty.disabled=!d.items.length;
 screen([bar(empty,el("small",{textContent:"Space is freed only after emptying."}))],[card(d.items.map(i=>row("trash","",i.from.split("/").pop(),sz(i.size)+"  ·  "+i.from,null,
  btn("Restore",async()=>{await api("/api/restore",{box:i.box});toast("Restored");await trash()}))))])}
let xt,fit,box,wrap,pos=0,tid=0,polling=false,queue=Promise.resolve(),mod={CTRL:false,ALT:false},modBtn={},back="files",sizeTimer;
function send(text){
 if(mod.CTRL&&text.length===1){text=String.fromCharCode(text.toUpperCase().charCodeAt(0)&31);setMod("CTRL",false)}
 if(mod.ALT){text="\x1b"+text;setMod("ALT",false)}
 queue=queue.then(()=>api("/api/term/input",{text})).catch(fail)}
function setMod(k,v){mod[k]=v;if(modBtn[k])modBtn[k].classList.toggle("primary",v)}
async function poll(){if(polling)return;polling=true;
 try{for(;;){const r=await fetch("/api/term/read?pos="+pos+"&id="+tid,{headers:{"X-TMX":"1"}});const d=await r.json();if(!r.ok)throw new Error(d.error);
  if(d.id!==tid){xt.reset();tid=d.id}pos=d.pos;xt.write(Uint8Array.from(atob(d.data),c=>c.charCodeAt(0)));
  if(!d.alive){xt.write("\r\n[Session ended. Tap New.]\r\n");break}}}
 catch(e){toast("Terminal disconnected")}polling=false}
async function connect(){fit.fit();await api("/api/term/open",{cwd,rows:xt.rows,cols:xt.cols});poll()}
function resize(){if(tab!=="term"||!wrap)return;wrap.style.height=(window.visualViewport?visualViewport.height:innerHeight)+"px";
 clearTimeout(sizeTimer);sizeTimer=setTimeout(()=>{fit.fit();if(polling)api("/api/term/open",{cwd,rows:xt.rows,cols:xt.cols}).catch(fail)},150)}
window.addEventListener("resize",resize);if(window.visualViewport)visualViewport.addEventListener("resize",resize);
function fullScreen(on){try{const p=on?document.documentElement.requestFullscreen():document.fullscreenElement&&document.exitFullscreen();if(p)p.catch(()=>{})}catch(e){}}
function zoom(step){xt.options.fontSize=Math.min(24,Math.max(8,xt.options.fontSize+step));resize()}
function arrow(c){send((xt.modes.applicationCursorKeysMode?"\x1bO":"\x1b[")+c)}
// keys must not take focus, so the phone keyboard stays open
function key(label,fn){const b=btn(label,fn);b.addEventListener("pointerdown",e=>e.preventDefault());return b}
const saved=()=>{try{return JSON.parse(localStorage.getItem("cmds"))||["pkg update && pkg upgrade -y","ls -la","df -h"]}catch(e){return["ls -la"]}};
function keep(list){try{localStorage.setItem("cmds",JSON.stringify(list))}catch(e){toast("This browser cannot save commands")}}
function commands(){const list=saved(),input=el("input",{placeholder:"New command",autocapitalize:"off"});
 dialog(el("h3",{textContent:"Quick commands"}),...list.map((c,i)=>el("div",{className:"row"},
  el("div",{className:"grow",textContent:c,onclick:()=>{close();send(c+"\r");xt.focus()}}),btn("",()=>{list.splice(i,1);keep(list);commands()},"ghost danger","trash"))),
  input,actions(btn("Close",close),btn("Add",()=>{if(input.value.trim()){keep([...list,input.value.trim()]);commands()}},"primary")))}
async function terminal(){
 if(!xt){box=el("div",{id:"xt"});xt=new Terminal({fontSize:13,cursorBlink:true,scrollback:3000});fit=new FitAddon.FitAddon();xt.loadAddon(fit);xt.onData(send)}
 const k=(label,code)=>key(label,()=>send(code));
 const m=name=>modBtn[name]=key(name,()=>setMod(name,!mod[name]));
 const a=(label,c)=>key(label,()=>arrow(c));
 wrap=el("div",{id:"screen"},el("div",{className:"tbar"},btn("Back",()=>{fullScreen(false);show(back)}),btn("New",async()=>{await connect();xt.focus()}),btn("Commands",commands),
   btn("Paste",async()=>{send(await navigator.clipboard.readText());xt.focus()}),key("A-",()=>zoom(-1)),key("A+",()=>zoom(1)),btn("Full",()=>fullScreen(!document.fullscreenElement))),
  box,el("div",{className:"keys"},k("ESC","\x1b"),k("/","/"),k("-","-"),a("HOME","H"),a("\u2191","A"),a("END","F"),k("PGUP","\x1b[5~"),
   k("TAB","\t"),m("CTRL"),m("ALT"),a("\u2190","D"),a("\u2193","B"),a("\u2192","C"),k("PGDN","\x1b[6~")));
 screen([],[wrap]);if(!xt.element)xt.open(box);wrap.style.height=(window.visualViewport?visualViewport.height:innerHeight)+"px";
 await connect();xt.focus()}

async function github(){
 toast("Checking project...");const c=await api("/api/gitcheck?path="+q(cwd));toast("");
 const name=el("input",{value:c.path.split("/").pop()}),msg=el("input",{placeholder:"Commit message",value:c.remote?"Update":"First commit"});
 const vis=el("select",{},el("option",{value:"",textContent:"Private repository"}),el("option",{value:"1",textContent:"Public repository"}));
 const ok=el("input",{type:"checkbox",style:"width:auto"});
 const go=btn("Upload",async()=>{if(c.secrets.length&&!ok.checked)return toast("Confirm the private files first");go.disabled=true;go.textContent="Uploading...";
  try{const r=await api("/api/git",{path:c.path,name:name.value.trim(),message:msg.value,public:!!vis.value,secrets_ok:ok.checked});
   dialog(el("h3",{textContent:"Uploaded"}),el("p",{textContent:r.remote}),actions(btn("Close",close)))}
  finally{go.disabled=false;go.textContent="Upload"}},"primary");
 dialog(el("h3",{textContent:"Upload to GitHub"}),el("p",{},el("small",{textContent:c.path+"  \u00b7  "+c.count+" files"})),
  c.remote?el("p",{textContent:"Pushes to "+c.remote}):name,c.remote?null:el("p",{},vis),el("p",{},msg),
  el("details",{},el("summary",{textContent:"Show files"}),el("small",{style:"white-space:pre-wrap",textContent:c.files.join("\n")+(c.count>100?"\n...":"")})),
  c.secrets.length?el("p",{className:"high"},ok," These may contain passwords or keys. Upload anyway: "+c.secrets.join(", ")):null,
  actions(btn("Cancel",close),go))}
let target="",repos=[];
async function inTerminal(cmd){show("term");for(let i=0;i<50&&!(tid&&polling);i++)await new Promise(r=>setTimeout(r,100));send(cmd)}
function signIn(installed){
 const box=el("div",{className:"card pad"},el("h3",{textContent:"Sign in to GitHub"}));
 if(!installed)box.append(el("p",{textContent:"git and gh need to be installed first. Come back to this tab when it finishes."}),
  btn("Install",()=>inTerminal("pkg install -y git gh\r"),"primary"));
 else box.append(el("p",{textContent:"You get a one-time code and type it on github.com. Your password is never entered here."}),
  btn("Get sign-in code",async()=>{toast("Getting code...");const r=await api("/api/gh/login",{});toast("");showCode(r.code)},"primary"),
  el("p",{},el("small",{textContent:"No account? Create one at github.com/signup first."})));
 screen([],[box])}
function showCode(code){
 $("list").replaceChildren(el("div",{className:"card pad"},el("h3",{textContent:"Your code"}),
  el("p",{textContent:code,style:"font:28px ui-monospace,monospace;letter-spacing:3px;text-align:center"}),
  el("p",{textContent:"1. Copy the code.  2. Open GitHub, sign in and paste it.  3. Tap Authorize, then come back."}),
  actions(btn("Copy code",async()=>{await navigator.clipboard.writeText(code);toast("Copied")}),
   btn("Open GitHub",()=>{window.open("https://github.com/login/device","_blank")},"primary"))));
 const wait=async()=>{if(tab!=="gh")return;const r=await api("/api/gh/loginstate");
  if(r.done){toast("Signed in");return github_tab()}if(r.error){toast(r.error);return github_tab()}setTimeout(()=>run(wait),3000)};run(wait)}
async function github_tab(){
 screen([],loading("Loading repositories..."));const d=await api("/api/gh/repos");if(tab!=="gh")return;
 if(!d.ready){signIn(d.installed);return}
 repos=d.items;let text="";
 const list=()=>$("list").replaceChildren(card(repos.filter(r=>r.nameWithOwner.toLowerCase().includes(text)).map(r=>
  row("box","pkg",r.nameWithOwner,r.visibility.toLowerCase()+"  \u00b7  updated "+day(Date.parse(r.updatedAt)/1000),()=>repoMenu(r),btn("",()=>pick(r.nameWithOwner),"ghost","upload")))));
 const s=el("input",{type:"search",placeholder:"Search repositories",oninput:()=>{text=s.value.toLowerCase();list()}});
 screen([bar(s),bar(btn("New repository",newRepo,"primary","plus"),btn("",github_tab,"","refresh"),btn("Sign out",signOut)),bar(el("small",{textContent:"Signed in as "+d.user}))],[]);list()}
async function signOut(){if(await ask("Sign out of GitHub?","This also signs out gh in Termux.","Sign out","danger")){await api("/api/gh/logout",{});await github_tab()}}
function pick(repo){target=repo;$("ghup").value="";$("ghup").click()}
function repoMenu(r){dialog(el("h3",{textContent:r.nameWithOwner}),el("div",{className:"menu"},
 btn("Add files",()=>{close();pick(r.nameWithOwner)},"","upload"),
 btn("Clone to phone",async()=>{close();toast("Cloning...");const x=await api("/api/gh/clone",{repo:r.nameWithOwner});toast("Cloned");cwd=x.path;show("files")},"","down"),
 btn("Open on GitHub",()=>{window.open(r.url,"_blank")},"","up")),actions(btn("Close",close)))}
function newRepo(){const name=el("input",{placeholder:"Repository name"});
 const vis=el("select",{},el("option",{value:"",textContent:"Private repository"}),el("option",{value:"1",textContent:"Public repository"}));
 const go=btn("Create",async()=>{go.disabled=true;try{await api("/api/gh/create",{name:name.value.trim(),public:!!vis.value});close();toast("Repository created");await github_tab()}finally{go.disabled=false}},"primary");
 dialog(el("h3",{textContent:"New repository"}),name,el("p",{},vis),actions(btn("Cancel",close),go))}
$("ghup").onchange=()=>run(async()=>{
 const chosen=[...$("ghup").files];if(!chosen.length)return;const repo=target;
 const folder=el("input",{placeholder:"Folder in repo (optional)"}),msg=el("input",{value:"Add files"});
 const zip=el("input",{type:"checkbox",checked:true,style:"width:auto"}),hasZip=chosen.some(f=>/\.zip$/i.test(f.name));
 const go=btn("Upload",async()=>{go.disabled=true;go.textContent="Uploading...";
  try{const stage=await api("/api/gh/stage",{});
   for(const f of chosen){const r=await fetch("/api/upload?dir="+q(stage.dir)+"&name="+q(f.name),{method:"POST",headers:{"X-TMX":"1"},body:f});if(!r.ok)throw new Error((await r.json()).error)}
   const body={repo,dir:stage.dir,folder:folder.value.trim(),message:msg.value,unzip:zip.checked};
   let r=await api("/api/gh/push",body);
   if(r.secrets){if(!await ask("Private files found",r.secrets.join(", ")+" may contain passwords or keys.","Upload anyway","danger"))return close();r=await api("/api/gh/push",{...body,secrets_ok:true})}
   close();toast(r.count?"Uploaded "+r.count+" file(s)":"No changes to upload");await github_tab()}
  finally{go.disabled=false;go.textContent="Upload"}},"primary");
 dialog(el("h3",{textContent:"Add to "+repo}),el("p",{},el("small",{textContent:chosen.map(f=>f.name).join(", ")})),folder,el("p",{},msg),
  hasZip?el("p",{},zip," Extract zip (skips node_modules)"):null,el("p",{},el("small",{textContent:"Files with the same name are replaced."})),actions(btn("Cancel",close),go))});

async function runProject(){
 const names=listing.items.map(i=>i.name),has=n=>names.includes(n);let cmd="";
 if(has("package.json")){const f=await api("/api/read?path="+q(cwd+"/package.json"));const sc=JSON.parse(f.text).scripts||{};
  const start=sc.start?"npm start":sc.dev?"npm run dev":has("server.js")?"node server.js":"";if(start)cmd=(has("node_modules")?"":"npm install && ")+start}
 else if(has("server.js"))cmd="node server.js";else if(has("main.py"))cmd="python main.py";else if(has("app.py"))cmd="python app.py";
 else if(has("index.html"))cmd="python -m http.server 8000 --bind 127.0.0.1";
 if(!cmd)return toast("Nothing to run here. Open a project folder.");
 if(!await ask("Run project?",cmd+"  (stops anything running in the Terminal tab)","Run"))return;
 const dir="'"+cwd.replace(/'/g,"'\\''")+"'";await inTerminal("\x03");await new Promise(r=>setTimeout(r,300));send("cd "+dir+" && "+cmd+"\r")}
const TABS={files:["Files","folder",()=>files()],apps:["Packages","box",apps],store:["Storage","disk",()=>store()],trash:["Trash","trash",trash],term:["Terminal","term",terminal],gh:["GitHub","code",github_tab]};
function show(k){if(k==="term"&&tab!=="term"){back=tab;fullScreen(true)}else if(k!=="term")wrap=null;tab=k;document.body.classList.toggle("term",k==="term");$("tabs").replaceChildren(...Object.entries(TABS).map(([x,v])=>btn(v[0],()=>show(x),x===k?"on":"",v[1])));
 screen([],loading());run(TABS[k][2])}
$("title").append(icon("term"),"Termux Manager",el("small",{textContent:"Local session"}));
api("/api/roots").then(r=>{ROOTS=r;cwd=r.Home;show("files")}).catch(fail);
</script></body></html>'''

GET = {"/api/roots": lambda a: ROOTS, "/api/list": lambda a: list_dir(a["path"]),
       "/api/read": lambda a: read_file(a["path"]), "/api/check": lambda a: check_delete(a["path"]),
       "/api/trash": lambda a: trash_list(), "/api/packages": lambda a: packages(),
       "/api/pkgcheck": lambda a: pkg_check(a["name"]),
       "/api/term/read": lambda a: TERM.read(int(a["pos"]), int(a["id"])), "/api/gitcheck": lambda a: git_check(a["path"]),
       "/api/gh/repos": lambda a: gh_repos(), "/api/gh/loginstate": lambda a: gh_login_state(), "/api/storage": lambda a: storage(a["path"])}
POST = {"/api/save": save_file, "/api/make": make, "/api/rename": rename, "/api/delete": delete,
        "/api/restore": restore, "/api/empty": empty_trash, "/api/track": enable_tracking,
        "/api/pkgremove": pkg_remove, "/api/pkginstall": pkg_install, "/api/paste": paste, "/api/extract": extract, "/api/term/open": term_open, "/api/term/input": term_input,
        "/api/git": git_upload,
        "/api/gh/create": gh_create, "/api/gh/login": gh_login, "/api/gh/logout": gh_logout, "/api/gh/clone": gh_clone, "/api/gh/stage": gh_stage, "/api/gh/push": gh_push, "/api/clean": clean_cache}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json", extra=()):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        if self.headers.get("Host") not in ("127.0.0.1:%d" % PORT, "localhost:%d" % PORT):
            return False
        cookies = self.headers.get("Cookie", "").split("; ")
        return "tmx%d=%s" % (PORT, TOKEN) in cookies

    def guard(self, fn):
        try:
            fn()
        except Err as e:
            self.send(400, {"error": str(e)})
        except (OSError, KeyError, ValueError, shutil.Error, subprocess.TimeoutExpired) as e:
            self.send(400, {"error": str(e)})

    def do_GET(self):
        url = urlparse(self.path)
        args = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path == "/" and args.get("t") == TOKEN:
            cookie = "tmx%d=%s; HttpOnly; SameSite=Lax; Path=/" % (PORT, TOKEN)
            return self.send(302, b"", "text/plain", [("Set-Cookie", cookie), ("Location", "/")])
        if not self.allowed():
            return self.send(403, "Open the link shown in Termux".encode(), "text/plain; charset=utf-8")
        if url.path == "/":
            return self.send(200, PAGE.encode(), "text/html; charset=utf-8")
        if url.path.startswith("/static/"):
            name = url.path[len("/static/"):]
            if name not in ("xterm.js", "xterm.css", "addon-fit.js"):
                return self.send(404, {"error": "not found"})
            kind = "text/css" if name.endswith(".css") else "text/javascript"
            return self.guard(lambda: self.static(name, kind))
        if url.path.startswith("/api/term/") and self.headers.get("X-TMX") != "1":
            return self.send(403, {"error": "Not allowed"})
        if url.path == "/api/zip":
            return self.guard(lambda: self.send_zip(args["path"]))
        if url.path == "/api/download":
            return self.guard(lambda: self.download(args["path"]))
        if url.path in GET:
            return self.guard(lambda: self.send(200, GET[url.path](args)))
        self.send(404, {"error": "not found"})

    def static(self, name, kind):
        with open(os.path.join(os.path.dirname(os.path.realpath(__file__)), "static", name), "rb") as f:
            self.send(200, f.read(), kind)

    def send_zip(self, path):
        path = safe(path)
        if not os.path.isdir(path):
            raise Err("Not a folder")
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, os.path.basename(path) + ".zip")
            make_zip(path, out)
            self.attach(out)

    def attach(self, path):
        with open(path, "rb") as f:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(os.fstat(f.fileno()).st_size))
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(os.path.basename(path)))
            self.end_headers()
            shutil.copyfileobj(f, self.wfile)

    def download(self, path):
        path = safe(path)
        if not os.path.isfile(path):
            raise Err("Not a file")
        self.attach(path)

    def do_POST(self):
        url = urlparse(self.path)
        if not self.allowed() or self.headers.get("X-TMX") != "1":
            return self.send(403, {"error": "Not allowed. Open the link from Termux again."})
        args = {k: v[0] for k, v in parse_qs(url.query).items()}
        length = int(self.headers.get("Content-Length") or 0)
        if url.path == "/api/upload":
            return self.guard(lambda: self.upload(args, length))
        body = self.rfile.read(length)
        if url.path in POST:
            return self.guard(lambda: self.send(200, POST[url.path](json.loads(body))))
        self.send(404, {"error": "not found"})

    def upload(self, a, length):
        dst = child(a["dir"], a["name"])
        tmp = dst + ".tmx_part"
        exists = os.path.lexists(dst)
        left = length
        try:
            if exists and a.get("overwrite") != "1":
                while left:
                    chunk = self.rfile.read(min(left, 65536))
                    if not chunk:
                        break
                    left -= len(chunk)
                return self.send(409, {"error": "exists"})
            with open(tmp, "xb") as f:
                while left:
                    chunk = self.rfile.read(min(left, 65536))
                    if not chunk:
                        raise Err("Upload was interrupted")
                    f.write(chunk)
                    left -= len(chunk)
            if exists:
                shutil.copymode(dst, tmp)
            os.replace(tmp, dst)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        self.send(200, {})


def open_browser(link):
    """Try each way of opening the browser and report why if all fail."""
    am = ["am", "start", "--user", "0", "-a", "android.intent.action.VIEW", "-d", link]
    errors = []
    for cmd in (am, ["termux-open-url", link], ["termux-open", link]):
        if not shutil.which(cmd[0]):
            errors.append(cmd[0] + ": not installed")
            continue
        try:
            p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, errors="replace", timeout=15)
        except (OSError, subprocess.TimeoutExpired) as e:
            errors.append("%s: %s" % (cmd[0], e))
            continue
        # "am" can exit 0 even when it fails, so check its output too
        if p.returncode == 0 and "Error" not in p.stdout:
            return True
        errors.append("%s: %s" % (cmd[0], p.stdout.strip()[-300:]))
    print("\nCould not open the browser:\n  " + "\n  ".join(errors), flush=True)
    return False


def main():
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        sys.exit("Port %d is busy. Stop the old server, or run: TMX_PORT=9000 tmx" % PORT)
    link = "http://127.0.0.1:%d/?t=%s" % (PORT, TOKEN)
    print("Termux Manager is running.\nLink: " + link + "\nPress Ctrl+C to stop.", flush=True)
    if "--no-open" not in sys.argv:
        threading.Thread(target=open_browser, args=(link,), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
