# sssh (super-ssh)

A small Windows app for reaching AWS EC2 instances through AWS Systems Manager (SSM),
without opening port 22 to the internet.

- **SSH (PuTTY) tab**: pick a profile, region and instance, click **Connect**, and the app
  checks everything and starts PuTTY with SSH tunnelled through SSM. Save the connection as a
  normal PuTTY session, or load one from PuTTY.
- **SSM (no key) tab**: open a shell on the instance without any SSH key, and run port
  forwarding tunnels (to the instance or to hosts behind it, such as databases).

Every step is written to the **activity log** on the right, so when something fails you can
see which step it was, the error, and a hint where one is known.

## Requirements

### On each user's PC

| What | Notes |
|---|---|
| Windows 10 or 11 | Uses the Windows registry (PuTTY sessions) and Windows PATH |
| [PuTTY](https://www.chiark.greenend.org.uk/~sgtatham/putty/latest.html) | SSH tab only. Tested with 0.83 |
| [WinSCP](https://winscp.net) (optional) | Only for **Save to WinSCP** / **Load from WinSCP**. Tested with 6.7 |
| [AWS CLI v2](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html) | With profiles set up in `~/.aws` (SSO, keys or roles) |
| [Session Manager plugin](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html) | Its folder must be on the Windows PATH for saved PuTTY sessions (the installer does this) |
| A PuTTY private key (`.ppk`) | SSH tab only; or the key loaded in Pageant. PuTTYgen converts `.pem` keys |
| Python 3.11+ with tkinter | Only to run from source or build the `.exe`. No pip packages needed to run |

Click **Check tools** in the app to confirm PuTTY, AWS CLI v2 and the plugin are installed,
run, and are set up correctly. It also reports WinSCP, but a missing WinSCP is not a problem.

### In AWS

The user's IAM identity needs:

- `ssm:StartSession` on the instances, and on the documents `AWS-StartSSHSession` (SSH tab),
  `SSM-SessionManagerRunShell` (shell), `AWS-StartPortForwardingSession` and
  `AWS-StartPortForwardingSessionToRemoteHost` (tunnels)
- `ssm:TerminateSession` (to end tunnel sessions cleanly)
- Optional: `ssm:DescribeInstanceInformation` (the "instance online" check) and
  `ec2:DescribeInstances` (the instance dropdown). Without them the app skips the check or
  falls back to typing the instance ID.

Each instance needs the SSM agent running, an IAM role with `AmazonSSMManagedInstanceCore`, and
a route to SSM (outbound internet or SSM VPC endpoints). For the SSH tab it also needs `sshd`
and the user's public key in `~/.ssh/authorized_keys`. Tunnels to another host need SSM agent
3.1.1374.0 or newer.

## Run from source

```powershell
python -m venv .venv                  # once
.\.venv\Scripts\pythonw.exe run.py    # no console window
.\.venv\Scripts\python.exe run.py     # with a console, shows errors while developing
```

No packages need installing to run the app; it uses only the Python standard library.

## Using the app

### Choosing the target (both tabs)

- **AWS profile**: lists your AWS CLI profiles. Picking one fills in its region.
- **Region**: pick from the list (`eu-west-1 — Europe (Ireland)`); it cannot be typed in.
  A region missing from the list but set in a profile or a loaded PuTTY session is added to it.
- **Instance ID**: once profile and region are set, the instances are loaded in the
  background and listed as `name — id [state]`. Pick one, type to filter, or type any instance
  ID or the exact name of a listed instance. A grey line underneath shows the selected
  instance's name, state and type. **Refresh** reloads the list; lists are reused for 5 minutes.

### SSH (PuTTY) tab

1. Choose the target, then the **SSH user** (e.g. `ubuntu`, `ec2-user`), **SSH port** (22) and
   **private key** (`.ppk`; leave empty to use Pageant or a password).
2. Optional **port forwarding** through the SSH session: Local (`-L`), Remote (`-R`) or
   Dynamic SOCKS (`-D`). Typing a listen port fills in `:<port>` as the destination, with
   the cursor in front of it so you can paste the host name (e.g. `db.internal`), until you type
   your own. **Remove** puts the entry back in the fields, as PuTTY does, so you
   can edit it and **Add** it again.
3. Click **Connect**. The app runs these steps and starts PuTTY; the window stays open:
   1. Check the settings (instance ID, ports, forwards)
   2. Find PuTTY, AWS CLI and Session Manager plugin
   3. Check AWS credentials (`aws sts get-caller-identity`)
   4. Check the instance is online in SSM
   5. Check the private key
   6. Start PuTTY with `-proxycmd "aws ssm start-session ... AWS-StartSSHSession"`
4. **Copy PuTTY command** copies the full command line, to run or share it.

**PuTTY saved sessions**: **Save to PuTTY** writes the connection to PuTTY's own session list
(`HKCU\Software\SimonTatham\PuTTY\Sessions`) under exactly the name typed; an existing
session keeps its colours, fonts and other settings. "Warn before closing window" is always
saved as off. **Load from PuTTY...** fills the form
from any saved session. Saved sessions contain the AWS profile and region, so they work when
opened straight from PuTTY.

**Save to WinSCP** saves the same connection as a [WinSCP](https://winscp.net) site (SFTP)
with the same name, for copying files through SSM. It uses the same proxy command as PuTTY, so
the *Proxy command* option applies to it too. An existing site keeps its other settings
(password, folders, preferences); an FTP/WebDAV/S3 site is switched to SFTP. Port forwarding
is not saved, as WinSCP does not do it. Sites are written to the registry
(`HKCU\Software\Martin Prikryl\WinSCP 2\Sessions`); if WinSCP is set to keep its settings in a
`WinSCP.ini` file instead, the app warns before saving.

**Load from WinSCP...** fills the form from a WinSCP site, as Load from PuTTY does: host,
user, port, key, and the AWS profile and region from its proxy command. Port forwards already
in the form are kept, as WinSCP sites have none.

**Options** (hover over each for details):

- **Proxy command**: how PuTTY reaches SSM.
  - *aws CLI directly* (default): PuTTY runs `aws ssm start-session` itself. Saved sessions
    work without this app, but SSM errors only reach PuTTY's Event Log.
  - *This app's helper*: PuTTY runs this app in helper mode, which runs `aws` and shows its
    messages live in the activity log as green `[proxy]` lines. Saved sessions then depend on
    the app staying where it is installed.
- **Skip checks before connecting**: skips steps 3 and 4 (about 5-8 seconds). An expired
  login or stopped instance then only shows as PuTTY's "Remote side unexpectedly closed".
- **PuTTY path**: leave empty to find it automatically.

### SSM (no key) tab

No SSH key, SSH user or `sshd` is involved.

- **Start shell** checks the AWS tools, credentials and that the instance is online, then
  opens the SSM shell in a new terminal window. You log in as `ssm-user`; run
  `sudo su - ubuntu` (or `ec2-user`) to switch user. If the session fails, the window stays
  open so the error can be read.
  - **Skip checks before connecting** skips the credentials and instance-online checks
    (about 5-8 seconds), as on the SSH tab. Problems then only show in the shell window.
- **Port forwarding tunnels** run in the background: `localhost:<local port>` goes to
  `<remote port>` on the instance or, if a **remote host** is given, to
  `<remote host>:<remote port>` reached through the instance (for example an RDS database).
  - A tunnel goes through the target selected when you click **Add**.
  - Select tunnels and click **Start** / **Stop**, or double-click one. Status shows
    Running, Starting, Failed or Stopped; each tunnel's output appears in the log.
  - Several tunnels can share a local port, but only one of them can run at a time.
  - **Remove** puts the tunnel back in the fields, including its target, so you can edit it
    and **Add** it again.
  - Tunnels are remembered between runs but not started automatically. Quitting the app while
    tunnels run asks first and stops them.

### Below the tabs

- **Check tools**: checks PuTTY, AWS CLI v2 and the Session Manager plugin, and shows
  whether WinSCP is installed (optional) and keeps its sites where *Save to WinSCP* writes them.
- **Minimize after connecting**: minimizes the window once PuTTY or the shell has started
  (not when a check fails), and restores it when that PuTTY or shell window is closed.
- **Show activity log** (or **Ctrl+L**): hides or shows the log panel. The window narrows or
  widens by the log's width, so the tabs keep their size. The log keeps recording while hidden,
  and the choice is remembered.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| PuTTY: "Remote side unexpectedly closed network connection" | The SSM part failed. Untick *Skip checks*, or switch *Proxy command* to *This app's helper*, and connect again to see why. If it only happens with saved sessions opened from PuTTY, the plugin folder is missing from the Windows PATH (**Check tools** says so) |
| "Token has expired" / "SSO session" | Run `aws sso login --profile <name>` in a terminal, then retry |
| `TargetNotConnected` | The instance is stopped, or its SSM agent cannot reach AWS |
| Tunnel: `lookup <host> ... no such host` | The instance cannot resolve that remote host name (lookups use the instance's VPC DNS) |
| Tunnel: "Local port ... is already in use" | Another program, or another tunnel, holds that local port |

Settings (`settings.json`) and logs (`app.log`, `proxy.log`) are in
`%APPDATA%\sssh`; **Open log folder** in the log panel opens it. Tick **Show
details** to see every command the app runs.

## Build the executable

The `.exe` is built with [PyInstaller](https://pyinstaller.org). It contains Python and the
app, so users do not need Python. They still need PuTTY, the AWS CLI and the Session Manager
plugin (see Requirements).

```powershell
powershell -ExecutionPolicy Bypass -File .\build.ps1
```

`-ExecutionPolicy Bypass` applies only to this one command, for machines that block scripts.
The script creates `.venv` if needed, installs PyInstaller from `requirements-dev.txt`, and
builds two versions of the app:

| Output | Size | What to hand out | Trade-off |
|---|---|---|---|
| `dist\sssh.exe` (standalone) | ~11 MB | This one file | Unpacks itself to a temporary folder on every start: about 3 s to open instead of 1, and 2-3 s more per connection in helper mode. Antivirus flags it more often |
| `dist\sssh\sssh.exe` (folder) | ~2 MB exe + `_internal` folder | `dist\sssh-<version>.zip` (~11 MB) | Starts in about 1 s. The `_internal` folder must stay next to the exe |

Both include the MIT `LICENSE` (bundled inside; the folder build also has it next to the exe).

To build only one of them:

```powershell
powershell -ExecutionPolicy Bypass -File .\build.ps1 -Target OneFile   # standalone only
powershell -ExecutionPolicy Bypass -File .\build.ps1 -Target Folder    # folder only
```

The same steps by hand:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m PyInstaller run.py --name sssh --onefile --windowed --noconfirm --clean
```

(`--onedir` instead of `--onefile` for the folder build.)

Notes for distributing:

- **Install to a fixed place**, for example `%LOCALAPPDATA%\Programs\sssh`. Saved
  PuTTY sessions in helper mode contain the path to the `.exe`.
- **Antivirus** flags single-file PyInstaller programs more often than folder builds. If that
  happens, hand out the folder build or sign the `.exe`.
- **Windows SmartScreen** warns about unsigned programs ("Windows protected your PC").
  Signing the `.exe` with your organisation's code-signing certificate avoids that.
- The version number comes from `__version__` in `src/__init__.py`.

### Building on GitHub

`.github/workflows/build.yml` runs `build.ps1` on a Windows runner. It runs only when started
by hand: Actions tab → *Build* → **Run workflow**, then pick a branch or tag under *Use
workflow from*.

- Run on a branch: the two builds are kept for 14 days as two workflow artifacts (the run →
  *Artifacts*): **sssh-standalone** holds `sssh.exe`, and **sssh-folder** holds the folder
  build (`sssh.exe`, `_internal` and `LICENSE`). GitHub downloads each as a zip.
- For a release, set `__version__` in `src/__init__.py`, add an entry to `CHANGELOG.md`,
  commit, then tag and push:

  ```powershell
  git tag v0.2.0
  git push origin v0.2.0
  ```

  Then run the workflow on that tag. It checks that the tag matches `__version__`, builds
  both versions, checks that each starts, and publishes a GitHub Release with `sssh.exe` and
  `sssh-<version>.zip` attached.

## Project layout

| Path | Contents |
|---|---|
| `run.py` | Entry point: starts the window, or helper mode when given `--proxy` |
| `src/gui.py` | Main window, SSH tab, activity log |
| `src/ssm_tab.py` | SSM (no key) tab |
| `src/picker.py` | Profile / region / instance picker shared by both tabs |
| `src/connect.py` | Pre-connect checks, tool check, error hints |
| `src/ssm.py` | Shell window and port-forwarding tunnels |
| `src/commands.py` | Builds PuTTY and proxy command lines |
| `src/putty_sessions.py` | Reads and writes PuTTY saved sessions in the registry |
| `src/winscp_sessions.py` | Reads and writes WinSCP sites in the registry |
| `src/instances.py` | Lists instances (EC2, falling back to SSM) |
| `src/proxy_helper.py` | Helper mode run by PuTTY |
| `src/config.py`, `src/paths.py` | Settings, validation, tool and file locations |
| `src/tooltip.py` | Hover tooltips |
| `build.ps1`, `requirements-dev.txt` | Building the `.exe` |
| `assets/sssh.ico` | App icon (the `.exe` and the window) |

## Author and license

Written by **Foivos Christoulakis**.

Released under the [MIT License](LICENSE).
