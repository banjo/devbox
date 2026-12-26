# Housekeeping

- `devbox doctor` runs read-only checks and exits 1 if something blocks devbox from working (for
  example an SSH key conflict or no `hcloud`). With `preview_domain` set it also checks the Cloudflare
  token (user tokens and account tokens, `cfat…`), the zone and access to Cloudflare Tunnel; DNS edit rights are only tested by the first
  `expose`. Idle shutdown counts as scheduled for a healthy
  `autostop` entry for this config, an uncommented cron entry that runs `devbox idle-check`, or a
  systemd user timer that is both enabled and active.
- `devbox cleanup` lists what devbox created that is no longer used: labeled servers and snapshots
  that aren't in the registry, devbox firewalls not attached to any server (including the old
  `devbox` firewall), devbox SSH keys other than the one in use, preview tunnels and their DNS
  records of removed projects (with `preview_domain`), stale local host-key and sync files, and, on every
  registered own host, devbox containers that no workspace in the registry uses and cached base images that
  the current setup no longer matches (both listed with the host name; deleted only with `--yes`).
  Containers of other devbox installs on a host, and containers without devbox's labels, are never listed
  for deletion (other installs' containers are mentioned in a note). Only resources labeled `managed-by=devbox` without another install's controller label are
  considered (including snapshots made by older versions). The SSH key devbox uses is never listed;
  if it can't tell which key is in use (for example the local key is also registered by someone
  else), it skips SSH keys and says why. Nothing is deleted without `--yes`.
- Other devbox installs (controllers) in the same Hetzner project that have no servers but still have
  snapshots, firewalls or SSH keys are mentioned by `cleanup` and `doctor`, never deleted by default: they
  can be another machine's paused work. If such an install is no longer used, `devbox cleanup --controller ID`
  lists what it left behind and `--yes` deletes it, **including its snapshots**. It refuses while that
  controller has a server, and leaves attached firewalls and the SSH key this install uses alone.
- `doctor` also reports unused devbox containers and images on registered hosts (`host leftovers`), and
  works with only own hosts registered and no Hetzner token.
- `devbox history` lists every server (newest first) with type, location, run time, cost, activity
  how long its startup took, and whether it was restored from or paused into a snapshot, plus all snapshots and the overall
  total. It works offline from the registry.
