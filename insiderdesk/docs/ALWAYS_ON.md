# Keeping the desk running

The bots watch only while the desk runs. There are three ways to keep it running; the cheapest is
the computer you already have.

| Where | Cost | When it watches | How |
|---|---|---|---|
| Your own Mac or Linux computer | nothing | while the computer is on and awake | `.venv/bin/insiderdesk service install` |
| A small rented server | about $5 to $7 a month (checked 2026-12-14) | all the time | Docker Compose |
| GitHub Actions | nothing, on a public repository | one pass every 15 minutes, without WHALE TRACKER or the Senate feed | [deploy/github-actions-desk.yml](../deploy/github-actions-desk.yml) |

## On your Mac

1. If the desk is open in a Terminal window, press Control-C there to close it.
2. In the project folder, fetch the latest version with `git pull`.
3. Run `.venv/bin/insiderdesk service install`, as yourself: not with `sudo`, which it refuses.
   If an earlier command ran with `sudo`, the desk names the files that run left to root and prints
   the one command that gives them back to you.

It ends by saying whether the desk started and where its terminal answers
(<http://127.0.0.1:8765/>). From then on:

- the desk starts when you log in, and again whenever it stops;
- it keeps the Mac from sleeping while the Mac is on its power adapter (`caffeinate -s`), with the
  screen off too;
- `.venv/bin/insiderdesk service status` says how it is doing, and `tail -f var/desk.log` follows
  its log;
- `.venv/bin/insiderdesk service uninstall` removes it and keeps the database.

macOS may show a "Background Items Added" notice. System Settings > General > Login Items &
Extensions (Login Items on macOS 14 and earlier) lists the desk, perhaps as "insiderdesk" or under
Python's name, with a switch that keeps it from starting.

What it cannot do:

- A Mac on battery, or with its lid closed, still sleeps, and the desk sleeps with it. (A closed Mac
  stays awake only in clamshell mode: on power, with an external display, keyboard and mouse.)
- After the Mac restarts, for instance to install an update, the desk begins once you have logged
  in. With FileVault on, macOS cannot log in by itself.
- Nothing is watched while the Mac sleeps. When it wakes, filings published in the meantime are read
  and can still be briefed while they are less than `ALERT_MAX_AGE_HOURS` (48 hours) old. Whale
  trades made in the meantime are shown in the tape but never alerted.

On Linux the same command writes a systemd user unit. It keeps running after you log out only once
lingering is on for your user (`loginctl enable-linger`); install and status say whether it is. A
Linux that systemd did not start (a container, or WSL without systemd turned on) has no service
manager to run it: install says so, and Docker Compose (below) keeps the desk running instead.

`insiderdesk service` has not yet been run on a real Mac. If it fails, `--dry-run` shows the file
and the commands it would use, and the plain way still works in a Terminal window you leave open:

```bash
caffeinate -s .venv/bin/insiderdesk run
```

## On a small server

A rented Linux server keeps watching whether your own computer is on or not. The desk is light: in
checks here the terminal used about 60 MB of memory, and a process that read every House report
among the test files peaked at 43 MB. A plan with 1 GB of memory leaves plenty for the desk, Docker
and the system.

Pick a plan with a public IPv4 address. IPv6-only plans cost less, but they cannot reach a site
that has no IPv6 address.

### Setting it up

These steps are for Ubuntu 24.04 LTS, which every provider below offers. Log in to the server with
`ssh`, then:

1. Install Docker and git:

   ```bash
   sudo apt-get update && sudo apt-get install -y docker.io docker-compose-v2 git
   ```

2. Copy this repository to the server with `git clone`, and change to its `insiderdesk` folder.
3. Make the settings file, then edit it with `nano .env`: set at least `SEC_USER_AGENT`, and
   `DISCORD_WEBHOOK_URL` for alerts on your phone (see below).

   ```bash
   cp .env.example .env && chmod 600 .env
   ```

4. Start the desk:

   ```bash
   sudo docker compose -f deploy/docker-compose.yml up -d --build
   ```

5. Check it. `ps` says `healthy` once the desk answers; `doctor` checks the settings and every feed;
   `logs -f` follows the log (Control-C stops following, not the desk).

   ```bash
   sudo docker compose -f deploy/docker-compose.yml ps
   ```

   ```bash
   sudo docker compose -f deploy/docker-compose.yml run --rm insiderdesk doctor
   ```

   ```bash
   sudo docker compose -f deploy/docker-compose.yml logs -f
   ```

Docker starts the desk again whenever it stops and after the server restarts
(`restart: unless-stopped`). To update later, run `git pull` and then the `up -d --build` command
again. The database lives in a Docker volume, so an update keeps it; `down -v` would delete it.

### Seeing the terminal

The terminal has no login, so the compose file publishes it on the server's own localhost only,
never on the internet. To see it, open a tunnel from your computer (8766 on your side, in case a
desk of your own already uses 8765):

```bash
ssh -L 8766:127.0.0.1:8765 you@your-server
```

While that runs, open <http://127.0.0.1:8766/> in your browser. Do not open port 8765 in a firewall,
and do not change the compose file to publish it on every address.

### What a server costs

Checked on 2026-12-14. Prices change, so check the provider's page before you order.

| Provider | Plan | Price |
|---|---|---|
| Vultr | Cloud Compute, 1 vCPU, 1 GB, 25 GB | $5 a month |
| DigitalOcean | Basic Droplet, 1 vCPU, 1 GiB, 25 GiB | $6 a month |
| Amazon Lightsail | 1 GB, 40 GB, with a public IPv4 | $7 a month |

The free offers each come with a catch. Oracle Cloud's Always Free machines can be reclaimed when
Oracle deems them idle, and a desk that mostly waits can look idle. Google Cloud's free e2-micro
needs a billing account with a payment method. The AWS Free plan ends after six months. Hetzner's
cheapest plans cost about the same in euros, but on 2026-12-14 they were offered in Europe only and
could not be ordered.

A Raspberry Pi at home is a one-off cost instead: in December 2026 a 2 GB Raspberry Pi 5 listed at
$77.50 in the US, and a power supply, case and memory card add about $45. On 2026-12-14 one US
reseller had the 2 GB board sold out and the 4 GB board, at $110, in stock. It runs Linux, so
`.venv/bin/insiderdesk service install` and Docker both work on it. Nothing keeps it running through
a power or internet cut at home.

## Alerts on your phone

BRIEF posts each brief to a Discord channel when `DISCORD_WEBHOOK_URL` is set. In a Discord server
of your own, open the channel's settings, then Integrations > Webhooks, create a webhook and copy
its URL into `.env`. Turn on notifications for that channel in the Discord app on your phone, then
send a test from the project folder with `.venv/bin/insiderdesk test-brief --send` (on a server,
`sudo docker compose -f deploy/docker-compose.yml run --rm insiderdesk test-brief --send`).

The webhook URL is a secret: anyone who has it can post to your channel.
`.venv/bin/insiderdesk config` hides it, and it belongs in `.env` only, never in a file you commit.

## GitHub Actions

[deploy/github-actions-desk.yml](../deploy/github-actions-desk.yml) runs one pass of the desk every
15 minutes on GitHub's machines. Its header explains how to turn it on and why it leaves the Senate
feed off. Two more limits: WHALE TRACKER needs the minute-level polling of a real process, and in a
public repository GitHub turns scheduled workflows off after 60 days without activity in the
repository.
