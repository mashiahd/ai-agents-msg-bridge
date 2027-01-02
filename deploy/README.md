# Deploying

[← Back to the README](../README.md)

You need one Linux server with systemd, Python 3.14 (with venv), git and curl. After the installation
you open the app in your browser and log in.

A domain name is needed only when something on the internet has to reach the app: WhatsApp messages from
WasenderAPI, or AI agents that run somewhere else. Then you put a proxy such as Nginx in front, on the
same server or another one: [Domain name and Nginx](#domain-name-and-nginx).

Replace every `<...>` with your own value.

More than one WhatsApp number? See [Several instances on one server](#several-instances-on-one-server).

## Which user runs what

You log in to the server with your own user and use `sudo`. There are two others:

- **root** installs and updates. It owns the code.
- **The service user** runs the app, one per instance: `msgbridge`, or `msgbridge-<name>`. The installer
  creates it, with a group of the same name. It has no password and nobody logs in with it. It can change
  only its own data, so somebody who breaks into the app cannot change its code, the server or another
  instance.

These are users of the server. The username and password of the admin pages are something else:
[Your login](#your-login).

| what | command | runs as |
|---|---|---|
| install, or repair permissions | `sudo deploy/install.sh` | root |
| new password, or turn the second step off | `sudo deploy/password.sh` | root starts it, the change is made as the service user |
| update, go back | `sudo deploy/deploy.sh` | root |
| remove an instance | `sudo deploy/remove.sh` | root |
| start, stop, restart, status | `sudo systemctl ...` | root starts it, the app itself runs as the service user |
| backup by hand | `sudo -u msgbridge-<name> .venv/bin/python -m functions.funcs_backup` | service user |

Rule: whatever starts the app's own Python code runs with `sudo -u <service user>`, never as root. As root
it would leave files that the app cannot open afterwards. The scripts in `deploy/` take care of that.

The installer sets all owners and permissions:

| what | owner | permissions |
|---|---|---|
| the folder and the code | root | everybody may read, only root may change |
| `config.toml` | root | the same. It holds no secrets |
| `data/`, `logs/` | service user | only that user |
| `.env` | service user | only that user (600) |

Never run `chown -R` on the whole folder. Mixed up? Run `sudo deploy/install.sh` again: it repairs the
owners and permissions and keeps your settings and data.

## First deployment

One instance, from nothing to the first login. For more than one number, give every instance a name and
follow [Add an instance](#add-an-instance) instead.

Connect to the server with SSH, and do everything in that window:

1. Get the code and choose the version. `v0.17.0` is an example, the versions are listed on GitHub under
   *Tags*:
   ```
   sudo git clone https://github.com/mashiahd/ai-agents-msg-bridge.git /opt/ai-agents-msg-bridge
   cd /opt/ai-agents-msg-bridge
   sudo git checkout v0.17.0
   ```
   What these do: [Choosing the version](#choosing-the-version).
2. Install:
   ```
   sudo deploy/install.sh
   ```
   It takes about two minutes, shows every step in plain words, and asks three things:
   - **Which address:** pick an address of this server from the list. You open the admin pages there.
     `127.0.0.1` is for an Nginx on this same server: nobody else can open the app then.
   - **Which port:** press Enter for the suggested one.
   - **Which username:** press Enter for `admin`, or choose your own. It is better not to use `admin`.

   At the end the app is running, and you see your **username, password and backup passphrase**.
3. **Save these three now, away from the server.** They are never shown again. Save a copy of the file
   `.env` with them: without its key, stored secrets cannot be recovered.
4. Open the address it shows, for example `https://192.168.1.20:8000`, and log in.
   - **The browser warns**, because the app made its certificate itself. Open the certificate's details,
     compare its SHA-256 fingerprint with the one the installer showed, and continue only if they are the
     same. This proves that you are talking to your server and not to somebody in between.
5. Turn on the second step with your phone: page **Login & security** ([Your login](#your-login)).
6. In your firewall, allow the port only from your own network, or only from Nginx once it works. Telegram
   needs outgoing TCP connections (port 443), nothing incoming.
7. Go on with [Using the admin pages](../guides/using.md).

If a step fails, the installer says why. Fix it and run the same command again: it keeps what is done.

## Choosing the version

`git clone` brings the whole project with **every** version of it, kept in the hidden folder `.git`.
`git checkout v0.17.0` puts the files of exactly that version into the folder. It downloads nothing.
`install.sh` then installs what is in the folder at that moment.

So you install a version that was tested, you know what you have, and you can go back. Git answers with a
long message about a "detached HEAD": that is normal.

You do this only for the first installation. Afterwards [`deploy.sh`](#update) gets new versions and
switches to them by itself. Which version is here now:

```
sudo git describe --tags
```

## Your login

The installer makes one username and a strong password. There is one admin for each instance.

**The password can be changed only on the server.** Nobody can change it in the browser, also not somebody
who got into the admin pages:

```
sudo /opt/ai-agents-msg-bridge-instance1/deploy/password.sh
```

Type a password of your own, or press Enter and it makes one. Everybody who is logged in is logged out.
With `--username <name>` it changes the username too.

**Second step (OTP).** On the page **Login & security**, scan the QR code with an app such as Google
Authenticator, and type the code it shows. From then on, logging in needs the password and a code from your
phone. The app then shows 8 **recovery codes**, once: save them away from the phone and the server. Each works
one time in place of the code. Lost the phone and the codes?

```
sudo /opt/ai-agents-msg-bridge-instance1/deploy/password.sh --otp-off
```

The clock of the server must be right, or the codes do not fit: `timedatectl` shows it.

**Guessing is slowed down.** After 5 wrong tries, an address has to wait: a minute, then two, up to 15
minutes. Many failed logins send you an alert, and so does a login from an address that was never used before. A login ends after a day without use, and after 14 days in
any case. The same page shows who is logged in, and can log out one browser or all the others.

For agent keys, backups and the proxy address the app asks for the password again when you did not type it in the last 10
minutes. So an open browser alone cannot take them, and five wrong passwords log that browser out.

## Domain name and Nginx

Needed when WasenderAPI or agents reach the app over the internet. On the **Address** page of the app:

1. Enter your public host name, for example `hub.example.com`, and the address of your Nginx as this server
   sees it. Only this proxy is believed about who is calling. Save.
2. Answer three questions: which port visitors use, whether Nginx should check the certificate of the app,
   and whether the name is behind Cloudflare. The page then writes one complete file.
3. Copy the certificate shown there into a file on the Nginx server, for example `app.crt`. Not needed when
   you answered that Nginx should not check it.
4. Copy the configuration into a new site file, replace what is still in angle brackets, then
   `sudo nginx -t && sudo nginx -s reload`.
5. Open `https://<public host name>` and log in. The page **Login & security** must show your own address,
   not the one of Nginx.
6. In your firewall, let Nginx reach the port of the app, and your own network if you want to
   restore large backups from there.

The file listens on that one port only, over IPv4. An address typed with `http://` does not answer. If your
certificate comes from Let's Encrypt and is renewed through port 80, give the renewal its own small site, or
renew through DNS.

It already limits login tries, passes the visitor's real address and refuses other host names. Another proxy
(Caddy, Traefik, Nginx Proxy Manager) works too. It must set `X-Forwarded-For`, keep the `Host` header, and
either check the app's certificate or run on the same server.

## Several instances on one server

One instance serves one WhatsApp number and one Telegram account. For a second number, install the
app a second time. The two share nothing but the machine: each has its own folder, service, system
user, port, database, encryption key, certificate, backups, logs, login and address. One instance
cannot read the files of another, and stopping or updating one does not touch the other.

**The folder name decides everything.** Pick a short name for each instance (up to 20 of `a-z`,
`0-9` and `-`, starting with a letter), for example `instance1` and `instance2`:

| | instance `instance1` | instance `instance2` |
|---|---|---|
| folder | `/opt/ai-agents-msg-bridge-instance1` | `/opt/ai-agents-msg-bridge-instance2` |
| service | `ai-agents-msg-bridge-instance1` | `ai-agents-msg-bridge-instance2` |
| system user | `msgbridge-instance1` | `msgbridge-instance2` |
| port | 8000 | 8001 |
| address without a domain | `https://<server>:8000` | `https://<server>:8001` |
| public host name (FQDN) | `instance1.example.com` | `instance2.example.com` |
| admin pages | `https://instance1.example.com/` | `https://instance2.example.com/` |
| agents call | `https://instance1.example.com/api/...` | `https://instance2.example.com/api/...` |
| WhatsApp webhook | `https://instance1.example.com/webhook/wasender` | `https://instance2.example.com/webhook/wasender` |

A folder without a name, `/opt/ai-agents-msg-bridge`, is an instance too (user `msgbridge`). If you
already have one, leave it as it is and add named ones next to it.

### Add an instance

Do these steps once for each instance, one instance at a time.

1. Get the code into its own folder and install it:
   ```
   sudo git clone https://github.com/mashiahd/ai-agents-msg-bridge.git /opt/ai-agents-msg-bridge-<name>
   cd /opt/ai-agents-msg-bridge-<name>
   sudo git checkout v0.17.0
   sudo deploy/install.sh
   ```
   The installer suggests the next free port and refuses one that another instance uses. Never copy `.env`
   from another instance: every instance needs its own encryption key.
2. **Save its username, password, backup passphrase and a copy of its `.env`** away from the server, marked
   with the instance name. Every instance has its own login.
3. Open its address, log in, and turn on the second step. In your authenticator app, the entry carries the
   address of the instance.
4. If it needs a domain name, give it its own (FQDN) and its own DNS record. On its **Address** page, copy
   the configuration into a **separate site file**, and save its certificate under its own name, for example
   `app-<name>.crt`. With the wrong certificate Nginx answers 502, so it cannot reach the wrong instance by
   mistake.
5. Connect **its own** WhatsApp session in WasenderAPI or GREEN-API. For WasenderAPI: with its own webhook secret and the webhook address
   `https://<its host name>/webhook/wasender`. If you use Telegram, log in with this instance's own account.
6. Set up its notifications. Alerts do not say which instance sent them, so send each instance's alerts to
   a different place, for example its own Pushover application.
7. Make its agents. A key works only on the instance that made it, and an agent that needs both numbers
   gets one key and one address from each.

### Everyday work

Use the instance name in every command:

```
systemctl status 'ai-agents-msg-bridge*'                  # all of them
sudo journalctl -u ai-agents-msg-bridge-<name> -n 100     # the log of one
sudo systemctl restart ai-agents-msg-bridge-<name>
sudo /opt/ai-agents-msg-bridge-<name>/deploy/deploy.sh          # update to the latest version
```

Instances are updated one by one and may run different versions. To update all named ones, stopping
at the first problem:

```
for app in /opt/ai-agents-msg-bridge-*; do sudo "$app/deploy/deploy.sh" || break; done
```

Everywhere else in this guide, read `/opt/ai-agents-msg-bridge` as this instance's folder,
`msgbridge` as its user, `ai-agents-msg-bridge` as its service and 8000 as its port.

### Remove an instance

**This deletes its messages, keys and backups for good.** Download a backup first if you may need it.

```
sudo /opt/ai-agents-msg-bridge-<name>/deploy/remove.sh
```

It lists what will be deleted and does nothing until you type the word `remove`. Then it stops the app and
deletes the service, the folder with everything in it, and the instance's user and group, and checks that
nothing is left. Other instances are not touched. If it stops halfway, run it again.

What is outside this server you remove yourself: the Nginx site and certificate, the firewall rule, the
host name and rules in Cloudflare if you use it, and the webhook in WasenderAPI. Remove GREEN-API on its page first, so it stops sending. If you used
Telegram, end the session in Telegram under Settings > Devices.

## Update

On the app server, to the latest version:

```
sudo /opt/ai-agents-msg-bridge/deploy/deploy.sh
```

or to one you choose, for example `sudo /opt/ai-agents-msg-bridge/deploy/deploy.sh v0.17.0`.

It does everything by itself:

1. looks for a new version on GitHub
2. makes an encrypted backup
3. switches the files to the new version and installs what it needs
4. updates the structure of the database
5. restarts the app and checks that it is healthy

Messages, agents, keys and settings stay.

Without a tag it takes the highest version like `v1.2.3` (trial versions like `v1.2.3-rc1` do not
count). It does nothing if that version is already here, and never goes back to an older one.

If an update fails, for example because of the network, just run the same command again.

The script refuses a folder with local changes or an unknown tag, makes a backup, checks out the tag,
installs, updates the database, restarts and waits for the health check. If the backup fails it
stops; `--no-backup` goes on anyway. If the service file or `deploy/install.sh` changed, also run
`sudo deploy/install.sh` and restart the service. Watch the logs for 10 minutes afterwards.

## Rollback

Nothing is rolled back by itself. A failed update prints the exact command:

```
sudo /opt/ai-agents-msg-bridge/deploy/deploy.sh <previous version> --rollback
```

This puts the old code back and leaves the database as it is: the old code runs on the newer
database. If data itself was damaged, restore a backup on the Backups page of the admin pages (the
update made one before it started). What arrived after that backup is lost.

## Backup by hand

The app makes an encrypted backup every day by itself and keeps it for 14 days. To make one now, use the
Backups page, or on the server, as the service user:

```
cd /opt/ai-agents-msg-bridge-instance1
sudo -u msgbridge-instance1 .venv/bin/python -m functions.funcs_backup
```

It is stored in `data/backups/`. Copy it off the server together with the saved `.env` and the backup
passphrase: without the passphrase it cannot be opened.

## Ban whoever guesses the password (optional)

The app already makes wrong tries wait. With fail2ban the server can also close the port to that address. **Only
without Cloudflare**: behind it the connection comes from Cloudflare, and a ban would lock out everybody. Use the
rule of the page **Firewall rules** there instead.

`/etc/fail2ban/filter.d/msg-bridge.conf`:

```
[Definition]
failregex = admin login refused: wrong(_code)?, from <HOST>$
datepattern = \[%%d/%%m/%%y %%H:%%M:%%S\]
```

`/etc/fail2ban/jail.d/msg-bridge.conf`, with the folder and the ports of your installation:

```
[msg-bridge]
enabled = true
filter = msg-bridge
logpath = /opt/ai-agents-msg-bridge/logs/app.log
port = 443,8000
maxretry = 10
findtime = 10m
bantime = 1h
```

Check it with `sudo fail2ban-regex /opt/ai-agents-msg-bridge/logs/app.log msg-bridge`, then `sudo systemctl
reload fail2ban`. Banned yourself? `sudo fail2ban-client set msg-bridge unbanip <address>`.

## Restore on a new server

You need the saved `.env`, a backup file and the backup passphrase.

1. Stop the app on the old server, if it still runs: Telegram ends a session that is used in two places at
   once. Then clone and check out the same version as before, or a newer one.
2. Put the saved `.env` in `/opt/ai-agents-msg-bridge/` and change `HOST` to the new server's address. Keep
   `FERNET_KEY` as it is.
3. Run `sudo deploy/install.sh`. It makes a new login and a new backup passphrase: save them.
4. Log in, open Backups, upload the file and enter the passphrase of the **old** server. The login stays the
   new one: a backup never changes who may log in. Do this before messages arrive or agents are added: only
   an empty server takes agent keys and provider secrets from the backup. Then revoke again any agent key
   you had revoked after the backup was made.
5. With Nginx: give it the new certificate and the new address, both on the **Address** page.

## Cloudflare

You do not need Cloudflare. If your domain uses it:

- DNS: the public host name is proxied through Cloudflare. SSL mode: Full (strict).
- On the **Address** page, answer yes to "Is the name behind Cloudflare?". The file then holds the addresses
  of Cloudflare and takes the real visitor from it. They change rarely: every few months press **Update the
  list from Cloudflare** there, and copy the file again if it says so.
- Cloudflare stops large uploads (100 MB on the free plan). Restore backups through the address inside your
  network.
- The page **Firewall rules** of the app writes rules for this host name: which addresses may call the agent
  API and the webhooks, and a limit against password guessing. Paste them into Cloudflare. The free plan allows 5 custom
  rules and one rate limiting rule for the whole domain.
- Use one level under your domain, `hub.example.com` and not `my.hub.example.com`: Cloudflare's free
  certificate covers only one level.
- Do you use Cloudflare Access (Zero Trust)? It can stay in front as an extra door. Give `/api/*` and
  `/webhook/*` a Bypass policy: agents and the WhatsApp provider cannot log in there.

Cloudflare renames its menus now and then. Look for the same names nearby.
