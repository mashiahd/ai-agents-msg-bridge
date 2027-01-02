# ai-agents-msg-bridge

A self-hosted hub that collects your WhatsApp and Telegram messages and serves them to AI agents as short, clean transcripts. You decide which chats are read, by which agent, and where an agent may write back.

- **Its own login:** username, password and a code from your phone. No other service needed.
- **Private:** nothing is stored from a chat you did not approve. Keys are encrypted, and logs never hold message text.
- **Per agent:** every agent has its own key and sees only the categories you give it.
- **Sending is off by default:** WhatsApp only, and only where you allow it.
- **Several numbers:** run one separate instance for each.

Status: complete and tested with invented data. The first real installation is under way.

## Guides

| I want to | read |
|---|---|
| install it on a server | [First deployment](deploy/README.md#first-deployment) |
| run 2 or more numbers on one server | [Several instances on one server](deploy/README.md#several-instances-on-one-server) |
| understand `git clone`, versions and tags | [Choosing the version](deploy/README.md#choosing-the-version) |
| know how large the server should be | [Server size](#server-size) |
| know which user runs what, and the permissions | [Which user runs what](deploy/README.md#which-user-runs-what) |
| log in, change the password, turn on OTP | [Your login](deploy/README.md#your-login) |
| use a domain name | [Domain name and Nginx](deploy/README.md#domain-name-and-nginx) |
| put Cloudflare in front | [Cloudflare](deploy/README.md#cloudflare) |
| connect WhatsApp and Telegram, approve chats, create agents, get alerts | [Using the admin pages](guides/using.md) |
| connect an AI agent: read and send messages | [Connecting an AI agent](guides/agents.md) |
| see the exact API | [openapi.yaml](openapi.yaml) |
| update, or go back to an older version | [Update](deploy/README.md#update), [Rollback](deploy/README.md#rollback) |
| make a backup, or move to a new server | [Backup by hand](deploy/README.md#backup-by-hand), [Restore on a new server](deploy/README.md#restore-on-a-new-server) |
| remove an instance | [Remove an instance](deploy/README.md#remove-an-instance) |
| change the code | [Development](#development) |
| know what I may do with it | [License](#license) |
| see the full requirements | [reqs_ai-agents-msg-bridge.md](reqs_ai-agents-msg-bridge.md) |

## Commands on the server

For an instance called `instance1`. Start with `cd /opt/ai-agents-msg-bridge-instance1`.

Install, or repair the permissions. It shows your username and password at the end:

```
sudo deploy/install.sh
```

New password. The only way to change it:

```
sudo deploy/password.sh
```

Lost the phone with the codes:

```
sudo deploy/password.sh --otp-off
```

Backup by hand:

```
sudo -u msgbridge-instance1 .venv/bin/python -m functions.funcs_backup
```

Update to the latest version, or to one you choose:

```
sudo deploy/deploy.sh
sudo deploy/deploy.sh v0.17.0
```

Remove the instance with all its data. It asks you to type `remove` first:

```
sudo deploy/remove.sh
```

Start, stop, look:

```
sudo systemctl start ai-agents-msg-bridge-instance1
sudo systemctl stop ai-agents-msg-bridge-instance1
systemctl status ai-agents-msg-bridge-instance1
sudo journalctl -u ai-agents-msg-bridge-instance1 -n 100
```

Without a name in the folder (`/opt/ai-agents-msg-bridge`), leave out `-instance1` everywhere.

## Server size

For the app server. Nginx runs on another machine and is not included.

| Instances | CPU | RAM | Swap | Disk (SSD) |
|---|---|---|---|---|
| 1 | 1 vCPU | 1 GB | 1 GB | 10 GB |
| 2 | 2 vCPU | 2 GB | 1 GB | 20 GB |
| 3 | 2 vCPU | 2 GB | 2 GB | 20 GB |
| 4 | 2 vCPU | 4 GB | 1 GB | 30 GB |

Measured per instance: about 150 MB of RAM when idle. The daily backup holds the whole database in memory for a few seconds: about 400 MB in total with 200,000 stored messages (an 85 MB database). The table leaves room for the system and for all backups running at once. If you keep messages much longer than the default 3 days, take more RAM.

Swap is a safety net for those moments. To see if the server has any: `swapon --show`. To add 1 GB:

```
sudo fallocate -l 1G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

For 2 GB, write `2G` in the first line. In an LXC container, set the swap on the host instead.

## Development

Needs Python 3.14.

```
python3 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements-dev.txt
cp .env.example .env                 # then fill in FERNET_KEY
cp config.toml.example config.toml
./run.sh                             # http://127.0.0.1:8000
./test.sh                            # every test. Or a part: ./test.sh tests/test_api.py
```

GitHub runs the same tests on every push, and also clicks through the app in a real browser (`e2e/`).
`python tools/ci_status.py` waits for the result and prints it. To run the browser tests yourself, install
`requirements-e2e.txt` instead and have Chrome: `./test.sh e2e`.


After changing a route: `.venv/bin/python -m functions.funcs_openapi`

## License

[PolyForm Noncommercial 1.0.0](LICENSE). In short, the license text decides:

- **Allowed:** using, changing and sharing it for yourself, a hobby, study or research, and in charities, schools and public institutions.
- **Not allowed:** any commercial use, without a separate permission.
- Whoever gets a copy from you must also get the license. There is no warranty.
